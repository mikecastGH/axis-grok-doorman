"""Entry point.

    python -m bridge.main                  run for real: listen to the intercom, answer on NoAnswer
    python -m bridge.main --dry-run        listen and log what WOULD happen; no audio, no Grok
    python -m bridge.main --simulate       rehearse the whole flow offline with a mock Grok (touches nothing)
    python -m bridge.main --discover-events 120   print the intercom's event stream (read-only) to verify topics
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import signal
import sys
from pathlib import Path
from typing import List, Optional

from .axis_audio import MicReader, SpeakerWriter
from .axis_events import AxisEventListener, parse_notification
from .config import Config, ConfigError, load_config
from .doorman import Doorman

log = logging.getLogger("doorman")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="doorman", description="Grok answers the door when nobody else does.")
    p.add_argument("--env-file", default=".env", help="path to the .env file (default: ./.env)")
    p.add_argument("--dry-run", action="store_true", help="detect NoAnswer and log it; never open audio or call Grok")
    p.add_argument("--simulate", action="store_true", help="offline end-to-end rehearsal; never contacts the intercom")
    p.add_argument("--scenario", default="no-answer", choices=["no-answer", "answered", "visitor-hangup"], help="simulated call outcome")
    p.add_argument("--live-grok", action="store_true", help="with --simulate: talk to the real xAI API (silent synthetic mic, no intercom)")
    p.add_argument("--post-webhook", action="store_true", help="with --simulate: actually POST the summary to DOORMAN_WEBHOOK_URL")
    p.add_argument("--discover-events", type=int, metavar="SECONDS", help="print raw intercom events for N seconds (read-only), then exit")
    p.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    return p


def _install_stop(loop: asyncio.AbstractEventLoop, stop: asyncio.Event) -> None:
    def request_stop(*_: object) -> None:
        loop.call_soon_threadsafe(stop.set)

    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):  # Windows event loops
            try:
                signal.signal(sig, request_stop)
            except (ValueError, OSError):
                pass


def _listener(cfg: Config, discover: bool = False) -> AxisEventListener:
    return AxisEventListener(
        cfg.base_url, cfg.intercom_user, cfg.intercom_pass,
        verify_tls=cfg.verify_tls, topics=cfg.event_topics, discover=discover,
    )


async def run_live(cfg: Config) -> int:
    doorman = Doorman(
        cfg,
        mic_factory=lambda: MicReader(cfg.base_url, cfg.intercom_user, cfg.intercom_pass, verify_tls=cfg.verify_tls),
        speaker_factory=lambda: SpeakerWriter(cfg.base_url, cfg.intercom_user, cfg.intercom_pass, verify_tls=cfg.verify_tls),
    )
    stop = asyncio.Event()
    _install_stop(asyncio.get_running_loop(), stop)
    log.info("listening to %s for NoAnswer%s%s", cfg.intercom_host,
             " or %ss of unanswered ringing" % cfg.pickup_after_seconds if cfg.pickup_after_seconds else "",
             " (DRY RUN)" if cfg.dry_run else "")
    listener_task = asyncio.create_task(_listener(cfg).run(doorman.on_message, stop))
    await stop.wait()
    log.info("shutting down")
    listener_task.cancel()
    await asyncio.gather(listener_task, return_exceptions=True)
    await doorman.close()
    await doorman.wait_idle()
    return 0


async def run_discover(cfg: Config, seconds: int) -> int:
    stop = asyncio.Event()
    _install_stop(asyncio.get_running_loop(), stop)
    seen = {"n": 0}

    def show(message: dict) -> None:
        seen["n"] += 1
        event = parse_notification(message)
        tag = "CALL-EVENT %s" % event if event else "event"
        print("%s %s" % (tag, json.dumps(message)[:600]), flush=True)

    listener = _listener(cfg, discover=True)
    task = asyncio.create_task(listener.run(show, stop))
    print("Read-only: listening for %d s. Press the intercom button (and don't answer) to see call events." % seconds, flush=True)
    try:
        await asyncio.wait_for(stop.wait(), timeout=seconds)
    except asyncio.TimeoutError:
        pass
    stop.set()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    print("done: %d events seen" % seen["n"])
    return 0


async def run_simulate(cfg: Config, args: argparse.Namespace) -> int:
    from .simulate import run_simulation

    summary = await run_simulation(
        cfg, args.scenario, live_grok=args.live_grok, post=args.post_webhook, out_dir=Path("simulate_out")
    )
    print(json.dumps(summary, indent=2))
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=getattr(logging, args.log_level), format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    try:
        cfg = load_config(env_file=args.env_file)
        if args.dry_run:
            cfg = _replace(cfg, dry_run=True)
        if args.simulate:
            if args.live_grok:
                cfg.require(need_grok=True, need_intercom=False)
            if args.post_webhook and not cfg.webhook_url:
                raise ConfigError("--post-webhook needs DOORMAN_WEBHOOK_URL")
            return asyncio.run(run_simulate(cfg, args))
        if args.discover_events:
            cfg.require(need_grok=False, need_intercom=True)
            return asyncio.run(run_discover(cfg, args.discover_events))
        cfg.require(need_grok=not cfg.dry_run, need_intercom=True)
        return asyncio.run(run_live(cfg))
    except ConfigError as exc:
        print("configuration error: %s (see config.example.env)" % exc, file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


def _replace(cfg: Config, **changes) -> Config:
    from dataclasses import replace

    return replace(cfg, **changes)


if __name__ == "__main__":
    sys.exit(main())
