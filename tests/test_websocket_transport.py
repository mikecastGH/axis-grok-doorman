"""The real websockets client path (default_connect) against a local server: auth header + JSON events."""

import asyncio
import base64
import json

import websockets

from bridge.config import load_config
from bridge.grok_voice import GrokVoiceSession, default_connect
from tests.fakes import FakeMic, FakeSpeaker


async def test_default_connect_sends_bearer_header_and_session_flow_works_over_a_real_socket():
    seen = {}
    tone = base64.b64encode(b"\x55" * 3500).decode()

    async def server_handler(ws):
        seen["auth"] = ws.request.headers.get("Authorization")
        seen["path"] = ws.request.path
        async for raw in ws:
            ev = json.loads(raw)
            seen.setdefault("types", []).append(ev["type"])
            if ev["type"] == "session.update":
                seen["session"] = ev["session"]
                await ws.send(json.dumps({"type": "session.updated"}))
            elif ev["type"] == "response.create":
                await ws.send(json.dumps({"type": "response.created", "response": {"id": "r1"}}))
                await ws.send(json.dumps({"type": "response.output_audio.delta", "delta": tone}))
                await ws.send(json.dumps({"type": "response.output_audio.delta", "delta": tone}))
                await ws.send(json.dumps({
                    "type": "response.function_call_arguments.done", "call_id": "c1", "name": "log_visitor_message",
                    "arguments": json.dumps({"visitor_name": "Pat", "purpose": "Survey", "urgency": "low", "summary": "Pat did a survey."}),
                }))
                await ws.send(json.dumps({"type": "response.done"}))

    async with websockets.serve(server_handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        cfg = load_config(env={"XAI_API_KEY": "xai-live-ish", "AXIS_INTERCOM_PASS": "pw"})
        speaker = FakeSpeaker()
        session = GrokVoiceSession(
            cfg, FakeMic(frames=50).chunks(), speaker,
            connect=lambda url, headers: default_connect("ws://127.0.0.1:%d/v1/realtime?model=grok-voice-latest" % port, headers),
            sleep=lambda s: asyncio.sleep(s / 1000),
        )
        result = await asyncio.wait_for(session.run(), timeout=10)

    assert seen["auth"] == "Bearer xai-live-ish"
    assert seen["path"] == "/v1/realtime?model=grok-voice-latest"
    assert seen["types"][:2] == ["session.update", "response.create"]
    assert "input_audio_buffer.append" in seen["types"] and "conversation.item.create" in seen["types"]
    assert seen["session"]["voice"] == "rex"
    assert result.end_reason == "completed" and result.visitor_message.visitor_name == "Pat"
    assert speaker.audio == b"\x55" * 7000
