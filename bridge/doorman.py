"""The orchestrator: intercom events in -> (NoAnswer) -> Grok conversation -> signed webhook out."""

from __future__ import annotations

import asyncio
import logging
import time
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
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        self.cfg = cfg
        self.machine = machine or CallStateMachine(
            cooldown_seconds=cfg.cooldown_seconds, clock=clock, pickup_after_seconds=cfg.pickup_after_seconds,
        )
        self._clock = clock
        self._sleep = sleep
        self._watcher: Optional["asyncio.Task[None]"] = None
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
        fired = self.machine.feed(event)
        if fired:
            self._launch("NoAnswer")
        self._ensure_watcher()
        return fired

    def _launch(self, reason: str) -> None:
        task = asyncio.ensure_future(self.handle_no_answer(reason))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # -- early pickup: one small task sleeps until the machine's deadline, then asks it to tick() --
    def _ensure_watcher(self) -> None:
        if self.machine.pickup_deadline is None or (self._watcher is not None and not self._watcher.done()):
            return
        self._watcher = asyncio.ensure_future(self._watch_pickup())

    async def _watch_pickup(self) -> None:
        while True:
            deadline = self.machine.pickup_deadline  # re-read: a new ring or an answer may have moved/cleared it
            if deadline is None:
                return
            remaining = deadline - self._clock()
            if remaining > 0:
                await self._sleep(remaining)
                continue
            if self.machine.tick():
                self._launch("Early pickup (%ss unanswered)" % self.cfg.pickup_after_seconds)
            return

    async def close(self) -> None:
        if self._watcher is not None and not self._watcher.done():
            self._watcher.cancel()
            await asyncio.gather(self._watcher, return_exceptions=True)

    async def wait_idle(self) -> None:
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    # -- the visit --
    async def handle_no_answer(self, reason: str = "NoAnswer") -> Optional[CallResult]:
        if self.busy:
            return None
        self.busy = True
        self.machine.begin_session()
        speaker = mic = None
        try:
            if self.cfg.dry_run:
                log.warning("DRY RUN: %s detected, so Grok WOULD answer the door now (no audio opened)", reason)
                return None
            log.info("%s: Grok is answering the door", reason)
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
