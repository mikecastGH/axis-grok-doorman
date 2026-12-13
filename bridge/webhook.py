"""Deliver the visit summary to the Doorman bot's webhook, HMAC-signed (Stripe-style).

    X-Doorman-Signature: t=<unix seconds>,v1=<hex HMAC-SHA256 of "<t>." + raw body>

The signature covers the exact bytes we send, so receivers must verify against the raw request body.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

import aiohttp

from .grok_voice import CallResult

log = logging.getLogger("doorman.webhook")

SIGNATURE_HEADER = "X-Doorman-Signature"
RETRY_STATUSES = {408, 425, 429, 500, 502, 503, 504}


def serialize(payload: Dict[str, Any]) -> bytes:
    return json.dumps(payload, separators=(",", ":")).encode("utf-8")


def sign(secret: str, raw_body: bytes, timestamp: Optional[str] = None) -> str:
    """Return the X-Doorman-Signature header value for raw_body."""
    timestamp = timestamp if timestamp is not None else str(int(time.time()))
    sig = hmac.new(secret.encode("utf-8"), f"{timestamp}.".encode("utf-8") + raw_body, hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={sig}"


def verify(secret: str, header: str, raw_body: bytes, *, tolerance: int = 300, now: Optional[float] = None) -> bool:
    """Receiver-side check (reference implementation for the Doorman bot)."""
    try:
        parts = dict(item.split("=", 1) for item in header.split(","))
        timestamp, provided = parts["t"], parts["v1"]
        age = abs((now if now is not None else time.time()) - int(timestamp))
    except (KeyError, ValueError):
        return False
    if age > tolerance:
        return False
    expected = sign(secret, raw_body, timestamp).split("v1=", 1)[1]
    return hmac.compare_digest(expected, provided)


def transcript_text(transcript: List[Dict[str, str]]) -> str:
    names = {"visitor": "Visitor", "assistant": "Doorman"}
    return "\n".join("%s: %s" % (names.get(t["role"], t["role"]), t["text"]) for t in transcript)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def build_payload(result: CallResult, *, dry_run: bool = False) -> Dict[str, Any]:
    message = result.visitor_message.to_dict() if result.visitor_message else None
    return {
        "event": "doorman.visit",
        "version": 1,
        "timestamp": _iso(result.ended_at),
        "started_at": _iso(result.started_at),
        "duration_seconds": result.duration_seconds,
        "end_reason": result.end_reason,
        "message_logged": message is not None,
        "visitor_message": message,
        "transcript": result.transcript,
        "transcript_text": transcript_text(result.transcript),
        "errors": result.errors,
        "dry_run": dry_run,
    }


@dataclass
class WebhookResult:
    ok: bool
    status: Optional[int] = None
    attempts: int = 0
    error: Optional[str] = None


async def post_webhook(
    url: str,
    secret: str,
    payload: Dict[str, Any],
    *,
    session: Optional[aiohttp.ClientSession] = None,
    retries: int = 3,
    backoff: float = 1.0,
    sleep: Callable[[float], Any] = asyncio.sleep,
    clock: Callable[[], float] = time.time,
    timeout: float = 15.0,
) -> WebhookResult:
    """POST the payload; retry transient failures (network errors, 408/425/429/5xx) with backoff."""
    if not url:
        return WebhookResult(ok=False, error="no DOORMAN_WEBHOOK_URL configured")
    raw_body = serialize(payload)
    own = session is None
    session = session or aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout))
    last = WebhookResult(ok=False)
    try:
        for attempt in range(1, retries + 2):
            headers = {"Content-Type": "application/json"}
            if secret:
                headers[SIGNATURE_HEADER] = sign(secret, raw_body, str(int(clock())))
            try:
                async with session.post(url, data=raw_body, headers=headers) as resp:
                    last = WebhookResult(ok=200 <= resp.status < 300, status=resp.status, attempts=attempt)
                    if last.ok:
                        log.info("webhook delivered (HTTP %s, attempt %d)", resp.status, attempt)
                        return last
                    if resp.status not in RETRY_STATUSES:
                        last.error = "HTTP %s (not retrying)" % resp.status
                        log.error("webhook rejected: %s", last.error)
                        return last
                    last.error = "HTTP %s" % resp.status
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                last = WebhookResult(ok=False, attempts=attempt, error="%s: %s" % (type(exc).__name__, exc))
            if attempt <= retries:
                delay = backoff * (2 ** (attempt - 1))
                log.warning("webhook attempt %d failed (%s); retrying in %.1fs", attempt, last.error, delay)
                await sleep(delay)
        log.error("webhook failed after %d attempts: %s", last.attempts, last.error)
        return last
    finally:
        if own:
            await session.close()
