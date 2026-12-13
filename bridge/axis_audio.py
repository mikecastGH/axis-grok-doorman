"""Full-duplex G.711 mu-law (8 kHz) audio pump for the AXIS intercom, over plain VAPIX HTTP.

    mic      GET  /axis-cgi/audio/receive.cgi?audiocodec=g711     (Digest)  -> 160-byte (20 ms) frames
    speaker  POST /axis-cgi/audio/transmit.cgi  Content-Type: audio/basic (Digest) <- 160-byte frames

Both directions are the exact bytes Grok Voice speaks (audio/pcmu), so nothing is ever transcoded.

Framing facts from the VAPIX Audio API documentation:
  * receive.cgi, singlepart: "a continuous flow of audio packets ... the content type is only set at the
    beginning of the connection ... audio packets come one after another without any extra information".
    => raw mu-law after the HTTP headers. We still defensively strip a RIFF/WAV header if a device sends one.
  * receive.cgi, multipart (httptype=multipart): MIME parts, each with its own headers.
  * transmit.cgi: "the content type is only set at the beginning of the connection together with the content
    length that can have any value ... audio packets come right after another".
    => one long POST with a large Content-Length, body = raw mu-law, paced in real time.
"""

from __future__ import annotations

import asyncio
import logging
import re
import ssl as ssl_module
import struct
import time
from typing import AsyncIterator, Awaitable, Callable, List, Optional, Tuple
from urllib.parse import urlsplit

import aiohttp

from .digest import DigestAuth, digest_request, parse_challenge, pick_digest

log = logging.getLogger("doorman.audio")

FRAME_BYTES = 160  # 20 ms of 8 kHz mu-law
FRAME_SECONDS = 0.020
SILENCE_FRAME = b"\xff" * FRAME_BYTES
RECEIVE_PATH = "/axis-cgi/audio/receive.cgi?audiocodec=g711"
TRANSMIT_PATH = "/axis-cgi/audio/transmit.cgi"
TRANSMIT_CONTENT_LENGTH = 99_999_999  # "can have any value": effectively an endless body


class AxisAudioError(Exception):
    pass


class AudioFormatError(AxisAudioError):
    """The device is not sending 8 kHz mono mu-law."""


# --------------------------------------------------------------------------------------------
# Framing
# --------------------------------------------------------------------------------------------

class Rechunker:
    """Re-slices an arbitrary byte stream into fixed-size frames."""

    def __init__(self, size: int = FRAME_BYTES):
        self.size = size
        self._buf = bytearray()

    def feed(self, data: bytes) -> List[bytes]:
        self._buf += data
        out = []
        while len(self._buf) >= self.size:
            out.append(bytes(self._buf[: self.size]))
            del self._buf[: self.size]
        return out

    def flush(self) -> bytes:
        rest = bytes(self._buf)
        self._buf.clear()
        return rest


def parse_wav_header(buf: bytes) -> Optional[int]:
    """Return the offset where WAV audio data begins, None if more bytes are needed.

    Raises AudioFormatError if the header says the audio is not 8 kHz mono mu-law.
    A data-chunk length of 0 or 0xFFFFFFFF (a live stream) is fine: we simply read until EOF.
    """
    if len(buf) < 12:
        return None
    if buf[:4] != b"RIFF" or buf[8:12] != b"WAVE":
        raise AudioFormatError("not a RIFF/WAVE header")
    pos = 12
    while True:
        if len(buf) < pos + 8:
            return None
        chunk_id = buf[pos: pos + 4]
        (size,) = struct.unpack("<I", buf[pos + 4: pos + 8])
        if chunk_id == b"data":
            return pos + 8
        if len(buf) < pos + 8 + size:
            return None
        if chunk_id == b"fmt " and size >= 16:
            tag, channels, rate = struct.unpack("<HHI", buf[pos + 8: pos + 16])
            if tag != 7 or channels != 1 or rate != 8000:
                raise AudioFormatError(
                    "device sent WAV format tag=%s channels=%s rate=%s, expected mu-law (7), mono, 8000 Hz"
                    % (tag, channels, rate)
                )
        pos += 8 + size + (size & 1)


_BOUNDARY_RE = re.compile(r'boundary\s*=\s*"?([^";\s]+)"?', re.IGNORECASE)
_CONTENT_LENGTH_RE = re.compile(rb"content-length\s*:\s*(\d+)", re.IGNORECASE)


class AudioStreamParser:
    """Turns the HTTP body of receive.cgi into bare mu-law bytes (singlepart, WAV-prefixed or multipart)."""

    def __init__(self, content_type: str = ""):
        ct = (content_type or "").lower()
        self._mode = "raw"
        self._buf = bytearray()
        if "multipart" in ct:
            m = _BOUNDARY_RE.search(content_type)
            if not m:
                raise AudioFormatError("multipart audio response without a boundary")
            boundary = m.group(1)
            # Axis sometimes advertises boundary=--myboundary; treat a leading "--" as the delimiter itself.
            self._delim = (boundary if boundary.startswith("--") else "--" + boundary).encode("ascii")
            self._mode = "multipart"
            self._mp_state = "preamble"
            self._remaining: Optional[int] = None
        elif "wav" in ct:
            self._mode = "wav"
        else:
            self._mode = "sniff"

    def feed(self, data: bytes) -> bytes:
        if not data:
            return b""
        if self._mode == "multipart":
            return self._feed_multipart(data)
        self._buf += data
        if self._mode == "sniff":
            if len(self._buf) < 4:
                return b""
            self._mode = "wav" if self._buf[:4] == b"RIFF" else "passthrough"
        if self._mode == "wav":
            offset = parse_wav_header(bytes(self._buf))
            if offset is None:
                return b""
            del self._buf[:offset]
            self._mode = "passthrough"
        out = bytes(self._buf)
        self._buf.clear()
        return out

    def _feed_multipart(self, data: bytes) -> bytes:
        buf = self._buf
        buf += data
        out = bytearray()
        while True:
            if self._mp_state == "preamble":
                i = buf.find(self._delim)
                if i < 0:
                    keep = len(self._delim)
                    if len(buf) > keep:
                        del buf[: len(buf) - keep]
                    break
                del buf[: i + len(self._delim)]
                self._mp_state = "headers"
            elif self._mp_state == "headers":
                j = buf.find(b"\r\n\r\n")
                if j < 0:
                    break
                header_block = bytes(buf[:j])
                del buf[: j + 4]
                m = _CONTENT_LENGTH_RE.search(header_block)
                self._remaining = int(m.group(1)) if m else None
                self._mp_state = "body"
            else:  # body
                if self._remaining is not None:
                    take = min(self._remaining, len(buf))
                    out += buf[:take]
                    del buf[:take]
                    self._remaining -= take
                    if self._remaining == 0:
                        self._mp_state = "preamble"
                        continue
                    break
                k = buf.find(b"\r\n" + self._delim)
                if k >= 0:
                    out += buf[:k]
                    del buf[: k + 2]
                    self._mp_state = "preamble"
                    continue
                safe = len(buf) - (len(self._delim) + 2)
                if safe > 0:
                    out += buf[:safe]
                    del buf[:safe]
                break
        return bytes(out)


# --------------------------------------------------------------------------------------------
# Microphone: intercom -> bridge
# --------------------------------------------------------------------------------------------

class MicReader:
    """Async iterator of 20 ms mu-law frames from the intercom microphone."""

    def __init__(
        self,
        base_url: str,
        username: str,
        password: str,
        *,
        verify_tls: bool = False,
        chunk_bytes: int = FRAME_BYTES,
        path: str = RECEIVE_PATH,
    ):
        self.base_url = base_url.rstrip("/")
        self.username = username
        self.password = password
        self.verify_tls = verify_tls
        self.chunk_bytes = chunk_bytes
        self.path = path
        self._session: Optional[aiohttp.ClientSession] = None
        self._response = None
        self.bytes_received = 0

    def __aiter__(self) -> AsyncIterator[bytes]:
        return self.chunks()

    async def chunks(self) -> AsyncIterator[bytes]:
        timeout = aiohttp.ClientTimeout(total=None, connect=10, sock_connect=10, sock_read=15)
        self._session = aiohttp.ClientSession(timeout=timeout)
        try:
            resp, _ = await digest_request(
                self._session, "GET", self.base_url + self.path, self.username, self.password,
                verify_tls=self.verify_tls,
            )
            self._response = resp
            if resp.status != 200:
                body = (await resp.text())[:200]
                raise AxisAudioError("receive.cgi returned HTTP %s: %s" % (resp.status, body))
            parser = AudioStreamParser(resp.headers.get("Content-Type", ""))
            rechunker = Rechunker(self.chunk_bytes)
            log.info("microphone stream open (%s)", resp.headers.get("Content-Type", "?"))
            async for raw in resp.content.iter_any():
                payload = parser.feed(raw)
                if not payload:
                    continue
                self.bytes_received += len(payload)
                for frame in rechunker.feed(payload):
                    yield frame
        finally:
            await self.close()

    async def close(self) -> None:
        if self._response is not None:
            self._response.close()
            self._response = None
        if self._session is not None:
            await self._session.close()
            self._session = None


# --------------------------------------------------------------------------------------------
# Speaker: bridge -> intercom
# --------------------------------------------------------------------------------------------

class SpeakerWriter:
    """Streams mu-law to transmit.cgi in real time, with instant barge-in (clear) support.

    One long POST is opened per call. Audio is queued in a byte buffer and a pacing task emits one
    20 ms frame every 20 ms, so at most ~one frame is ever "in the pipe" when the visitor interrupts.
    Between utterances we send silence frames so the stream stays continuous (no clicks, no timeouts).
    """

    def __init__(
        self,
        base_url: str,
        username: str,
        password: str,
        *,
        verify_tls: bool = False,
        keepalive_silence: bool = True,
        frame_seconds: float = FRAME_SECONDS,
        content_length: int = TRANSMIT_CONTENT_LENGTH,
        path: str = TRANSMIT_PATH,
        max_buffer_seconds: float = 30.0,
    ):
        parts = urlsplit(base_url)
        self.tls = parts.scheme == "https"
        self.host = parts.hostname or ""
        self.port = parts.port or (443 if self.tls else 80)
        self.username = username
        self.password = password
        self.verify_tls = verify_tls
        self.keepalive_silence = keepalive_silence
        self.frame_seconds = frame_seconds
        self.content_length = content_length
        self.path = path
        self.max_buffer = int(max_buffer_seconds * 8000)
        self._pending = bytearray()
        self._writer: Optional[asyncio.StreamWriter] = None
        self._pump_task: Optional[asyncio.Task] = None
        self._watch_task: Optional[asyncio.Task] = None
        self.closed = asyncio.Event()
        self.error: Optional[BaseException] = None
        self.http_status: Optional[int] = None
        self.frames_sent = 0
        self.audio_frames_sent = 0

    # -- helpers --
    def _ssl_context(self):
        if not self.tls:
            return None
        ctx = ssl_module.create_default_context()
        if not self.verify_tls:
            ctx.check_hostname = False
            ctx.verify_mode = ssl_module.CERT_NONE
        return ctx

    async def _open(self) -> Tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        return await asyncio.wait_for(
            asyncio.open_connection(self.host, self.port, ssl=self._ssl_context()), timeout=10
        )

    @staticmethod
    async def _read_head(reader: asyncio.StreamReader) -> Tuple[int, List[Tuple[str, str]]]:
        raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=10)
        lines = raw.decode("latin-1").split("\r\n")
        status = int(lines[0].split(" ", 2)[1])
        headers = []
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers.append((k.strip(), v.strip()))
        return status, headers

    async def _probe_auth(self) -> Optional[DigestAuth]:
        reader, writer = await self._open()
        try:
            writer.write(
                ("POST %s HTTP/1.1\r\nHost: %s\r\nContent-Length: 0\r\nConnection: close\r\n\r\n" % (self.path, self.host)).encode()
            )
            await writer.drain()
            status, headers = await self._read_head(reader)
        finally:
            writer.close()
        if status != 401:
            return None
        challenge = pick_digest([v for k, v in headers if k.lower() == "www-authenticate"])
        if not challenge:
            raise AxisAudioError("transmit.cgi returned 401 without a Digest challenge")
        return DigestAuth.from_challenge(self.username, self.password, challenge)

    # -- lifecycle --
    async def start(self) -> None:
        auth = await self._probe_auth()
        reader, writer = await self._open()
        lines = [
            "POST %s HTTP/1.1" % self.path,
            "Host: %s" % self.host,
            "Content-Type: audio/basic",
            "Content-Length: %d" % self.content_length,
            "Connection: keep-alive",
            "Cache-Control: no-cache",
        ]
        if auth is not None:
            lines.append("Authorization: " + auth.authorization("POST", self.path))
        writer.write(("\r\n".join(lines) + "\r\n\r\n").encode())
        await writer.drain()
        self._writer = writer
        self._pump_task = asyncio.create_task(self._pump())
        self._watch_task = asyncio.create_task(self._watch(reader))
        log.info("speaker stream open")

    async def _watch(self, reader: asyncio.StreamReader) -> None:
        """Read (and discard) whatever the device says back; EOF means it hung up on us."""
        try:
            first = await reader.read(256)
            if first.startswith(b"HTTP/"):
                try:
                    self.http_status = int(first.split(b" ", 2)[1])
                except (IndexError, ValueError):
                    pass
                if self.http_status and self.http_status >= 400:
                    self.error = AxisAudioError("transmit.cgi returned HTTP %s" % self.http_status)
                    log.error("transmit.cgi returned HTTP %s", self.http_status)
                    self.closed.set()
                    return
            while await reader.read(1024):
                pass
        except (asyncio.CancelledError, GeneratorExit):
            raise
        except Exception as exc:  # noqa: BLE001
            self.error = exc
        self.closed.set()

    async def _pump(self) -> None:
        loop_time = time.monotonic
        next_t = loop_time()
        try:
            while not self.closed.is_set():
                if self._pending:
                    frame = bytes(self._pending[:FRAME_BYTES])
                    del self._pending[:FRAME_BYTES]
                    if len(frame) < FRAME_BYTES:
                        frame += b"\xff" * (FRAME_BYTES - len(frame))
                    self.audio_frames_sent += 1
                elif self.keepalive_silence:
                    frame = SILENCE_FRAME
                else:
                    await asyncio.sleep(self.frame_seconds / 2)
                    next_t = loop_time()
                    continue
                assert self._writer is not None
                self._writer.write(frame)
                await self._writer.drain()
                self.frames_sent += 1
                next_t += self.frame_seconds
                delay = next_t - loop_time()
                if delay > 0:
                    await asyncio.sleep(delay)
                elif delay < -0.25:
                    next_t = loop_time()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            self.error = exc
            log.error("speaker stream failed: %s", exc)
        self.closed.set()

    # -- audio API --
    def write(self, ulaw: bytes) -> None:
        if len(self._pending) + len(ulaw) > self.max_buffer:
            log.warning("speaker buffer full; dropping audio")
            return
        self._pending += ulaw

    def clear(self) -> int:
        """Barge-in: throw away everything not yet sent. Returns the number of bytes dropped."""
        n = len(self._pending)
        self._pending.clear()
        return n

    @property
    def pending_ms(self) -> float:
        return len(self._pending) / 8.0

    async def drain(self, timeout: float = 20.0) -> bool:
        """Wait until all queued audio has been sent to the intercom. False on timeout/closed stream."""
        deadline = time.monotonic() + timeout
        while self._pending and not self.closed.is_set():
            if time.monotonic() > deadline:
                return False
            await asyncio.sleep(self.frame_seconds / 2)
        await asyncio.sleep(self.frame_seconds * 2)
        return not self.closed.is_set()

    async def stop(self) -> None:
        self.clear()
        for task in (self._pump_task, self._watch_task):
            if task is not None:
                task.cancel()
        for task in (self._pump_task, self._watch_task):
            if task is not None:
                try:
                    await task
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass
        if self._writer is not None:
            try:
                self._writer.close()
            except Exception:  # noqa: BLE001
                pass
            self._writer = None
        self.closed.set()
