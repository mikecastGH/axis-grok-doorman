"""A scripted stand-in for the Grok Voice WebSocket, used by the tests and by  --simulate.

It speaks the same event protocol as the real service (session.updated, response.output_audio.delta,
input_audio_buffer.speech_started, response.function_call_arguments.done, ...) and plays a short,
deterministic visit: greeting -> visitor speaks -> goodbye + log_visitor_message.
"""

from __future__ import annotations

import asyncio
import base64
import json
from typing import Any, Dict, List, Optional

from .config import DEFAULT_ALIAS
from .g711 import tone

DEFAULT_VISITOR_TEXT = "Hi, I'm Sam from Acme Delivery. I left a package by the side door. You can reach me at 555-0100."
DEFAULT_TOOL_ARGS = {
    "visitor_name": "Sam",
    "affiliation": "Acme Delivery",
    "purpose": "Package delivery",
    "callback_number": "555-0100",
    "package_note": "Left by the side door",
    "urgency": "low",
    "summary": "Sam from Acme Delivery left a package by the side door. Callback: 555-0100.",
}


class MockGrokConnection:
    def __init__(
        self,
        *,
        farewell_audio_in_tool_response: bool = True,
        visitor_silent: bool = False,
        speech_after_bytes: int = 8000,
        visitor_text: str = DEFAULT_VISITOR_TEXT,
        tool_args: Optional[Dict[str, Any]] = None,
        raw_tool_arguments: Optional[str] = None,
        greeting_ms: int = 600,
        alias: str = DEFAULT_ALIAS,
        farewell_ms: int = 800,
        auth_error: bool = False,
    ):
        self.farewell_audio_in_tool_response = farewell_audio_in_tool_response
        self.visitor_silent = visitor_silent
        self.speech_after_bytes = speech_after_bytes
        self.visitor_text = visitor_text
        self.tool_args = dict(DEFAULT_TOOL_ARGS if tool_args is None else tool_args)
        self.raw_tool_arguments = raw_tool_arguments
        self.greeting_ms = greeting_ms
        self.alias = alias
        self.farewell_ms = farewell_ms
        self.received: List[Dict[str, Any]] = []
        self.mic_bytes = 0
        self.stage = "init"
        self.closed = False
        self._q: "asyncio.Queue[Optional[Dict[str, Any]]]" = asyncio.Queue()
        self._n = 0
        self._last_nudge = 0
        self._q.put_nowait({"type": "session.created", "session": {"id": "sess_mock"}})
        if auth_error:
            self.stage = "auth_error"

    # -- websocket surface used by GrokVoiceSession --
    async def __aenter__(self) -> "MockGrokConnection":
        return self

    async def __aexit__(self, *exc) -> None:
        await self.close()

    def __aiter__(self) -> "MockGrokConnection":
        return self

    async def __anext__(self) -> str:
        item = await self._q.get()
        if item is None:
            raise StopAsyncIteration
        return json.dumps(item)

    async def close(self) -> None:
        if not self.closed:
            self.closed = True
            self._q.put_nowait(None)

    async def send(self, raw: str) -> None:
        ev = json.loads(raw)
        self.received.append(ev)
        etype = ev.get("type")
        if etype == "session.update":
            if self.stage == "auth_error":
                self._emit({"type": "error", "error": {"code": "invalid_api_key", "message": "bad key"}})
            else:
                self._emit({"type": "session.updated", "session": ev.get("session", {})})
        elif etype == "response.create":
            self._on_response_create()
        elif etype == "input_audio_buffer.append":
            self._on_audio(len(base64.b64decode(ev["audio"])))

    # -- script --
    def of_type(self, etype: str) -> List[Dict[str, Any]]:
        return [e for e in self.received if e.get("type") == etype]

    def _emit(self, ev: Dict[str, Any]) -> None:
        self._q.put_nowait(ev)

    def _rid(self) -> str:
        self._n += 1
        return "resp_%d" % self._n

    def _speak(self, rid: str, text: str, ms: int) -> None:
        audio = tone(330, ms)
        for i in range(0, len(audio), 800):
            self._emit({
                "type": "response.output_audio.delta", "response_id": rid, "item_id": "item_" + rid,
                "delta": base64.b64encode(audio[i: i + 800]).decode(),
            })
        self._emit({"type": "response.output_audio_transcript.done", "response_id": rid, "item_id": "item_" + rid, "transcript": text})

    def _on_response_create(self) -> None:
        rid = self._rid()
        self._emit({"type": "response.created", "response": {"id": rid}})
        if self.stage == "init":
            self._speak(rid, "Hey, this is %s — Mike can't come to the door right now, how can I help you?" % self.alias, self.greeting_ms)
            self.stage = "greeted"
        elif self.stage == "need_farewell":
            self._speak(rid, "Thanks so much for stopping by. Goodbye!", self.farewell_ms)
            self.stage = "closed"
        else:
            self._speak(rid, "Okay.", 200)
        self._emit({"type": "response.done", "response": {"id": rid}})

    def _on_audio(self, n: int) -> None:
        self.mic_bytes += n
        if self.stage != "greeted":
            return
        if self.visitor_silent:
            if self.mic_bytes - self._last_nudge >= 4000:
                self._last_nudge = self.mic_bytes
                rid = self._rid()
                self._emit({"type": "response.created", "response": {"id": rid}})
                self._speak(rid, "Hello? I'm here if you'd like to leave a message for Mike.", 300)
                self._emit({"type": "response.done", "response": {"id": rid}})
            return
        if self.mic_bytes >= self.speech_after_bytes:
            self._visitor_turn()

    def _visitor_turn(self) -> None:
        self.stage = "talking"
        self._emit({"type": "input_audio_buffer.speech_started", "item_id": "item_visitor"})
        self._emit({"type": "input_audio_buffer.speech_stopped", "item_id": "item_visitor"})
        self._emit({"type": "conversation.item.input_audio_transcription.completed", "item_id": "item_visitor", "transcript": self.visitor_text})
        rid = self._rid()
        self._emit({"type": "response.created", "response": {"id": rid}})
        if self.farewell_audio_in_tool_response:
            self._speak(rid, "Perfect, I'll pass that along to Mike. Thanks so much for stopping by. Goodbye!", self.farewell_ms)
            self.stage = "closed"
        else:
            self.stage = "need_farewell"
        self._emit({
            "type": "response.function_call_arguments.done", "response_id": rid, "call_id": "call_" + rid,
            "name": "log_visitor_message",
            "arguments": self.raw_tool_arguments if self.raw_tool_arguments is not None else json.dumps(self.tool_args),
        })
        self._emit({"type": "response.done", "response": {"id": rid}})


def mock_connect(**kwargs):
    """Returns a connect(url, headers) factory plus a handle to the last connection (for assertions)."""
    holder: Dict[str, Any] = {}

    def connect(url: str, headers: Dict[str, str]) -> MockGrokConnection:
        conn = MockGrokConnection(**kwargs)
        conn.url = url  # type: ignore[attr-defined]
        conn.headers = headers  # type: ignore[attr-defined]
        holder["conn"] = conn
        return conn

    connect.holder = holder  # type: ignore[attr-defined]
    return connect
