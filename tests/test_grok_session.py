"""Grok session: config payload, conversation flow, function-call handling, barge-in, limits."""

import asyncio
import base64
import json
from dataclasses import replace

import pytest

from bridge.config import load_config
from bridge.grok_voice import (
    LOG_VISITOR_MESSAGE_TOOL, GrokVoiceSession, VisitorMessage, build_session_update,
)
from bridge.mock_grok import mock_connect
from tests.fakes import FakeMic, FakeSpeaker

ENV = {"XAI_API_KEY": "xai-test-key", "AXIS_INTERCOM_PASS": "pw", "AXIS_INTERCOM_HOST": "192.0.2.10"}


@pytest.fixture
def cfg():
    # idle timeout is scaled down 1000x by fast_sleep(), so 120 s -> 120 ms: longer than the mock visitor's reply time
    return load_config(env={**ENV, "IDLE_TIMEOUT_MS": "120000"})


def cue_texts(events):
    """Text of every 'Door system:' cue the bridge injected as a user message."""
    out = []
    for e in events:
        if e.get("type") == "conversation.item.create" and e["item"].get("type") == "message":
            assert e["item"]["role"] == "user"  # a user-role item is what makes Grok take a turn
            text = e["item"]["content"][0]["text"]
            assert text.startswith("Door system: ")
            out.append(text)
    return out


def fast_sleep(scale=1000.0):
    async def _sleep(s):
        await asyncio.sleep(s / scale)
    return _sleep


def make(cfg, connect, mic=None, speaker=None, **kw):
    speaker = speaker or FakeSpeaker()
    kw.setdefault("sleep", fast_sleep())
    session = GrokVoiceSession(cfg, (mic or FakeMic()).chunks(), speaker, connect=connect, **kw)
    return session, speaker


# ------------------------------------------------------------------ session.update payload

def test_session_update_configures_rex_pcmu_server_vad_and_tool(cfg):
    ev = build_session_update(cfg)
    s = ev["session"]
    assert ev["type"] == "session.update"
    assert s["voice"] == "rex"
    assert s["audio"]["input"]["format"] == {"type": "audio/pcmu"}
    assert s["audio"]["output"]["format"] == {"type": "audio/pcmu"}
    assert "rate" not in s["audio"]["input"]["format"]  # mu-law is always 8 kHz
    # only documented turn_detection fields: the server's own idle re-engagement is off (the bridge handles silence)
    assert s["turn_detection"] == {"type": "server_vad"}
    assert s["tools"] == [LOG_VISITOR_MESSAGE_TOOL]
    tool = s["tools"][0]
    assert tool["type"] == "function" and tool["name"] == "log_visitor_message"
    props = tool["parameters"]["properties"]
    assert set(props) == {"visitor_name", "affiliation", "purpose", "callback_number", "package_note", "urgency", "summary"}
    assert props["urgency"]["enum"] == ["low", "normal", "high"]
    assert set(tool["parameters"]["required"]) <= set(props)


def test_session_update_carries_the_guardrail_prompt(cfg):
    text = build_session_update(cfg)["session"]["instructions"]
    assert "Mike can't come to the door right now" in text
    for must in ("NEVER say, hint or imply that Mike is away", "unlock", "DTMF", "log_visitor_message"):
        assert must in text
    assert "<!--" not in text  # the authoring comment is stripped


def test_voice_follows_config():
    c = load_config(env={**ENV, "GROK_VOICE": "Ara"})
    assert build_session_update(c)["session"]["voice"] == "ara"


# ------------------------------------------------------------------ full visits

async def test_full_visit_greets_logs_message_and_hangs_up(cfg):
    connect = mock_connect()
    session, speaker = make(cfg, connect)
    result = await asyncio.wait_for(session.run(), timeout=10)
    conn = connect.holder["conn"]

    assert conn.url == "wss://api.x.ai/v1/realtime?model=grok-voice-latest"
    assert conn.headers == {"Authorization": "Bearer xai-test-key"}
    types = [e["type"] for e in conn.received]
    assert types[0] == "session.update"
    assert types[1] == "response.create"  # Grok speaks first, right after the session is ready
    assert types.count("response.create") == 1  # no duplicate goodbye after the tool call

    # mic frames were forwarded verbatim as base64 mu-law
    appends = conn.of_type("input_audio_buffer.append")
    assert appends and base64.b64decode(appends[0]["audio"]) == b"\x7f" * 160

    # Grok's mu-law reached the speaker untouched (greeting + goodbye)
    assert len(speaker.audio) == 4800 + 6400

    # function call answered with the same call_id
    out = conn.of_type("conversation.item.create")[0]["item"]
    assert out["type"] == "function_call_output" and out["call_id"].startswith("call_resp_")
    assert json.loads(out["output"]) == {"status": "logged"}

    assert result.end_reason == "completed"
    assert result.visitor_message.visitor_name == "Sam"
    assert result.visitor_message.affiliation == "Acme Delivery"
    assert result.visitor_message.urgency == "low"
    assert result.visitor_message.package_note == "Left by the side door"
    roles = [t["role"] for t in result.transcript]
    assert roles[0] == "assistant" and "visitor" in roles and roles[-1] == "assistant"
    assert "Mike can't come to the door right now" in result.transcript[0]["text"]
    assert result.duration_seconds >= 0 and result.errors == []


async def test_goodbye_requested_when_tool_arrives_without_spoken_goodbye(cfg):
    connect = mock_connect(farewell_audio_in_tool_response=False)
    session, speaker = make(cfg, connect)
    result = await asyncio.wait_for(session.run(), timeout=10)
    conn = connect.holder["conn"]
    assert len(conn.of_type("response.create")) == 2
    assert all("response" not in c for c in conn.of_type("response.create"))  # cues are text items, not instructions
    assert "goodbye" in cue_texts(conn.received)[0].lower()
    assert result.end_reason == "completed"
    assert len(speaker.audio) == 4800 + 6400


async def test_hangup_waits_for_speaker_to_drain(cfg):
    drained = []

    class SlowSpeaker(FakeSpeaker):
        async def drain(self, timeout=0):
            await asyncio.sleep(0.05)
            drained.append(True)
            return True

    session, _ = make(cfg, mock_connect(), speaker=SlowSpeaker())
    result = await asyncio.wait_for(session.run(), timeout=10)
    assert drained and result.end_reason == "completed"


async def test_invalid_tool_arguments_do_not_hang_up(cfg):
    connect = mock_connect(raw_tool_arguments="{not json", farewell_audio_in_tool_response=True)
    session, _ = make(replace(cfg, max_call_seconds=3600), connect, mic=FakeMic(frames=60))
    result = await asyncio.wait_for(session.run(), timeout=10)
    out = json.loads(connect.holder["conn"].of_type("conversation.item.create")[0]["item"]["output"])
    assert out["status"] == "error"
    assert result.visitor_message is None
    assert result.end_reason == "mic_closed"  # nothing was logged, so the call did not end "successfully"


async def test_silent_visitor_ends_after_a_few_unanswered_prompts(cfg):
    connect = mock_connect(visitor_silent=True)
    session, _ = make(replace(cfg, idle_timeout_ms=15000), connect, mic=FakeMic(frames=2000))
    result = await asyncio.wait_for(session.run(), timeout=10)
    assert result.end_reason == "no_response"
    assert result.visitor_message is None


async def test_max_call_seconds_asks_for_wrap_up_then_ends(cfg):
    c = replace(cfg, max_call_seconds=10)
    connect = mock_connect(speech_after_bytes=10**9)
    session, _ = make(c, connect, mic=FakeMic(frames=100000, delay=0.001))
    result = await asyncio.wait_for(session.run(), timeout=10)
    creates = connect.holder["conn"].of_type("response.create")
    assert result.end_reason == "max_duration"
    assert any("wrap up" in c.lower() for c in cue_texts(connect.holder["conn"].received))


async def test_auth_failure_is_reported(cfg):
    connect = mock_connect(auth_error=True)
    session, _ = make(cfg, connect)
    result = await asyncio.wait_for(session.run(), timeout=10)
    assert result.end_reason == "error"
    assert any("invalid_api_key" in e for e in result.errors)


async def test_connection_failure_is_reported(cfg):
    def boom(url, headers):
        raise ConnectionRefusedError("nope")

    session, speaker = make(cfg, boom)
    result = await session.run()
    assert result.end_reason == "error" and "ConnectionRefusedError" in result.errors[0]
    assert speaker.cleared >= 1


async def test_mic_gate_sends_silence_while_speaker_is_playing(cfg):
    c = replace(cfg, mic_gate_while_speaking=True)
    speaker = FakeSpeaker()
    speaker.pending_ms = 500
    connect = mock_connect(speech_after_bytes=10**9)
    session, _ = make(c, connect, mic=FakeMic(frames=20), speaker=speaker)
    await asyncio.wait_for(session.run(), timeout=10)
    audio = [base64.b64decode(e["audio"]) for e in connect.holder["conn"].of_type("input_audio_buffer.append")]
    assert audio and all(a == b"\xff" * 160 for a in audio)


# ------------------------------------------------------------------ barge-in (event-level)

class StubWS:
    def __init__(self):
        self.sent = []

    async def send(self, raw):
        self.sent.append(json.loads(raw))


async def test_speech_started_clears_speaker_and_cancels_active_response(cfg):
    session, speaker = make(cfg, mock_connect())
    session._ws = StubWS()
    await session._handle({"type": "response.created"})
    await session._handle({"type": "input_audio_buffer.speech_started"})
    assert speaker.cleared == 1
    assert [e["type"] for e in session._ws.sent] == ["response.cancel"]


async def test_speech_started_when_idle_only_clears_speaker(cfg):
    session, speaker = make(cfg, mock_connect())
    session._ws = StubWS()
    await session._handle({"type": "input_audio_buffer.speech_started"})
    assert speaker.cleared == 1 and session._ws.sent == []


async def test_audio_deltas_are_written_to_speaker_verbatim(cfg):
    session, speaker = make(cfg, mock_connect())
    payload = bytes(range(200))
    await session._handle({"type": "response.output_audio.delta", "delta": base64.b64encode(payload).decode()})
    await session._handle({"type": "response.audio.delta", "delta": base64.b64encode(b"\x01\x02").decode()})
    assert speaker.audio == payload + b"\x01\x02"


async def test_transcript_deltas_and_cumulative_updates(cfg):
    session, _ = make(cfg, mock_connect())
    await session._handle({"type": "response.output_audio_transcript.delta", "item_id": "a", "delta": "Hello "})
    await session._handle({"type": "response.output_audio_transcript.delta", "item_id": "a", "delta": "there"})
    await session._handle({"type": "conversation.item.input_audio_transcription.updated", "item_id": "v", "transcript": "hi"})
    await session._handle({"type": "conversation.item.input_audio_transcription.updated", "item_id": "v", "transcript": "hi I'm Sam"})
    assert session.transcript.to_list() == [
        {"role": "assistant", "text": "Hello there"}, {"role": "visitor", "text": "hi I'm Sam"},
    ]


# ------------------------------------------------------------------ VisitorMessage

def test_visitor_message_normalises_arguments():
    m = VisitorMessage.from_arguments({"visitor_name": "  Dana ", "urgency": "URGENT!!", "summary": None, "purpose": "Survey"})
    assert m.visitor_name == "Dana" and m.urgency == "normal" and m.summary == "" and m.purpose == "Survey"
    assert set(m.to_dict()) == {"visitor_name", "affiliation", "purpose", "callback_number", "package_note", "urgency", "summary"}
    assert VisitorMessage.from_arguments({}).visitor_name == "unknown"


async def test_custom_alias_reaches_the_session_instructions_and_mock_greeting():
    from bridge.config import load_config
    from bridge.mock_grok import MockGrokConnection
    custom = load_config(env={"DOORMAN_ALIAS": "Jon", "XAI_API_KEY": "k", "AXIS_INTERCOM_PASS": "pw"})
    text = build_session_update(custom)["session"]["instructions"]
    assert "Hey, this is Jon \u2014 Mike can't come to the door right now, how can I help you?" in text
    assert "{ALIAS}" not in text
    assert MockGrokConnection(alias=custom.doorman_alias).alias == "Jon"
    assert MockGrokConnection().alias == "Rick"


# ------------------------------------------------------------------ silence handling (bridge-side nudges)

async def _settle():
    for _ in range(5):
        await asyncio.sleep(0.005)


def quiet_session(cfg):
    session, speaker = make(replace(cfg, idle_timeout_ms=1000), mock_connect(), sleep=lambda s: asyncio.sleep(0))
    session._ws = StubWS()
    return session


def creates_of(session):
    """The bridge's cues (each is a user text item followed by a plain response.create)."""
    sent = session._ws.sent
    cues = cue_texts(sent)
    assert len([e for e in sent if e["type"] == "response.create"]) == len(cues)
    return cues


async def _visitor_turn_then_reply(session):
    await session._handle({"type": "input_audio_buffer.speech_started"})
    await session._handle({"type": "input_audio_buffer.speech_stopped"})
    await session._handle({"type": "response.created"})
    await session._handle({"type": "response.done"})


async def test_quiet_after_visitor_spoke_gets_a_checkin_that_does_not_repeat_the_greeting(cfg):
    session = quiet_session(cfg)
    await _visitor_turn_then_reply(session)
    await _settle()
    sent = creates_of(session)
    assert len(sent) == 1
    text = sent[0]
    assert "gone quiet" in text and "Do not repeat your greeting" in text


async def test_third_quiet_check_asks_to_wrap_up_and_log(cfg):
    session = quiet_session(cfg)
    await _visitor_turn_then_reply(session)
    for _ in range(2):
        await _settle()
        await session._handle({"type": "response.created"})
        await session._handle({"type": "response.done"})
    await _settle()
    texts = creates_of(session)
    assert len(texts) == 3
    assert "gone quiet" in texts[0] and "gone quiet" in texts[1]
    assert "goodbye" in texts[2] and "log_visitor_message" in texts[2]


async def test_visitor_speaking_cancels_the_silence_timer(cfg):
    session = quiet_session(cfg)
    session.speaker.drain = lambda timeout=0: asyncio.sleep(0.05)  # keep the timer pending
    await session._handle({"type": "response.created"})
    await session._handle({"type": "response.done"})
    await session._handle({"type": "input_audio_buffer.speech_started"})
    await asyncio.sleep(0.1)
    assert creates_of(session) == []


async def test_no_nudge_while_a_response_is_generating_or_visitor_is_talking(cfg):
    session = quiet_session(cfg)
    await session._handle({"type": "response.created"})
    await asyncio.sleep(0.02)
    assert creates_of(session) == []
    await session._handle({"type": "input_audio_buffer.speech_started"})
    await session._handle({"type": "response.done"})  # cancelled response finishing while the visitor is mid-sentence
    await asyncio.sleep(0.02)
    assert creates_of(session) == []


async def test_silent_visitor_nudge_is_gentle_and_never_a_new_greeting(cfg):
    session = quiet_session(cfg)
    await session._handle({"type": "response.created"})
    await session._handle({"type": "response.done"})  # the greeting finished, visitor said nothing
    await _settle()
    text = creates_of(session)[0]
    assert "not said anything" in text and "leave a message for Mike" in text and "Do not repeat your greeting" in text


async def test_idle_timeout_zero_disables_the_nudges(cfg):
    session, _ = make(replace(cfg, idle_timeout_ms=0), mock_connect(), sleep=lambda s: asyncio.sleep(0))
    session._ws = StubWS()
    await session._handle({"type": "response.created"})
    await session._handle({"type": "response.done"})
    await _settle()
    assert creates_of(session) == []


async def test_session_update_never_uses_the_servers_idle_reengagement(cfg):
    assert "idle_timeout_ms" not in build_session_update(cfg)["session"]["turn_detection"]
