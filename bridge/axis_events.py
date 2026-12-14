"""AXIS call events: parsing, the NoAnswer state machine, and the VAPIX WebSocket event client.

The one rule this module exists to enforce:

    Grok answers the door ONLY when the intercom reports NoAnswer for a call nobody picked up.

While the call is Ringing, Active (Mike answered on his iPhone or in AXIS Camera Station) or ended any
other way, nothing happens. AXIS Camera Station's own ring is never touched: we only listen.

Optional early pickup (PICKUP_AFTER_SECONDS > 0): if an outgoing call has rung that long without being
answered, tick() fires the same trigger instead of waiting for the VMS to give up and report NoAnswer. The
state machine only keeps a deadline; whoever owns the event loop (Doorman) calls tick() when it passes.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Set, Union

import aiohttp

from .digest import DigestAuth, digest_request, pick_digest, request_uri, ssl_param

log = logging.getLogger("doorman.events")


class CallState(Enum):
    IDLE = "Idle"
    RINGING = "Ringing"
    ACTIVE = "Active"
    NO_ANSWER = "NoAnswer"


@dataclass(frozen=True)
class CallEvent:
    kind: str  # "state" (tnsaxis:Call/State) or "change" (tnsaxis:Call/StateChange)
    call_state: Optional[str] = None  # Idle | Calling | Active (state events)
    reason: Optional[str] = None  # Initiated | NoAnswer | AcceptedByRemote | ... (change events)
    call_id: Optional[str] = None
    topic: str = ""
    direction: Optional[str] = None  # Outgoing (the doorbell ringing out) | Incoming (e.g. the VMS opening a preview)


def _norm(value: Optional[str]) -> str:
    return re.sub(r"[^a-z0-9]", "", (value or "").lower())


_IGNORED_KEYS = {"topic", "timestamp", "method", "apiversion", "context", "type"}


def _flatten(node: Any, out: Dict[str, str]) -> None:
    """Collect every scalar key/value (and ONVIF SimpleItem Name/Value pairs) under a notification."""
    if isinstance(node, dict):
        lowered = {str(k).lower(): v for k, v in node.items()}
        if "name" in lowered and "value" in lowered and not isinstance(lowered["value"], (dict, list)):
            out.setdefault(_norm(str(lowered["name"])), str(lowered["value"]))
        for k, v in node.items():
            if isinstance(v, (dict, list)):
                _flatten(v, out)
            elif str(k).lower() not in _IGNORED_KEYS and v is not None:
                out.setdefault(_norm(str(k)), str(v))
    elif isinstance(node, list):
        for item in node:
            _flatten(item, out)


def parse_notification(message: Union[str, bytes, Dict[str, Any]]) -> Optional[CallEvent]:
    """Turn one WebSocket message into a CallEvent, or None if it is not a call event."""
    if isinstance(message, (str, bytes)):
        try:
            message = json.loads(message)
        except ValueError:
            return None
    if not isinstance(message, dict):
        return None
    params = message.get("params")
    note = params.get("notification") if isinstance(params, dict) and "notification" in params else message
    if not isinstance(note, dict):
        return None
    topic = str(note.get("topic") or message.get("topic") or "")
    if topic.endswith("Call/StateChange"):
        kind = "change"
    elif topic.endswith("Call/State"):
        kind = "state"
    else:
        return None
    items: Dict[str, str] = {}
    _flatten(note, items)
    return CallEvent(
        kind=kind,
        call_state=items.get("callstate") or (items.get("state") if kind == "state" else None),
        reason=items.get("reason"),
        call_id=items.get("callid"),
        topic=topic,
        direction=items.get("calldirection"),
    )


_ANSWERED = {"acceptedbyremote", "acceptedbydevice"}
_ENDED = {"terminated", "busy", "failed", "denied"}


class CallStateMachine:
    """Decides when Grok should pick up. feed() returns True exactly when it should."""

    def __init__(
        self,
        cooldown_seconds: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
        pickup_after_seconds: float = 0.0,
    ):
        self.cooldown_seconds = cooldown_seconds
        self.pickup_after_seconds = pickup_after_seconds
        self.pickup_deadline: Optional[float] = None  # clock() time at which tick() should fire; None = no timer
        self._picked_up_id: Optional[str] = None  # call we already answered early; its later NoAnswer is a duplicate
        self._clock = clock
        self.state = CallState.IDLE
        self.triggers = 0
        self._answered = False
        self._call_id: Optional[str] = None
        self._answered_ids: Set[str] = set()
        self._suppressed = False
        self._cooldown_until = 0.0

    # -- session guard: our own audio streams make the intercom emit call events; ignore them --
    def begin_session(self) -> None:
        self._suppressed = True
        self.pickup_deadline = None

    def end_session(self) -> None:
        self._suppressed = False
        self.state = CallState.IDLE
        self._answered = False
        self._cooldown_until = max(self._cooldown_until, self._clock() + self.cooldown_seconds)

    @property
    def in_cooldown(self) -> bool:
        return self._clock() < self._cooldown_until

    def _start_call(self, call_id: Optional[str]) -> None:
        fresh = self.state in (CallState.IDLE, CallState.NO_ANSWER)
        if fresh or (call_id and call_id != self._call_id):
            self._answered = False
        # Arm the early-pickup timer once per ring (a State/Initiated pair for one call must not restart it).
        new_ring = fresh or bool(call_id and self._call_id and call_id != self._call_id)
        if new_ring and self.pickup_after_seconds > 0 and not self._answered:
            self.pickup_deadline = self._clock() + self.pickup_after_seconds
        self.state = CallState.RINGING
        self._call_id = call_id or self._call_id

    def _cancel_pickup(self) -> None:
        self.pickup_deadline = None

    def _mark_answered(self, call_id: Optional[str]) -> None:
        self._answered = True
        self._cancel_pickup()
        if call_id:
            self._answered_ids.add(call_id)
            if len(self._answered_ids) > 200:
                self._answered_ids.clear()
        self.state = CallState.ACTIVE

    def feed(self, ev: CallEvent) -> bool:
        if self._suppressed:
            if _norm(ev.direction) != "incoming" and (
                _norm(ev.reason) in _ANSWERED or (ev.kind == "state" and _norm(ev.call_state) == "active")
            ):
                log.info("call reported answered (%s) during a Doorman session; not interrupting", ev.reason or ev.call_state)
            else:
                log.debug("ignoring %s event during an active Doorman session", ev.kind)
            return False
        call_state = _norm(ev.call_state)
        reason = _norm(ev.reason)
        if ev.kind == "state":
            if call_state == "calling":
                self._start_call(ev.call_id)
            elif call_state == "active":
                self._mark_answered(ev.call_id)
            elif call_state == "idle":
                self.state = CallState.IDLE
                self._cancel_pickup()
            return False
        # StateChange
        if _norm(ev.direction) == "incoming":
            # Incoming calls are the VMS (e.g. AXIS Camera Station) opening live preview/audio streams
            # while the bell rings. They are not a person answering the doorbell's outgoing call.
            log.debug("ignoring incoming %s event (%s)", ev.reason, ev.call_id)
            return False
        if reason == "initiated":
            self._start_call(ev.call_id)
        elif reason in _ANSWERED:
            self._mark_answered(ev.call_id)
        elif reason == "noanswer":
            return self._no_answer(ev)
        elif reason in _ENDED:
            self.state = CallState.IDLE
            self._cancel_pickup()
        return False

    def tick(self) -> bool:
        """Early pickup: True exactly once when the ring has gone unanswered for pickup_after_seconds."""
        if self._suppressed or self.pickup_deadline is None or self._clock() < self.pickup_deadline:
            return False
        self.pickup_deadline = None
        if self._answered or self.state != CallState.RINGING or self.in_cooldown:
            return False
        log.info("call has rung %ss unanswered: picking up early", self.pickup_after_seconds)
        self._picked_up_id = self._call_id
        self.state = CallState.NO_ANSWER
        self._cooldown_until = self._clock() + self.cooldown_seconds
        self.triggers += 1
        return True

    def _no_answer(self, ev: CallEvent) -> bool:
        self._cancel_pickup()
        if self._picked_up_id and ev.call_id and ev.call_id == self._picked_up_id:
            log.info("NoAnswer ignored: this call was already picked up early")
            return False
        if self._answered or self.state == CallState.ACTIVE or (ev.call_id and ev.call_id in self._answered_ids):
            log.info("NoAnswer ignored: the call was answered")
            self.state = CallState.IDLE
            return False
        if self.in_cooldown:
            log.info("NoAnswer ignored: inside the cooldown window (duplicate or recent session)")
            return False
        self.state = CallState.NO_ANSWER
        self._cooldown_until = self._clock() + self.cooldown_seconds
        self.triggers += 1
        return True


# --------------------------------------------------------------------------------------------
# VAPIX event streaming over WebSocket (/vapix/ws-data-stream?sources=events)
# --------------------------------------------------------------------------------------------

FILTER_FALLBACKS: Sequence[List[Dict[str, str]]] = (
    [{"topicFilter": "tnsaxis:Call//."}],
    [{"contentFilter": "boolean(//SimpleItem)"}],
)

Handler = Callable[[Dict[str, Any]], Union[None, Awaitable[None]]]


def configure_message(filters: List[Dict[str, str]], context: str = "doorman") -> Dict[str, Any]:
    return {
        "apiVersion": "1.0",
        "context": context,
        "method": "events:configure",
        "params": {"eventFilterList": filters},
    }


class AxisEventListener:
    """Streams intercom events and hands each raw JSON message to a handler. Reconnects forever."""

    def __init__(
        self,
        base_url: str,
        username: str,
        password: str,
        *,
        verify_tls: bool = False,
        topics: Sequence[str] = ("tnsaxis:Call/State", "tnsaxis:Call/StateChange"),
        discover: bool = False,
        backoff: Sequence[float] = (1, 2, 5, 10, 30),
    ):
        self.base_url = base_url.rstrip("/")
        self.username = username
        self.password = password
        self.verify_tls = verify_tls
        self.topics = list(topics)
        self.discover = discover
        self.backoff = list(backoff)
        self.connected = asyncio.Event()

    def _filter_sets(self) -> List[List[Dict[str, str]]]:
        if self.discover:
            return [list(f) for f in FILTER_FALLBACKS]
        return [[{"topicFilter": t} for t in self.topics]] + [list(f) for f in FILTER_FALLBACKS]

    async def _ws_url(self, session: aiohttp.ClientSession):
        """Prefer a one-shot session token (wssession.cgi); fall back to Digest on the upgrade."""
        ws_base = self.base_url.replace("https://", "wss://", 1).replace("http://", "ws://", 1)
        try:
            resp, _ = await digest_request(
                session, "GET", self.base_url + "/axis-cgi/wssession.cgi", self.username, self.password,
                verify_tls=self.verify_tls,
            )
            async with resp:
                if resp.status == 200:
                    token = (await resp.text()).strip()
                    if token:
                        return "%s/vapix/ws-data-stream?wssession=%s&sources=events" % (ws_base, token), {}
                log.info("wssession.cgi returned HTTP %s; falling back to Digest on the upgrade", resp.status)
        except Exception as exc:  # noqa: BLE001
            log.info("wssession.cgi unavailable (%s); falling back to Digest on the upgrade", exc)
        probe_url = self.base_url + "/vapix/ws-data-stream?sources=events"
        async with session.get(probe_url, ssl=ssl_param(self.verify_tls)) as probe:
            challenge = pick_digest(probe.headers.getall("WWW-Authenticate", []))
        if not challenge:
            raise ConnectionError("intercom did not offer Digest authentication for the event stream")
        auth = DigestAuth.from_challenge(self.username, self.password, challenge)
        return (
            "%s/vapix/ws-data-stream?sources=events" % ws_base,
            {"Authorization": auth.authorization("GET", request_uri(probe_url))},
        )

    async def _session_once(self, session: aiohttp.ClientSession, handler: Handler, stop: asyncio.Event) -> None:
        url, headers = await self._ws_url(session)
        filter_sets = self._filter_sets()
        index = 0
        async with session.ws_connect(url, headers=headers, ssl=ssl_param(self.verify_tls), heartbeat=30) as ws:
            await ws.send_str(json.dumps(configure_message(filter_sets[index])))
            self.connected.set()
            log.info("event stream connected (filters: %s)", filter_sets[index])
            async for msg in ws:
                if stop.is_set():
                    break
                if msg.type != aiohttp.WSMsgType.TEXT:
                    if msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                        break
                    continue
                try:
                    obj = json.loads(msg.data)
                except ValueError:
                    continue
                if isinstance(obj, dict) and obj.get("method") == "events:configure" and "error" in obj:
                    log.warning("events:configure rejected: %s", obj.get("error"))
                    index += 1
                    if index < len(filter_sets):
                        await ws.send_str(json.dumps(configure_message(filter_sets[index])))
                    else:
                        raise ConnectionError("intercom rejected every event filter we tried")
                    continue
                result = handler(obj)
                if asyncio.iscoroutine(result):
                    await result

    @staticmethod
    async def _pause(stop: asyncio.Event, seconds: float) -> None:
        try:
            await asyncio.wait_for(stop.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    async def run(self, handler: Handler, stop: Optional[asyncio.Event] = None) -> None:
        stop = stop or asyncio.Event()
        attempt = 0
        timeout = aiohttp.ClientTimeout(total=None, connect=10, sock_connect=10)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            while not stop.is_set():
                try:
                    await self._session_once(session, handler, stop)
                    attempt = 0
                    await self._pause(stop, 1.0)  # the device closed the stream; don't spin
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    delay = self.backoff[min(attempt, len(self.backoff) - 1)]
                    attempt += 1
                    log.warning("event stream error: %s: %s; retrying in %ss", type(exc).__name__, exc, delay)
                    await self._pause(stop, delay)
                self.connected.clear()
