"""The VAPIX WebSocket event client against a fake intercom (session token, filter fallback, parsing)."""

import asyncio
import json

from aiohttp import web
from aiohttp.test_utils import TestServer

from bridge.axis_events import AxisEventListener, CallStateMachine, parse_notification
from tests.test_axis_audio import CHALLENGE, digest_ok


def notify(topic, **data):
    return {"apiVersion": "1.0", "method": "events:notify", "params": {"notification": {"topic": topic, "timestamp": 1, "message": {"data": data}}}}


class FakeIntercom:
    def __init__(self, reject_first_filter=True):
        self.configures = []
        self.reject_first_filter = reject_first_filter
        self.token_requests = 0

    async def wssession(self, request):
        if not digest_ok("GET", request.headers.get("Authorization")):
            return web.Response(status=401, headers={"WWW-Authenticate": CHALLENGE})
        self.token_requests += 1
        return web.Response(text="TOKEN123\n")

    async def stream(self, request):
        if request.query.get("wssession") != "TOKEN123" or request.query.get("sources") != "events":
            return web.Response(status=401)
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for msg in ws:
            req = json.loads(msg.data)
            self.configures.append(req["params"]["eventFilterList"])
            if self.reject_first_filter and len(self.configures) == 1:
                await ws.send_json({"apiVersion": "1.0", "method": "events:configure", "error": {"code": 1000, "message": "bad topic"}})
                continue
            await ws.send_json({"apiVersion": "1.0", "method": "events:configure", "data": {}})
            await ws.send_json(notify("tns1:Device/tnsaxis:IO/Port", port="0", state="1"))  # unrelated
            await ws.send_json(notify("tnsaxis:Call/StateChange", Reason="Initiated", CallId="9"))
            await ws.send_json(notify("tnsaxis:Call/State", CallState="Calling", CallId="9"))
            await ws.send_json(notify("tnsaxis:Call/StateChange", Reason="NoAnswer", CallId="9"))
            await ws.send_json(notify("tnsaxis:Call/State", CallState="Idle", CallId="9"))
            await asyncio.sleep(0.2)
            break
        await ws.close()
        return ws


async def serve(intercom):
    app = web.Application()
    app.router.add_get("/axis-cgi/wssession.cgi", intercom.wssession)
    app.router.add_get("/vapix/ws-data-stream", intercom.stream)
    server = TestServer(app)
    await server.start_server()
    return server


async def test_listener_authenticates_falls_back_on_rejected_filter_and_detects_noanswer():
    intercom = FakeIntercom(reject_first_filter=True)
    server = await serve(intercom)
    machine = CallStateMachine(cooldown_seconds=60)
    triggered = []
    stop = asyncio.Event()

    def handler(obj):
        ev = parse_notification(obj)
        if ev and machine.feed(ev):
            triggered.append(ev)
            stop.set()

    listener = AxisEventListener(str(server.make_url("")), "root", "s3cret", topics=("tnsaxis:Call/State", "tnsaxis:Call/StateChange"))
    try:
        await asyncio.wait_for(listener.run(handler, stop), timeout=10)
    finally:
        await server.close()
    assert intercom.token_requests >= 1
    assert intercom.configures[0] == [{"topicFilter": "tnsaxis:Call/State"}, {"topicFilter": "tnsaxis:Call/StateChange"}]
    assert intercom.configures[1] == [{"topicFilter": "tnsaxis:Call//."}]  # fallback after the rejection
    assert len(triggered) == 1 and triggered[0].call_id == "9"
    assert machine.triggers == 1
