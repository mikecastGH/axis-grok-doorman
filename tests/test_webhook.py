"""Webhook: exact X-Doorman-Signature format, HMAC calculation, retries, payload shape."""

import hashlib
import hmac
import json
import re
from datetime import datetime, timezone

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from bridge.grok_voice import CallResult, VisitorMessage
from bridge.webhook import SIGNATURE_HEADER, build_payload, post_webhook, serialize, sign, transcript_text, verify

SECRET = "whsec_test_secret"


def sample_result():
    return CallResult(
        started_at=datetime(2026, 12, 12, 21, 0, 0, tzinfo=timezone.utc),
        ended_at=datetime(2026, 12, 12, 21, 1, 5, tzinfo=timezone.utc),
        duration_seconds=65.2,
        end_reason="completed",
        visitor_message=VisitorMessage(visitor_name="Sam", affiliation="Acme", purpose="Delivery", callback_number="555-0100",
                                       package_note="Side door", urgency="low", summary="Sam left a package."),
        transcript=[{"role": "assistant", "text": "Hi, this is Grok."}, {"role": "visitor", "text": "Hi, I'm Sam."}],
    )


# ------------------------------------------------------------------ signature

def test_signature_header_format_and_hmac_are_exact():
    payload = {"event": "doorman.visit", "n": 1, "msg": "héllo"}
    raw_body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    assert serialize(payload) == raw_body
    timestamp = "1765580000"
    header = sign(SECRET, raw_body, timestamp)
    expected = hmac.new(SECRET.encode("utf-8"), f"{timestamp}.".encode("utf-8") + raw_body, hashlib.sha256).hexdigest()
    assert header == f"t={timestamp},v1={expected}"
    assert re.fullmatch(r"t=\d+,v1=[0-9a-f]{64}", header)


def test_signature_matches_known_vector():
    # Independent check: HMAC-SHA256(key="secret", msg="1700000000.{}") computed offline.
    header = sign("secret", b"{}", "1700000000")
    assert header == "t=1700000000,v1=" + hmac.new(b"secret", b"1700000000.{}", hashlib.sha256).hexdigest()


def test_default_timestamp_is_current_unix_seconds(monkeypatch):
    monkeypatch.setattr("bridge.webhook.time.time", lambda: 1765580123.9)
    assert sign(SECRET, b"{}").startswith("t=1765580123,v1=")


def test_verify_round_trip_and_rejections():
    body = serialize({"a": 1})
    header = sign(SECRET, body, "1000")
    assert verify(SECRET, header, body, now=1100)
    assert not verify(SECRET, header, body + b" ", now=1100)  # tampered body
    assert not verify("other", header, body, now=1100)  # wrong secret
    assert not verify(SECRET, header, body, now=1000 + 301)  # replay window
    assert not verify(SECRET, "garbage", body, now=1000)


# ------------------------------------------------------------------ delivery

class Receiver:
    def __init__(self, statuses=(200,)):
        self.statuses = list(statuses)
        self.requests = []

    async def handler(self, request):
        body = await request.read()
        self.requests.append((dict(request.headers), body))
        status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        return web.Response(status=status, text="ok")

    async def start(self):
        app = web.Application()
        app.router.add_post("/hook", self.handler)
        self.server = TestServer(app)
        await self.server.start_server()
        self.url = str(self.server.make_url("/hook"))
        return self

    async def stop(self):
        await self.server.close()


async def no_sleep(_):
    return None


async def test_post_sends_signed_compact_json():
    rx = await Receiver().start()
    try:
        payload = build_payload(sample_result())
        res = await post_webhook(rx.url, SECRET, payload, clock=lambda: 1765580000.0, sleep=no_sleep)
    finally:
        await rx.stop()
    assert res.ok and res.status == 200 and res.attempts == 1
    headers, body = rx.requests[0]
    assert headers["Content-Type"] == "application/json"
    assert body == json.dumps(payload, separators=(",", ":")).encode("utf-8")  # byte-exact, compact
    assert body.startswith(b'{"event":"doorman.visit","version":1,"timestamp":')  # compact separators
    assert headers[SIGNATURE_HEADER] == sign(SECRET, body, "1765580000")
    assert verify(SECRET, headers[SIGNATURE_HEADER], body, now=1765580001)


async def test_post_without_secret_sends_no_signature_header():
    rx = await Receiver().start()
    try:
        await post_webhook(rx.url, "", {"x": 1}, sleep=no_sleep)
    finally:
        await rx.stop()
    assert SIGNATURE_HEADER not in rx.requests[0][0]


async def test_retries_transient_failures_with_fresh_timestamp_each_time():
    rx = await Receiver(statuses=(503, 502, 200)).start()
    ticks = iter([100.0, 101.0, 102.0, 103.0])
    sleeps = []

    async def rec_sleep(s):
        sleeps.append(s)

    try:
        res = await post_webhook(rx.url, SECRET, {"x": 1}, clock=lambda: next(ticks), sleep=rec_sleep, backoff=1.0)
    finally:
        await rx.stop()
    assert res.ok and res.attempts == 3
    assert sleeps == [1.0, 2.0]  # exponential backoff
    stamps = [h[SIGNATURE_HEADER].split(",")[0] for h, _ in rx.requests]
    assert stamps == ["t=100", "t=101", "t=102"]


async def test_does_not_retry_client_errors():
    rx = await Receiver(statuses=(400,)).start()
    try:
        res = await post_webhook(rx.url, SECRET, {"x": 1}, sleep=no_sleep)
    finally:
        await rx.stop()
    assert not res.ok and res.status == 400 and res.attempts == 1 and len(rx.requests) == 1


async def test_gives_up_after_retries_exhausted():
    rx = await Receiver(statuses=(500,)).start()
    try:
        res = await post_webhook(rx.url, SECRET, {"x": 1}, retries=2, sleep=no_sleep)
    finally:
        await rx.stop()
    assert not res.ok and res.attempts == 3 and len(rx.requests) == 3


async def test_connection_errors_are_retried_then_reported():
    res = await post_webhook("http://127.0.0.1:9/hook", SECRET, {"x": 1}, retries=1, sleep=no_sleep, timeout=2)
    assert not res.ok and res.attempts == 2 and res.error


async def test_missing_url_is_a_clean_failure():
    res = await post_webhook("", SECRET, {"x": 1})
    assert not res.ok and "DOORMAN_WEBHOOK_URL" in res.error


# ------------------------------------------------------------------ payload

def test_payload_shape():
    p = build_payload(sample_result())
    assert p["event"] == "doorman.visit" and p["version"] == 1
    assert p["timestamp"] == "2026-12-12T21:01:05Z" and p["started_at"] == "2026-12-12T21:00:00Z"
    assert p["duration_seconds"] == 65.2 and p["end_reason"] == "completed"
    assert p["message_logged"] is True
    assert p["visitor_message"] == {
        "visitor_name": "Sam", "affiliation": "Acme", "purpose": "Delivery", "callback_number": "555-0100",
        "package_note": "Side door", "urgency": "low", "summary": "Sam left a package.",
    }
    assert p["transcript"][1] == {"role": "visitor", "text": "Hi, I'm Sam."}
    assert p["transcript_text"] == "Doorman: Hi, this is Grok.\nVisitor: Hi, I'm Sam."


def test_payload_without_message_still_tells_mike_someone_came():
    r = sample_result()
    r.visitor_message = None
    r.end_reason = "no_response"
    p = build_payload(r)
    assert p["message_logged"] is False and p["visitor_message"] is None and p["end_reason"] == "no_response"


def test_transcript_text_labels_roles():
    assert transcript_text([{"role": "visitor", "text": "a"}, {"role": "assistant", "text": "b"}]) == "Visitor: a\nDoorman: b"
