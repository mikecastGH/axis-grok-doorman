"""End to end: intercom events -> state machine -> Grok (mock) -> signed webhook (real HTTP server)."""

import asyncio

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from bridge.axis_events import CallEvent
from bridge.config import load_config
from bridge.doorman import Doorman
from bridge.grok_voice import GrokVoiceSession
from bridge.mock_grok import mock_connect
from bridge.simulate import run_simulation, scenario_events
from bridge.webhook import SIGNATURE_HEADER, verify
from tests.fakes import FakeMic, FakeSpeaker

SECRET = "e2e-secret"


def state(s, cid="1"):
    return CallEvent(kind="state", call_state=s, call_id=cid)


def change(r, cid="1"):
    return CallEvent(kind="change", reason=r, call_id=cid)


class Rig:
    def __init__(self, cfg, **mock_kwargs):
        self.cfg = cfg
        self.speaker = FakeSpeaker()
        self.mics = 0
        self.groks = 0
        self.posted = []
        self.connect = mock_connect(**mock_kwargs)

        def grok_factory(c, mic, spk):
            self.groks += 1
            async def fast(s):
                await asyncio.sleep(s / 1000)
            return GrokVoiceSession(c, mic, spk, connect=self.connect, sleep=fast)

        def mic_factory():
            self.mics += 1
            return FakeMic()

        async def poster(payload):
            from bridge.webhook import WebhookResult
            self.posted.append(payload)
            return WebhookResult(ok=True, status=200, attempts=1)

        self.doorman = Doorman(cfg, mic_factory=mic_factory, speaker_factory=lambda: self.speaker,
                               grok_factory=grok_factory, poster=poster)


@pytest.fixture
def cfg():
    return load_config(env={"XAI_API_KEY": "k", "AXIS_INTERCOM_PASS": "pw", "AXIS_INTERCOM_HOST": "192.0.2.10",
                            "IDLE_TIMEOUT_MS": "120000"})  # sleeps run 1000x fast in these tests


async def feed(doorman, events):
    for e in events:
        doorman.on_event(e)
    await doorman.wait_idle()


async def test_unanswered_call_makes_grok_answer_and_post_the_summary(cfg):
    rig = Rig(cfg)
    await feed(rig.doorman, [change("Initiated"), state("Calling"), change("NoAnswer"), state("Idle")])
    assert rig.groks == 1 and rig.mics == 1 and rig.speaker.started and rig.speaker.stopped
    assert len(rig.posted) == 1
    p = rig.posted[0]
    assert p["event"] == "doorman.visit" and p["visitor_message"]["visitor_name"] == "Sam" and p["end_reason"] == "completed"
    assert rig.speaker.audio  # Grok's greeting + goodbye were played


async def test_call_answered_on_iphone_never_wakes_grok(cfg):
    rig = Rig(cfg)
    await feed(rig.doorman, [change("Initiated"), state("Calling"), change("AcceptedByRemote"), state("Active"), change("Terminated"), state("Idle")])
    assert rig.groks == 0 and rig.mics == 0 and rig.posted == [] and not rig.speaker.started


async def test_ringing_alone_never_wakes_grok(cfg):
    rig = Rig(cfg)
    await feed(rig.doorman, [change("Initiated"), state("Calling")])
    assert rig.groks == 0


async def test_duplicate_noanswer_events_start_only_one_session(cfg):
    rig = Rig(cfg)
    await feed(rig.doorman, [change("Initiated"), state("Calling"), change("NoAnswer"), change("NoAnswer"), state("Idle"), change("NoAnswer")])
    assert rig.groks == 1 and len(rig.posted) == 1


async def test_intercom_events_caused_by_our_own_audio_do_not_retrigger(cfg):
    rig = Rig(cfg)
    rig.doorman.on_event(change("NoAnswer"))
    # While the session runs the intercom reports a fresh (VMS) call because we opened audio streams.
    rig.doorman.on_event(change("Initiated", "2"))
    rig.doorman.on_event(state("Calling", "2"))
    rig.doorman.on_event(change("NoAnswer", "2"))
    await rig.doorman.wait_idle()
    assert rig.groks == 1
    rig.doorman.on_event(change("NoAnswer", "3"))  # right after the session: still in cooldown
    await rig.doorman.wait_idle()
    assert rig.groks == 1


async def test_dry_run_logs_but_opens_nothing(cfg):
    from dataclasses import replace
    rig = Rig(replace(cfg, dry_run=True))
    await feed(rig.doorman, [change("Initiated"), state("Calling"), change("NoAnswer")])
    assert rig.groks == 0 and rig.mics == 0 and not rig.speaker.started and rig.posted == []
    assert rig.doorman.machine.triggers == 1  # it did detect the missed call


async def test_failure_to_open_the_speaker_still_notifies(cfg):
    rig = Rig(cfg)

    async def broken_start():
        raise ConnectionRefusedError("intercom unreachable")

    rig.speaker.start = broken_start
    await feed(rig.doorman, [change("NoAnswer")])
    assert rig.groks == 0 and len(rig.posted) == 1
    assert rig.posted[0]["end_reason"] == "error" and rig.posted[0]["message_logged"] is False
    assert "ConnectionRefusedError" in rig.posted[0]["errors"][0]


async def test_raw_websocket_messages_drive_the_same_flow(cfg):
    rig = Rig(cfg)
    ws_msg = lambda topic, **data: {"method": "events:notify", "params": {"notification": {"topic": topic, "message": {"data": data}}}}  # noqa: E731
    rig.doorman.on_message(ws_msg("tnsaxis:Call/StateChange", Reason="Initiated"))
    rig.doorman.on_message(ws_msg("tnsaxis:Call/State", CallState="Calling"))
    assert rig.doorman.on_message(ws_msg("tnsaxis:Call/StateChange", Reason="NoAnswer")) is True
    assert rig.doorman.on_message({"method": "events:notify", "topic": "tns1:Device/tnsaxis:IO/Port"}) is False
    await rig.doorman.wait_idle()
    assert rig.groks == 1


async def test_real_signed_webhook_delivery(cfg):
    received = {}

    async def handler(request):
        received["headers"] = dict(request.headers)
        received["body"] = await request.read()
        return web.Response(text="ok")

    app = web.Application()
    app.router.add_post("/doorman", handler)
    server = TestServer(app)
    await server.start_server()
    try:
        from dataclasses import replace
        c = replace(cfg, webhook_url=str(server.make_url("/doorman")), webhook_secret=SECRET)
        connect = mock_connect()
        doorman = Doorman(
            c, mic_factory=lambda: FakeMic(), speaker_factory=lambda: FakeSpeaker(),
            grok_factory=lambda cc, mic, spk: GrokVoiceSession(cc, mic, spk, connect=connect, sleep=lambda s: asyncio.sleep(s / 1000)),
        )
        await feed(doorman, [change("NoAnswer")])
    finally:
        await server.close()
    assert doorman.last_webhook.ok
    assert verify(SECRET, received["headers"][SIGNATURE_HEADER], received["body"])
    assert b'"visitor_name":"Sam"' in received["body"]


# ------------------------------------------------------------------ the --simulate path

@pytest.mark.parametrize("name", ["no-answer", "answered", "visitor-hangup"])
def test_scenarios_exist(name):
    assert scenario_events(name)


async def test_simulation_no_answer(cfg, tmp_path):
    out = await run_simulation(cfg, "no-answer", out_dir=tmp_path)
    assert out["grok_answered"] is True
    assert out["payload"]["visitor_message"]["visitor_name"] == "Sam"
    assert (tmp_path / "grok_said.wav").read_bytes()[:4] == b"RIFF"


async def test_simulation_answered_leaves_grok_silent(cfg, tmp_path):
    out = await run_simulation(cfg, "answered", out_dir=tmp_path)
    assert out["grok_answered"] is False and out["payload"] is None


# ------------------------------------------------------------------ early pickup (PICKUP_AFTER_SECONDS)

class FakeTime:
    """A clock plus a sleep() that advances it, so a 30 s ring takes no real time."""

    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    async def sleep(self, s):
        self.t += s
        await asyncio.sleep(0)


def pickup_rig(cfg, **cfg_overrides):
    from dataclasses import replace
    rig = Rig(replace(cfg, pickup_after_seconds=30, **cfg_overrides))
    ft = FakeTime()
    rig.doorman = Doorman(
        rig.cfg, mic_factory=lambda: FakeMic(), speaker_factory=lambda: rig.speaker,
        grok_factory=lambda c, mic, spk: (setattr(rig, "groks", rig.groks + 1) or GrokVoiceSession(
            c, mic, spk, connect=rig.connect, sleep=lambda s: asyncio.sleep(s / 1000))),
        poster=rig.doorman._poster, clock=ft, sleep=ft.sleep,
    )
    return rig, ft


def out(r, cid="Out-10"):
    return CallEvent(kind="change", reason=r, call_id=cid, direction="Outgoing")


def preview(cid):
    return CallEvent(kind="change", reason="AcceptedByDevice", call_id=cid, direction="Incoming")


async def test_unanswered_ring_is_picked_up_after_the_timeout_and_the_late_noanswer_is_ignored(cfg):
    rig, ft = pickup_rig(cfg)
    d = rig.doorman
    d.on_event(state("Calling", None))
    d.on_event(out("Initiated"))
    for cid in ("In-11", "In-12"):
        d.on_event(preview(cid))
    assert rig.groks == 0
    await d.wait_idle()  # nothing yet
    await asyncio.sleep(0.05)
    await d.wait_idle()
    assert rig.groks == 1 and len(rig.posted) == 1  # fake sleep jumped 30 s; Grok answered
    assert rig.posted[0]["visitor_message"]["visitor_name"] == "Sam"
    ft.t += 30  # the VMS finally gives up
    d.on_event(out("NoAnswer"))
    d.on_event(state("Idle", None))
    await d.wait_idle()
    assert rig.groks == 1 and len(rig.posted) == 1
    await d.close()


async def test_answering_before_the_timeout_prevents_early_pickup(cfg):
    rig, ft = pickup_rig(cfg)
    d = rig.doorman
    d.on_event(state("Calling", None))
    d.on_event(out("Initiated"))
    d.on_event(out("AcceptedByRemote"))  # Mike picked up his phone
    d.on_event(state("Active", None))
    await asyncio.sleep(0.05)
    await d.wait_idle()
    assert rig.groks == 0 and rig.posted == []
    await d.close()


async def test_early_pickup_in_dry_run_opens_nothing(cfg):
    rig, ft = pickup_rig(cfg, dry_run=True)
    d = rig.doorman
    d.on_event(state("Calling", None))
    d.on_event(out("Initiated"))
    await asyncio.sleep(0.05)
    await d.wait_idle()
    assert d.machine.triggers == 1
    assert rig.groks == 0 and not rig.speaker.started and rig.posted == []
    await d.close()


async def test_noanswer_still_works_when_it_arrives_before_the_timeout(cfg):
    rig, ft = pickup_rig(cfg)
    d = rig.doorman
    d.on_event(state("Calling", None))
    d.on_event(out("Initiated"))
    d.on_event(out("NoAnswer"))
    await d.wait_idle()
    await asyncio.sleep(0.05)
    await d.wait_idle()
    assert rig.groks == 1  # exactly one session, not two
    await d.close()
