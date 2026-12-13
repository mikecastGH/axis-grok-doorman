"""Offline / safe end-to-end rehearsal:  scripted intercom events -> state machine -> Grok -> webhook payload.

Nothing here touches the intercom. By default Grok is a local mock; with live_grok=True it talks to the
real xAI API using synthetic silence as the microphone and records Grok's greeting to a WAV file.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any, AsyncIterator, Dict, List, Optional

from .axis_events import CallEvent
from .config import Config
from .doorman import Doorman
from .g711 import SAMPLE_RATE, ulaw_to_wav
from .grok_voice import GrokVoiceSession
from .mock_grok import mock_connect
from .webhook import WebhookResult, build_payload, post_webhook

log = logging.getLogger("doorman.simulate")


def scenario_events(name: str) -> List[CallEvent]:
    state = lambda s: CallEvent(kind="state", call_state=s, call_id="1", topic="tnsaxis:Call/State")  # noqa: E731
    change = lambda r: CallEvent(kind="change", reason=r, call_id="1", topic="tnsaxis:Call/StateChange")  # noqa: E731
    if name == "no-answer":
        return [change("Initiated"), state("Calling"), change("NoAnswer"), state("Idle")]
    if name == "answered":
        return [change("Initiated"), state("Calling"), change("AcceptedByRemote"), state("Active"), change("Terminated"), state("Idle")]
    if name == "visitor-hangup":
        return [change("Initiated"), state("Calling"), change("Terminated"), state("Idle")]
    raise ValueError("unknown scenario %r (choose no-answer, answered, visitor-hangup)" % name)


class SyntheticMic:
    """Stands in for the intercom microphone: endless 20 ms frames of silence."""

    def __init__(self, realtime: bool, frames: int = 6000):
        self.realtime = realtime
        self.frames = frames

    async def chunks(self) -> AsyncIterator[bytes]:
        for _ in range(self.frames):
            yield b"\xff" * 160
            await asyncio.sleep(0.02 if self.realtime else 0.001)

    async def close(self) -> None:
        return None


class NullSpeaker:
    """Stands in for the intercom speaker: keeps everything Grok says so we can inspect or save it."""

    def __init__(self) -> None:
        self.audio = bytearray()

    async def start(self) -> None:
        return None

    def write(self, data: bytes) -> None:
        self.audio += data

    def clear(self) -> int:
        return 0

    pending_ms = 0

    async def drain(self, timeout: float = 0) -> bool:
        return True

    async def stop(self) -> None:
        return None


async def run_simulation(
    cfg: Config,
    scenario: str = "no-answer",
    *,
    live_grok: bool = False,
    post: bool = False,
    out_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    speaker = NullSpeaker()
    posted: Dict[str, Any] = {}

    async def poster(payload: Dict[str, Any]) -> WebhookResult:
        posted["payload"] = payload
        if post:
            return await post_webhook(cfg.webhook_url, cfg.webhook_secret, payload)
        return WebhookResult(ok=True, status=0, attempts=0, error="not sent (use --post-webhook to deliver)")

    if live_grok:
        grok_factory = lambda c, mic, spk: GrokVoiceSession(c, mic, spk)  # noqa: E731
        mic_factory = lambda: SyntheticMic(realtime=True, frames=int(min(cfg.max_call_seconds, 20) * 50))  # noqa: E731
    else:
        connect = mock_connect(alias=cfg.doorman_alias)
        grok_factory = lambda c, mic, spk: GrokVoiceSession(c, mic, spk, connect=connect, tail_pause=0.05)  # noqa: E731
        mic_factory = lambda: SyntheticMic(realtime=False)  # noqa: E731

    doorman = Doorman(cfg, mic_factory=mic_factory, speaker_factory=lambda: speaker, grok_factory=grok_factory, poster=poster)
    triggered = False
    for event in scenario_events(scenario):
        log.info("event: %s %s", event.kind, event.call_state or event.reason)
        triggered = doorman.on_event(event) or triggered
    await doorman.wait_idle()

    summary: Dict[str, Any] = {"scenario": scenario, "grok_answered": triggered, "payload": posted.get("payload")}
    if doorman.last_webhook:
        summary["webhook"] = {"ok": doorman.last_webhook.ok, "status": doorman.last_webhook.status, "note": doorman.last_webhook.error}
    if speaker.audio and out_dir:
        out_dir.mkdir(parents=True, exist_ok=True)
        wav = out_dir / "grok_said.wav"
        wav.write_bytes(ulaw_to_wav(bytes(speaker.audio)))
        summary["audio_file"] = str(wav)
        summary["audio_seconds"] = round(len(speaker.audio) / SAMPLE_RATE, 2)
    return summary
