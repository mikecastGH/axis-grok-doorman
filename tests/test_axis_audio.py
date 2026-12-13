"""Audio framing, header stripping, Digest-authenticated streaming in both directions."""

import asyncio

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from bridge.axis_audio import (
    FRAME_BYTES, AudioFormatError, AudioStreamParser, AxisAudioError, MicReader, Rechunker, SpeakerWriter, parse_wav_header,
)
from bridge.digest import DigestAuth, parse_challenge
from bridge.g711 import tone, ulaw_wav_header

USER, PASSWORD = "root", "s3cret"
REALM, NONCE = "AXIS_TEST", "abc123nonce"
CHALLENGE = 'Digest realm="%s", nonce="%s", algorithm=MD5, qop="auth"' % (REALM, NONCE)


def digest_ok(method, authorization):
    """Server-side check that the client computed a correct Digest response."""
    if not authorization or not authorization.startswith("Digest"):
        return False
    p = parse_challenge(authorization)
    expected = DigestAuth(USER, PASSWORD, REALM, NONCE, qop="auth").authorization(
        method, p["uri"], cnonce=p["cnonce"], nc=int(p["nc"], 16)
    )
    return parse_challenge(expected)["response"] == p["response"] and p["username"] == USER


# ------------------------------------------------------------------ framing

def test_rechunker_makes_exact_20ms_frames():
    r = Rechunker()
    frames = r.feed(b"\x01" * 100) + r.feed(b"\x02" * 300)
    assert [len(f) for f in frames] == [160, 160]
    assert r.flush() == b"\x02" * 80


def test_raw_singlepart_passthrough():
    p = AudioStreamParser("audio/basic")
    assert p.feed(b"\x10\x20\x30\x40\x50") == b"\x10\x20\x30\x40\x50"
    assert p.feed(b"\x60") == b"\x60"


def test_unknown_content_type_sniffs_raw():
    p = AudioStreamParser("")
    assert p.feed(b"ab") == b""  # need 4 bytes to decide
    assert p.feed(b"cdef") == b"abcdef"


def test_wav_header_is_stripped_even_when_split_across_reads():
    body = tone(440, 40)
    stream = ulaw_wav_header() + body
    p = AudioStreamParser("audio/x-wav")
    out = b"".join(p.feed(stream[i: i + 7]) for i in range(0, len(stream), 7))
    assert out == body


def test_wav_detected_by_sniffing_without_content_type():
    body = b"\x55" * 64
    p = AudioStreamParser("application/octet-stream")
    assert p.feed(ulaw_wav_header() + body) == body


def test_wav_with_wrong_format_is_rejected():
    pcm_header = b"RIFF" + (36).to_bytes(4, "little") + b"WAVEfmt " + (16).to_bytes(4, "little") + (1).to_bytes(2, "little") \
        + (1).to_bytes(2, "little") + (16000).to_bytes(4, "little") + b"\x00" * 6 + b"data" + (0).to_bytes(4, "little")
    with pytest.raises(AudioFormatError):
        parse_wav_header(pcm_header)


def test_wav_header_needs_more_bytes():
    assert parse_wav_header(ulaw_wav_header()[:20]) is None


def multipart(parts, boundary="myboundary", with_length=True):
    out = b""
    for body in parts:
        hdr = b"Content-Type: audio/basic\r\n"
        if with_length:
            hdr += b"Content-Length: %d\r\n" % len(body)
        out += b"--" + boundary.encode() + b"\r\n" + hdr + b"\r\n" + body + b"\r\n"
    return out


@pytest.mark.parametrize("step", [1, 5, 33, 1000])
def test_multipart_with_content_length(step):
    parts = [b"\x01" * 160, b"\x02" * 160, b"\x03" * 50]
    stream = multipart(parts)
    p = AudioStreamParser("multipart/x-mixed-replace; boundary=myboundary")
    out = b"".join(p.feed(stream[i: i + step]) for i in range(0, len(stream), step))
    assert out == b"".join(parts)


@pytest.mark.parametrize("step", [3, 64, 1000])
def test_multipart_without_content_length(step):
    parts = [b"\x07" * 100, b"\x08" * 100]
    stream = multipart(parts, with_length=False) + b"--myboundary--\r\n"
    p = AudioStreamParser("multipart/x-mixed-replace; boundary=myboundary")
    out = b"".join(p.feed(stream[i: i + step]) for i in range(0, len(stream), step))
    assert out == b"".join(parts)


def test_multipart_boundary_that_already_has_dashes():
    stream = multipart([b"\x09" * 20], boundary="x").replace(b"--x", b"--myboundary")
    p = AudioStreamParser("multipart/x-mixed-replace; boundary=--myboundary")
    assert p.feed(stream) == b"\x09" * 20


# ------------------------------------------------------------------ microphone (HTTP, Digest)

async def start_server(handler):
    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", handler)
    server = TestServer(app)
    await server.start_server()
    return server


async def test_mic_reader_digest_then_streams_20ms_frames():
    seen = {}

    async def handler(request):
        auth = request.headers.get("Authorization")
        if not digest_ok(request.method, auth):
            return web.Response(status=401, headers={"WWW-Authenticate": CHALLENGE})
        seen["path"] = request.path_qs
        resp = web.StreamResponse(headers={"Content-Type": "audio/basic"})
        await resp.prepare(request)
        payload = bytes(range(256)) * 4  # 1024 bytes
        for i in range(0, len(payload), 97):
            await resp.write(payload[i: i + 97])
        await resp.write_eof()
        return resp

    server = await start_server(handler)
    try:
        mic = MicReader(str(server.make_url("")), USER, PASSWORD)
        frames = [f async for f in mic.chunks()]
    finally:
        await server.close()
    assert seen["path"] == "/axis-cgi/audio/receive.cgi?audiocodec=g711"
    assert len(frames) == 1024 // FRAME_BYTES and all(len(f) == FRAME_BYTES for f in frames)
    assert b"".join(frames) == (bytes(range(256)) * 4)[: len(frames) * FRAME_BYTES]


async def test_mic_reader_strips_wav_header_from_stream():
    body = tone(440, 100)

    async def handler(request):
        if not digest_ok(request.method, request.headers.get("Authorization")):
            return web.Response(status=401, headers={"WWW-Authenticate": CHALLENGE})
        return web.Response(body=ulaw_wav_header() + body, content_type="audio/x-wav")

    server = await start_server(handler)
    try:
        frames = [f async for f in MicReader(str(server.make_url("")), USER, PASSWORD).chunks()]
    finally:
        await server.close()
    assert b"".join(frames) == body[: len(frames) * FRAME_BYTES] and len(frames) == 5


async def test_mic_reader_reports_http_errors():
    async def handler(request):
        if not digest_ok(request.method, request.headers.get("Authorization")):
            return web.Response(status=401, headers={"WWW-Authenticate": CHALLENGE})
        return web.Response(status=503, text="max clients")

    server = await start_server(handler)
    try:
        with pytest.raises(AxisAudioError, match="503"):
            async for _ in MicReader(str(server.make_url("")), USER, PASSWORD).chunks():
                pass
    finally:
        await server.close()


# ------------------------------------------------------------------ speaker (raw streaming POST, Digest)

class FakeTransmit:
    """A tiny TCP server that behaves like transmit.cgi: 401 challenge, then swallows a streaming body."""

    def __init__(self):
        self.body = bytearray()
        self.head = ""
        self.connections = 0
        self.authorized = False
        self._server = None
        self._writers = []

    async def _handle(self, reader, writer):
        self.connections += 1
        try:
            head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1")
            first_line = head.split("\r\n")[0]
            headers = {l.split(":", 1)[0].lower(): l.split(":", 1)[1].strip() for l in head.split("\r\n")[1:] if ":" in l}
            if not digest_ok("POST", headers.get("authorization")):
                writer.write(("HTTP/1.1 401 Unauthorized\r\nWWW-Authenticate: %s\r\nContent-Length: 0\r\nConnection: close\r\n\r\n" % CHALLENGE).encode())
                await writer.drain()
                writer.close()
                return
            self.authorized = True
            self._writers.append(writer)
            self.head = head
            assert first_line.startswith("POST /axis-cgi/audio/transmit.cgi")
            while True:
                data = await reader.read(4096)
                if not data:
                    break
                self.body += data
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    async def start(self):
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    def hangup(self):
        for w in self._writers:
            w.close()

    async def stop(self):
        self.hangup()
        self._server.close()
        await self._server.wait_closed()

    def frames(self):
        b = bytes(self.body)
        return [b[i: i + FRAME_BYTES] for i in range(0, len(b) - FRAME_BYTES + 1, FRAME_BYTES)]


async def test_speaker_streams_audio_basic_with_digest_and_big_content_length():
    srv = await FakeTransmit().start()
    spk = SpeakerWriter("http://127.0.0.1:%d" % srv.port, USER, PASSWORD, frame_seconds=0.004)
    try:
        await spk.start()
        spk.write(b"\x10" * (FRAME_BYTES * 5))
        assert await spk.drain(timeout=2)
        await asyncio.sleep(0.03)
    finally:
        await spk.stop()
        await srv.stop()
    assert srv.authorized
    low = srv.head.lower()
    assert "content-type: audio/basic" in low
    assert "content-length: 99999999" in low
    assert "transfer-encoding" not in low
    audio = [f for f in srv.frames() if f != b"\xff" * FRAME_BYTES]
    assert audio == [b"\x10" * FRAME_BYTES] * 5  # exact bytes, in order, no transcoding
    assert spk.audio_frames_sent == 5


async def test_speaker_sends_silence_between_utterances():
    srv = await FakeTransmit().start()
    spk = SpeakerWriter("http://127.0.0.1:%d" % srv.port, USER, PASSWORD, frame_seconds=0.004)
    try:
        await spk.start()
        await asyncio.sleep(0.08)
    finally:
        await spk.stop()
        await srv.stop()
    frames = srv.frames()
    assert len(frames) >= 5 and all(f == b"\xff" * FRAME_BYTES for f in frames)


async def test_speaker_pads_partial_tail_frame_with_silence():
    srv = await FakeTransmit().start()
    spk = SpeakerWriter("http://127.0.0.1:%d" % srv.port, USER, PASSWORD, frame_seconds=0.004)
    try:
        await spk.start()
        spk.write(b"\x22" * 100)
        await spk.drain(timeout=2)
        await asyncio.sleep(0.02)
    finally:
        await spk.stop()
        await srv.stop()
    first = [f for f in srv.frames() if f != b"\xff" * FRAME_BYTES][0]
    assert first == b"\x22" * 100 + b"\xff" * 60


async def test_speaker_barge_in_clear_stops_queued_audio():
    srv = await FakeTransmit().start()
    spk = SpeakerWriter("http://127.0.0.1:%d" % srv.port, USER, PASSWORD, frame_seconds=0.02)
    try:
        await spk.start()
        spk.write(b"\x33" * (FRAME_BYTES * 50))  # one second of speech
        await asyncio.sleep(0.07)
        dropped = spk.clear()
        assert dropped > FRAME_BYTES * 40
        assert spk.pending_ms == 0
        await asyncio.sleep(0.1)
    finally:
        await spk.stop()
        await srv.stop()
    speech = [f for f in srv.frames() if f == b"\x33" * FRAME_BYTES]
    assert 1 <= len(speech) <= 8  # only what had already been paced out


async def test_speaker_marks_closed_when_device_hangs_up():
    srv = await FakeTransmit().start()
    spk = SpeakerWriter("http://127.0.0.1:%d" % srv.port, USER, PASSWORD, frame_seconds=0.004)
    await spk.start()
    await asyncio.sleep(0.02)
    srv.hangup()  # the device drops the connection
    await asyncio.wait_for(spk.closed.wait(), timeout=2)
    await spk.stop()
    await srv.stop()
    assert spk.closed.is_set()
