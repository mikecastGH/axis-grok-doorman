"""xAI Grok Voice Agent API client (wss://api.x.ai/v1/realtime) for one door visit.

Audio is G.711 mu-law 8 kHz in both directions (audio/pcmu), i.e. byte-for-byte what the AXIS intercom
speaks. The session: greet -> collect the visitor's details -> speak a goodbye -> call log_visitor_message
-> hang up once the goodbye has finished playing.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Callable, Dict, List, Optional

from .config import Config

log = logging.getLogger("doorman.grok")

TOOL_NAME = "log_visitor_message"
CUE_PREFIX = "Door system:"  # marks a text cue from the bridge (see prompts/doorman.md)
URGENCY_LEVELS = ("low", "normal", "high")

LOG_VISITOR_MESSAGE_TOOL: Dict[str, Any] = {
    "type": "function",
    "name": TOOL_NAME,
    "description": (
        "Record the visitor's message for Mike once you have collected it and said goodbye. "
        "Call exactly once, at the end of the conversation."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "visitor_name": {"type": "string", "description": "The visitor's name, or 'unknown' if they would not say."},
            "affiliation": {"type": "string", "description": "Company, carrier, service or relationship. Empty if none."},
            "purpose": {"type": "string", "description": "Why they came, in a few words."},
            "callback_number": {"type": "string", "description": "Phone number to reach them. Empty if not given."},
            "package_note": {"type": "string", "description": "Where a package or delivery was left. Empty if not applicable."},
            "urgency": {"type": "string", "enum": list(URGENCY_LEVELS), "description": "How urgent this is for Mike."},
            "summary": {"type": "string", "description": "One or two plain sentences Mike can read at a glance."},
        },
        "required": ["visitor_name", "purpose", "urgency", "summary"],
    },
}


def build_session_update(cfg: Config) -> Dict[str, Any]:
    """The session.update that configures voice, audio format, turn detection, prompt and tool."""
    return {
        "type": "session.update",
        "session": {
            "voice": cfg.grok_voice,
            "instructions": cfg.instructions,
            # Server VAD handles turn-taking and barge-in. The silence nudge is done by the bridge (see _idle_watch)
            # rather than the server's idle_timeout_ms, whose re-engagement turn has no instructions and tended to
            # restart the greeting.
            "turn_detection": {"type": "server_vad"},
            "audio": {
                "input": {
                    "format": {"type": "audio/pcmu"},
                    "transcription": {"model": "grok-transcribe", "language_hint": "en"},
                },
                "output": {"format": {"type": "audio/pcmu"}},
            },
            "tools": [LOG_VISITOR_MESSAGE_TOOL],
        },
    }


@dataclass
class VisitorMessage:
    visitor_name: str = "unknown"
    affiliation: str = ""
    purpose: str = ""
    callback_number: str = ""
    package_note: str = ""
    urgency: str = "normal"
    summary: str = ""

    @classmethod
    def from_arguments(cls, args: Dict[str, Any]) -> "VisitorMessage":
        def s(key: str, default: str = "") -> str:
            value = args.get(key)
            return default if value is None else str(value).strip() or default

        urgency = s("urgency", "normal").lower()
        return cls(
            visitor_name=s("visitor_name", "unknown"),
            affiliation=s("affiliation"),
            purpose=s("purpose"),
            callback_number=s("callback_number"),
            package_note=s("package_note"),
            urgency=urgency if urgency in URGENCY_LEVELS else "normal",
            summary=s("summary"),
        )

    def to_dict(self) -> Dict[str, str]:
        return {
            "visitor_name": self.visitor_name,
            "affiliation": self.affiliation,
            "purpose": self.purpose,
            "callback_number": self.callback_number,
            "package_note": self.package_note,
            "urgency": self.urgency,
            "summary": self.summary,
        }


@dataclass
class CallResult:
    started_at: datetime
    ended_at: datetime
    duration_seconds: float
    end_reason: str
    visitor_message: Optional[VisitorMessage] = None
    transcript: List[Dict[str, str]] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)


class TranscriptBuffer:
    """Ordered transcript with in-place updates (assistant deltas, cumulative visitor transcripts)."""

    def __init__(self) -> None:
        self._order: List[str] = []
        self._items: Dict[str, Dict[str, str]] = {}

    def _slot(self, role: str, key: str) -> Dict[str, str]:
        full = "%s:%s" % (role, key)
        if full not in self._items:
            self._items[full] = {"role": role, "text": ""}
            self._order.append(full)
        return self._items[full]

    def set(self, role: str, key: str, text: str) -> None:
        self._slot(role, key)["text"] = text

    def append(self, role: str, key: str, delta: str) -> None:
        self._slot(role, key)["text"] += delta

    def to_list(self) -> List[Dict[str, str]]:
        return [dict(self._items[k]) for k in self._order if self._items[k]["text"].strip()]


def _clip(text: str, limit: int = 240) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "\u2026"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def default_connect(url: str, headers: Dict[str, str]):
    import websockets  # imported lazily so unit tests need no network stack

    return websockets.connect(url, additional_headers=headers, max_size=None, ping_interval=20, open_timeout=15)


class GrokVoiceSession:
    def __init__(
        self,
        cfg: Config,
        mic: AsyncIterator[bytes],
        speaker: Any,
        *,
        connect: Callable[[str, Dict[str, str]], Any] = default_connect,
        sleep: Callable[[float], Any] = asyncio.sleep,
        ready_timeout: float = 8.0,
        drain_timeout: float = 20.0,
        tail_pause: float = 0.4,
        farewell_min_bytes: int = 6000,  # ~0.75 s of mu-law: shorter than that is not a real goodbye
        max_unanswered_responses: int = 3,
    ):
        self.cfg = cfg
        self.mic = mic
        self.speaker = speaker
        self._connect = connect
        self._sleep = sleep
        self._ready_timeout = ready_timeout
        self._drain_timeout = drain_timeout
        self._tail_pause = tail_pause
        self._farewell_min_bytes = farewell_min_bytes
        self._max_unanswered = max_unanswered_responses

        self.visitor_message: Optional[VisitorMessage] = None
        self.transcript = TranscriptBuffer()
        self.errors: List[str] = []
        self.assistant_audio_bytes = 0

        self._ws: Any = None
        self._done = asyncio.Event()
        self._ready = asyncio.Event()
        self._end_reason: Optional[str] = None
        self._response_active = False
        self._response_audio_bytes = 0
        self._hangup_pending = False
        self._farewell_requested = False
        self._finish_task: Optional[asyncio.Task] = None
        self._seen_call_ids: set = set()
        self._visitor_spoke = False
        self._responses_done = 0
        self._counter = 0
        self._idle_task: Optional[asyncio.Task] = None
        self._visitor_speaking = False
        self._nudges = 0
        self._wrapup_requested = False

    # ------------------------------------------------------------------ helpers
    async def _send(self, event: Dict[str, Any]) -> None:
        await self._ws.send(json.dumps(event))

    async def _cue(self, text: str) -> None:
        """Make Grok speak again on the bridge's initiative (silence check-in, goodbye, wrap-up).

        A bare response.create, or one carrying only response.instructions, is silently ignored by the realtime API
        when the conversation already ends on an assistant turn (verified live: no response events at all). A new
        user-role text item is what triggers a turn, so the cue goes in as one. The prompt tells Grok that
        messages starting with "Door system:" are cues from this bridge, not from the visitor.
        """
        await self._send({
            "type": "conversation.item.create",
            "item": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "%s %s" % (CUE_PREFIX, text)}]},
        })
        await self._send({"type": "response.create"})

    def _end(self, reason: str) -> None:
        if not self._done.is_set():
            self._end_reason = reason
            self._done.set()

    def _key(self, event: Dict[str, Any], *names: str) -> str:
        for name in names:
            if event.get(name):
                return str(event[name])
        self._counter += 1
        return "n%d" % self._counter

    # ------------------------------------------------------------------ main
    async def run(self) -> CallResult:
        started = _utcnow()
        t0 = time.monotonic()
        reason = "completed"
        headers = {"Authorization": "Bearer %s" % self.cfg.xai_api_key}
        try:
            async with self._connect(self.cfg.realtime_url, headers) as ws:
                self._ws = ws
                reason = await self._run_session(ws)
        except Exception as exc:  # noqa: BLE001
            log.error("Grok session failed: %s: %s", type(exc).__name__, exc)
            self.errors.append("%s: %s" % (type(exc).__name__, exc))
            reason = "error"
        finally:
            try:
                self.speaker.clear()
            except Exception:  # noqa: BLE001
                pass
        return CallResult(
            started_at=started,
            ended_at=_utcnow(),
            duration_seconds=round(time.monotonic() - t0, 2),
            end_reason=reason,
            visitor_message=self.visitor_message,
            transcript=self.transcript.to_list(),
            errors=list(self.errors),
        )

    async def _run_session(self, ws: Any) -> str:
        recv = asyncio.create_task(self._recv_loop(ws), name="grok-recv")
        tasks: List[asyncio.Task] = [recv]
        try:
            await self._send(build_session_update(self.cfg))
            try:
                await asyncio.wait_for(self._ready.wait(), self._ready_timeout)
            except asyncio.TimeoutError:
                log.warning("no session.updated within %.0fs; continuing anyway", self._ready_timeout)
            if self._done.is_set():
                return self._end_reason or "error"
            await self._send({"type": "response.create"})  # Grok speaks first
            mic = asyncio.create_task(self._mic_loop(), name="grok-mic")
            watchdog = asyncio.create_task(self._watchdog(), name="grok-watchdog")
            waiter = asyncio.create_task(self._done.wait(), name="grok-done")
            tasks += [mic, watchdog, waiter]
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            if not self._done.is_set():
                if recv.done():
                    self._end("error" if recv.exception() else "disconnected")
                elif mic.done():
                    exc = mic.exception()
                    if exc is not None:
                        self.errors.append("%s: %s" % (type(exc).__name__, exc))
                    self._end("disconnected" if exc is not None and type(exc).__name__.startswith("ConnectionClosed") else ("error" if exc else "mic_closed"))
            return self._end_reason or "completed"
        finally:
            if self._finish_task is not None:
                tasks.append(self._finish_task)
            self._cancel_idle()
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _mic_loop(self) -> None:
        silence_cache: Dict[int, bytes] = {}
        async for chunk in self.mic:
            if self.cfg.mic_gate_while_speaking and getattr(self.speaker, "pending_ms", 0) > 0:
                chunk = silence_cache.setdefault(len(chunk), b"\xff" * len(chunk))
            await self._send({"type": "input_audio_buffer.append", "audio": base64.b64encode(chunk).decode("ascii")})

    async def _watchdog(self) -> None:
        grace = min(15.0, self.cfg.max_call_seconds / 4.0)
        await self._sleep(max(0.0, self.cfg.max_call_seconds - grace))
        if self._done.is_set():
            return
        if not self._hangup_pending:
            log.info("call is nearly at the %ss limit; asking Grok to wrap up", self.cfg.max_call_seconds)
            await self._cue(
                "Time is almost up. Politely wrap up now: thank the visitor, say goodbye, and call "
                "log_visitor_message with whatever you have collected."
            )
        await self._sleep(grace)
        self._end("max_duration")

    async def _recv_loop(self, ws: Any) -> None:
        async for raw in ws:
            if isinstance(raw, (bytes, bytearray)):
                try:
                    raw = raw.decode("utf-8")
                except UnicodeDecodeError:
                    continue
            try:
                event = json.loads(raw)
            except ValueError:
                continue
            if isinstance(event, dict):
                await self._handle(event)

    # ------------------------------------------------------------------ events
    async def _handle(self, ev: Dict[str, Any]) -> None:
        etype = ev.get("type", "")
        if etype == "session.updated":
            self._ready.set()
        elif etype == "response.created":
            self._response_active = True
            self._response_audio_bytes = 0
            self._cancel_idle()
            log.info("grok: response started")
        elif etype in ("response.output_audio.delta", "response.audio.delta"):
            audio = base64.b64decode(ev.get("delta") or ev.get("audio") or "")
            if audio:
                self._response_audio_bytes += len(audio)
                self.assistant_audio_bytes += len(audio)
                self.speaker.write(audio)
        elif etype == "input_audio_buffer.speech_started":
            await self._on_barge_in()
        elif etype == "input_audio_buffer.speech_stopped":
            self._visitor_speaking = False
            log.info("visitor stopped speaking")
            self._arm_idle()
        elif etype in ("conversation.item.input_audio_transcription.completed",
                       "conversation.item.input_audio_transcription.updated"):
            text = ev.get("transcript") or ev.get("text") or ""
            if text.strip():
                self.transcript.set("visitor", self._key(ev, "item_id"), text.strip())
                if etype.endswith(".completed"):
                    log.info("visitor said: %s", _clip(text))
        elif etype in ("response.output_audio_transcript.delta", "response.audio_transcript.delta"):
            self.transcript.append("assistant", self._key(ev, "item_id", "response_id"), ev.get("delta") or "")
        elif etype in ("response.output_audio_transcript.done", "response.audio_transcript.done"):
            if ev.get("transcript"):
                self.transcript.set("assistant", self._key(ev, "item_id", "response_id"), ev["transcript"].strip())
                log.info("%s said: %s", self.cfg.doorman_alias, _clip(ev["transcript"]))
        elif etype == "response.function_call_arguments.done":
            await self._on_function_call(ev)
        elif etype == "response.done":
            await self._on_response_done()
        elif etype == "error":
            await self._on_error(ev)

    async def _on_barge_in(self) -> None:
        self._visitor_spoke = True
        self._visitor_speaking = True
        self._nudges = 0
        self._cancel_idle()
        dropped = self.speaker.clear()
        log.info("visitor started speaking (queued speaker audio dropped: %.0f ms, response active: %s)",
                 dropped / 8.0, self._response_active)
        if self._response_active:
            await self._send({"type": "response.cancel"})

    # ------------------------------------------------------------------ silence handling
    def _cancel_idle(self) -> None:
        task, self._idle_task = self._idle_task, None
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    def _arm_idle(self) -> None:
        """Start the 'visitor went quiet' timer once Grok has finished speaking and nobody is talking."""
        self._cancel_idle()
        if (self.cfg.idle_timeout_ms <= 0 or self._done.is_set() or self._hangup_pending
                or self._visitor_speaking or self._finish_task is not None or self._ws is None):
            return
        self._idle_task = asyncio.create_task(self._idle_watch(), name="grok-idle")

    async def _idle_watch(self) -> None:
        await self.speaker.drain(self._drain_timeout)  # Grok's audio is sent faster than real time; wait for it to play
        await self._sleep(self.cfg.idle_timeout_ms / 1000.0)
        if self._done.is_set() or self._hangup_pending or self._response_active or self._visitor_speaking:
            return
        self._nudges += 1
        if not self._visitor_spoke:
            log.info("visitor silent for %.0fs; gentle prompt", self.cfg.idle_timeout_ms / 1000.0)
            instructions = (
                "The visitor has not said anything yet. Say once, gently and briefly, something like: "
                "'Hello? I'm here if you'd like to leave a message for Mike.' Do not repeat your greeting."
            )
        elif self._nudges >= 3 and not self._wrapup_requested:
            self._wrapup_requested = True
            log.info("visitor went quiet; asking Grok to wrap up")
            instructions = (
                "The visitor has gone quiet. Thank them warmly, say a short goodbye, and call "
                "log_visitor_message with what you have. Do not repeat your greeting."
            )
        else:
            log.info("visitor went quiet; gentle check-in")
            instructions = (
                "The visitor has gone quiet. Say one short, fresh sentence that fits the conversation so far "
                "(for example, ask if there is anything else to pass along to Mike). "
                "Do not repeat your greeting or anything you already said."
            )
        await self._cue(instructions)

    async def _on_function_call(self, ev: Dict[str, Any]) -> None:
        name = ev.get("name")
        call_id = ev.get("call_id") or ev.get("item_id") or ""
        if call_id and call_id in self._seen_call_ids:
            return
        self._seen_call_ids.add(call_id)
        if name != TOOL_NAME:
            output = {"status": "error", "error": "unknown tool %r" % name}
        else:
            try:
                args = json.loads(ev.get("arguments") or "{}")
                if not isinstance(args, dict):
                    raise ValueError("arguments must be a JSON object")
                self.visitor_message = VisitorMessage.from_arguments(args)
                output = {"status": "logged"}
                self._hangup_pending = True
                log.info("visitor message logged: %s (%s)", self.visitor_message.visitor_name, self.visitor_message.urgency)
            except ValueError as exc:
                output = {"status": "error", "error": "invalid arguments: %s" % exc}
        await self._send({
            "type": "conversation.item.create",
            "item": {"type": "function_call_output", "call_id": call_id, "output": json.dumps(output)},
        })
        # Do NOT send response.create here: the goodbye was already spoken in the same turn.
        if self._hangup_pending and not self._response_active:
            await self._maybe_conclude()

    async def _on_response_done(self) -> None:
        self._response_active = False
        self._responses_done += 1
        log.info("grok: response done")
        if self._hangup_pending:
            await self._maybe_conclude()
        elif not self._visitor_spoke and self._responses_done >= self._max_unanswered:
            log.info("visitor never answered; ending the call")
            self._begin_finish("no_response")
        else:
            self._arm_idle()

    async def _maybe_conclude(self) -> None:
        if self._finish_task is not None:
            return
        if self._farewell_requested or self._response_audio_bytes >= self._farewell_min_bytes:
            self._begin_finish("completed")
            return
        self._farewell_requested = True
        log.info("tool call arrived without a spoken goodbye; asking for one")
        await self._cue("Say a brief, warm goodbye to the visitor now. Do not call any tools.")

    async def _on_error(self, ev: Dict[str, Any]) -> None:
        err = ev.get("error") or {}
        message = "%s: %s" % (err.get("code") or err.get("type") or "error", err.get("message") or ev)
        log.warning("Grok error event: %s", message)
        self.errors.append(message)
        if not self._ready.is_set():
            self._end("error")
            self._ready.set()
        elif len(self.errors) > 5:
            self._end("error")

    def _begin_finish(self, reason: str) -> None:
        if self._finish_task is None and not self._done.is_set():
            self._finish_task = asyncio.create_task(self._finish(reason), name="grok-finish")

    async def _finish(self, reason: str) -> None:
        await self.speaker.drain(self._drain_timeout)  # let the goodbye finish playing
        await self._sleep(self._tail_pause)
        self._end(reason)
