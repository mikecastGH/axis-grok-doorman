"""The core safety property: Grok answers ONLY on NoAnswer, never while ringing or after Mike answered."""

import json

import pytest

from bridge.axis_events import CallEvent, CallState, CallStateMachine, parse_notification


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def state(s, call_id="1"):
    return CallEvent(kind="state", call_state=s, call_id=call_id)


def change(r, call_id="1"):
    return CallEvent(kind="change", reason=r, call_id=call_id)


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def machine(clock):
    return CallStateMachine(cooldown_seconds=60, clock=clock)


def run(machine, events):
    return [machine.feed(e) for e in events]


def test_ringing_never_triggers(machine):
    assert run(machine, [change("Initiated"), state("Calling")]) == [False, False]
    assert machine.state == CallState.RINGING
    assert machine.triggers == 0


def test_answered_on_iphone_never_triggers(machine):
    events = [change("Initiated"), state("Calling"), change("AcceptedByRemote"), state("Active"), change("Terminated"), state("Idle")]
    assert not any(run(machine, events))
    assert machine.triggers == 0
    assert machine.state == CallState.IDLE


def test_noanswer_after_active_is_ignored(machine):
    # Even a (bogus) NoAnswer for a call that was answered must not wake Grok.
    run(machine, [change("Initiated"), state("Calling"), state("Active")])
    assert machine.feed(change("NoAnswer")) is False
    assert machine.triggers == 0


def test_noanswer_triggers_exactly_once(machine):
    results = run(machine, [change("Initiated"), state("Calling"), change("NoAnswer"), state("Idle")])
    assert results == [False, False, True, False]
    assert machine.triggers == 1
    assert machine.state == CallState.IDLE


def test_duplicate_noanswer_is_deduped_by_cooldown(machine, clock):
    assert machine.feed(change("NoAnswer")) is True
    clock.t += 5
    assert machine.feed(change("NoAnswer")) is False
    assert machine.triggers == 1


def test_new_call_after_cooldown_triggers_again(machine, clock):
    assert machine.feed(change("NoAnswer")) is True
    clock.t += 61
    run(machine, [change("Initiated", "2"), state("Calling", "2")])
    assert machine.feed(change("NoAnswer", "2")) is True
    assert machine.triggers == 2


def test_visitor_hangup_does_not_trigger(machine):
    events = [change("Initiated"), state("Calling"), change("Terminated"), state("Idle")]
    assert not any(run(machine, events))


@pytest.mark.parametrize("reason", ["Busy", "Failed", "Denied", "Terminated"])
def test_other_endings_do_not_trigger(machine, reason):
    assert not any(run(machine, [change("Initiated"), change(reason)]))


def test_noanswer_without_prior_events_triggers(machine):
    # The bridge may start mid-ring; a lone NoAnswer is still a missed call.
    assert machine.feed(change("NoAnswer", call_id=None)) is True


def test_events_during_session_are_suppressed(machine, clock):
    assert machine.feed(change("NoAnswer")) is True
    machine.begin_session()
    # Our own audio streams make the intercom emit a fresh call; none of it may re-trigger Grok.
    assert not any(run(machine, [change("Initiated", "9"), state("Calling", "9"), change("NoAnswer", "9")]))
    machine.end_session()
    clock.t += 10  # still inside the post-session cooldown
    assert machine.feed(change("NoAnswer", "10")) is False
    clock.t += 120
    assert machine.feed(change("NoAnswer", "11")) is True


def test_answered_call_id_blocks_later_noanswer_with_same_id(machine):
    run(machine, [change("AcceptedByDevice", "7")])
    machine._answered = False  # simulate losing the flag; the id memory must still protect us
    assert machine.feed(change("NoAnswer", "7")) is False


def test_case_and_punctuation_insensitive(machine):
    assert machine.feed(CallEvent(kind="change", reason="no_answer")) is True


# ---------------------------------------------------------------- parsing

def test_parse_ws_data_stream_notification():
    msg = {
        "apiVersion": "1.0",
        "method": "events:notify",
        "params": {
            "notification": {
                "topic": "tnsaxis:Call/StateChange",
                "timestamp": 1639385866198,
                "message": {"source": {"CallId": "42"}, "key": {}, "data": {"Reason": "NoAnswer"}},
            }
        },
    }
    ev = parse_notification(msg)
    assert ev == CallEvent(kind="change", call_state=None, reason="NoAnswer", call_id="42", topic="tnsaxis:Call/StateChange")


def test_parse_state_event_from_json_string():
    msg = json.dumps({"method": "events:notify", "params": {"notification": {
        "topic": "tns1:Device/tnsaxis:Call/State", "message": {"data": {"CallState": "Calling"}}}}})
    ev = parse_notification(msg)
    assert ev.kind == "state" and ev.call_state == "Calling"


def test_parse_simple_item_lists():
    msg = {"topic": "tnsaxis:Call/StateChange", "message": {"data": {"SimpleItem": [
        {"Name": "Reason", "Value": "AcceptedByRemote"}, {"Name": "CallId", "Value": "5"}]}}}
    ev = parse_notification(msg)
    assert ev.reason == "AcceptedByRemote" and ev.call_id == "5"


def test_parse_flat_style():
    ev = parse_notification({"method": "events:notify", "topic": "tnsaxis:Call/State", "CallState": "Idle"})
    assert ev.kind == "state" and ev.call_state == "Idle"


def test_state_vs_statechange_topics_are_distinguished():
    a = parse_notification({"topic": "tnsaxis:Call/State", "data": {"CallState": "Active"}})
    b = parse_notification({"topic": "tnsaxis:Call/StateChange", "data": {"Reason": "NoAnswer"}})
    assert a.kind == "state" and b.kind == "change"


@pytest.mark.parametrize("bad", [
    "not json", "[]", {"topic": "tns1:Device/tnsaxis:IO/Port", "data": {"state": "1"}}, {"method": "events:configure", "data": {}}, None,
])
def test_unrelated_messages_are_ignored(bad):
    assert parse_notification(bad) is None


def test_vms_preview_streams_do_not_count_as_answered():
    """Real I8116-E sequence (2026-12-14): the NVR's VMS opens Incoming preview calls while the bell rings."""
    m = CallStateMachine()
    def ch(reason, cid, direction):
        return CallEvent(kind="change", reason=reason, call_id=cid, direction=direction)
    assert m.feed(CallEvent(kind="state", call_state="Calling")) is False
    assert m.feed(ch("Initiated", "Out-10", "Outgoing")) is False
    for cid in ("In-11", "In-12", "In-13", "In-14"):
        assert m.feed(ch("AcceptedByDevice", cid, "Incoming")) is False
    assert m.feed(CallEvent(kind="state", call_state="Idle")) is False
    assert m.feed(ch("NoAnswer", "Out-10", "Outgoing")) is True


def test_parse_reads_call_direction():
    msg = {"method": "events:notify", "params": {"notification": {"topic": "tnsaxis:Call/StateChange",
           "message": {"data": {"CallDirection": "Incoming", "Reason": "AcceptedByDevice", "CallId": "In-11"}}}}}
    ev = parse_notification(msg)
    assert ev.direction == "Incoming" and ev.reason == "AcceptedByDevice"


# ------------------------------------------------------------------ early pickup (PICKUP_AFTER_SECONDS)

def pickup_machine(clock, after=30.0):
    return CallStateMachine(cooldown_seconds=60, clock=clock, pickup_after_seconds=after)


def vms_ring(m, cid="Out-10"):
    assert m.feed(state("Calling", None)) is False
    assert m.feed(CallEvent(kind="change", reason="Initiated", call_id=cid, direction="Outgoing")) is False


def test_pickup_disabled_by_default_has_no_deadline(clock):
    m = CallStateMachine(clock=clock)
    vms_ring(m)
    assert m.pickup_deadline is None
    clock.t += 500
    assert m.tick() is False


def test_unanswered_ring_triggers_at_the_deadline_not_before(clock):
    m = pickup_machine(clock)
    vms_ring(m)  # State Calling then Initiated must not arm (or restart) the timer twice
    assert m.pickup_deadline == pytest.approx(1030.0)
    clock.t += 29.9
    assert m.tick() is False
    clock.t += 0.2
    assert m.tick() is True and m.triggers == 1
    assert m.tick() is False  # fires once


def test_vms_preview_streams_do_not_cancel_or_restart_the_timer(clock):
    m = pickup_machine(clock)
    vms_ring(m)
    clock.t += 5
    for cid in ("In-11", "In-12"):
        m.feed(CallEvent(kind="change", reason="AcceptedByDevice", call_id=cid, direction="Incoming"))
    assert m.pickup_deadline == pytest.approx(1030.0)
    clock.t += 26
    assert m.tick() is True


@pytest.mark.parametrize("ending", [
    [change("AcceptedByRemote", "Out-10")],
    [change("AcceptedByDevice", "Out-10")],
    [state("Active", "Out-10")],
    [change("Terminated", "Out-10")],
    [state("Idle", "Out-10")],
])
def test_answered_or_ended_calls_cancel_the_timer(clock, ending):
    m = pickup_machine(clock)
    vms_ring(m)
    clock.t += 10
    for ev in ending:
        m.feed(ev)
    assert m.pickup_deadline is None
    clock.t += 100
    assert m.tick() is False and m.triggers == 0


def test_noanswer_before_the_timer_still_triggers_and_cancels_it(clock):
    m = pickup_machine(clock, after=60)
    vms_ring(m)
    clock.t += 20
    assert m.feed(CallEvent(kind="change", reason="NoAnswer", call_id="Out-10", direction="Outgoing")) is True
    assert m.pickup_deadline is None and m.triggers == 1
    clock.t += 100
    assert m.tick() is False and m.triggers == 1


def test_late_noanswer_after_early_pickup_is_not_a_second_trigger(clock):
    m = pickup_machine(clock)
    vms_ring(m)
    clock.t += 30
    assert m.tick() is True
    m.begin_session()
    clock.t += 5
    assert m.feed(CallEvent(kind="change", reason="Initiated", call_id="In-99", direction="Incoming")) is False
    m.end_session()  # session ended well before the VMS gave up
    clock.t += 25  # still inside the cooldown ... and the id matches anyway
    assert m.feed(CallEvent(kind="change", reason="NoAnswer", call_id="Out-10", direction="Outgoing")) is False
    clock.t += 500  # even long after the cooldown, the same call id never triggers twice
    assert m.feed(CallEvent(kind="change", reason="NoAnswer", call_id="Out-10", direction="Outgoing")) is False
    assert m.triggers == 1


def test_a_new_ring_after_a_picked_up_one_arms_the_timer_again(clock):
    m = pickup_machine(clock)
    vms_ring(m)
    clock.t += 30
    assert m.tick() is True
    m.begin_session(); m.end_session()
    clock.t += 120  # past the cooldown
    m.feed(state("Idle", None))
    vms_ring(m, "Out-20")
    assert m.pickup_deadline == pytest.approx(clock.t + 30)
    clock.t += 30
    assert m.tick() is True and m.triggers == 2


def test_tick_is_ignored_during_a_session_and_during_cooldown(clock):
    m = pickup_machine(clock)
    vms_ring(m)
    clock.t += 30
    m.begin_session()
    assert m.tick() is False
    m.end_session()
    assert m.tick() is False  # deadline was cleared by begin_session


def test_a_human_answer_during_a_session_is_only_logged(clock, caplog):
    import logging
    m = pickup_machine(clock)
    vms_ring(m)
    clock.t += 30
    assert m.tick() is True
    m.begin_session()
    with caplog.at_level(logging.INFO, logger="doorman.events"):
        assert m.feed(CallEvent(kind="change", reason="AcceptedByRemote", call_id="Out-10", direction="Outgoing")) is False
    assert "answered" in caplog.text
