"""The orchestrator: intercom events in -> (NoAnswer) -> Grok conversation -> signed webhook out."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, Optional

from .axis_events import CallEvent, CallStateMachine, parse_notification
from .config import Config
from .grok_voice import CallResult, GrokVoiceSession
from .webhook import WebhookResult, build_payload, post_webhook

log = logging.getLogger("doorman")

Poster = Callable[[Dict[str, Any]], Awaitable[WebhookResult]]


class Doorman:
    def __init__(
        self,
        cfg: Config,
        *,
        mic_factory: Callable[[], Any],
        speaker_factory: Callable[[], Any],
        grok_factory: Callable[[Config, Any, Any], GrokVoiceSession] = lambda cfg, mic, spk: GrokVoiceSession(cfg, mic, spk),
        poster: Optional[Poster] = None,
        machine: Optional[CallStateMachine] = None,
    ):
        self.cfg = cfg
        self.machine = machine or CallStateMachine(cooldown_seconds=cfg.cooldown_seconds)
        self._mic_factory = mic_factory
        self._speaker_factory = speaker_factory
        self._grok_factory = grok_factory
        self._poster = poster or self._default_poster
        self.busy = False
        self.sessions = 0
        self.last_result: Optional[CallResult] = None
        self.last_webhook: Optional[WebhookResult] = None
        self._tasks: set = set()

    async def _default_poster(self, payload: Dict[str, Any]) -> WebhookResult:
        return await post_webhook(self.cfg.webhook_url, self.cfg.webhook_secret, payload)

    # -- event intake (called for every raw WebSocket message from the intercom) --
    def on_message(self, message: Dict[str, Any]) -> bool:
        event = parse_notification(message)
        return self.on_event(event) if event else False

    def on_event(self, event: CallEvent) -> bool:
        if not self.machine.feed(event):
            return False
        task = asyncio.ensure_future(self.handle_no_answer())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return True

    async def wait_idle(self) -> None:
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    # -- the visit --
    async def handle_no_answer(self) -> Optional[CallResult]:
        if self.busy:
            return None
        self.busy = True
        self.machine.begin_session()
        speaker = mic = None
        try:
            if self.cfg.dry_run:
                log.warning("DRY RUN: NoAnswer detected, so Grok WOULD answer the door now (no audio opened)")
                return None
            log.info("NoAnswer: Grok is answering the door")
            self.sessions += 1
            result = await self._converse()
            self.last_result = result
            payload = build_payload(result, dry_run=False)
            self.last_webhook = await self._poster(payload)
            if not self.last_webhook.ok:
                log.error("could not deliver the visit summary: %s", self.last_webhook.error)
            return result
        except Exception as exc:  # noqa: BLE001
            log.exception("visit failed: %s", exc)
            return None
        finally:
            self.machine.end_session()
            self.busy = False

    async def _converse(self) -> CallResult:
        speaker = self._speaker_factory()
        mic = self._mic_factory()
        started = datetime.now(timezone.utc)
        try:
            await speaker.start()
            session = self._grok_factory(self.cfg, mic.chunks(), speaker)
            return await session.run()
        except Exception as exc:  # noqa: BLE001
            # Still tell Mike someone rang, even though we could not talk to them.
            log.error("could not run the voice session: %s: %s", type(exc).__name__, exc)
            now = datetime.now(timezone.utc)
            return CallResult(
                started_at=started, ended_at=now, duration_seconds=(now - started).total_seconds(),
                end_reason="error", visitor_message=None, transcript=[],
                errors=["%s: %s" % (type(exc).__name__, exc)],
            )
        finally:
            for closer in (getattr(mic, "close", None), getattr(speaker, "stop", None)):
                if closer is not None:
                    try:
                        await closer()
                    except Exception:  # noqa: BLE001
                        pass
