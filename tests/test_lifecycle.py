import ast
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from dashsmith.alerting import lifecycle as lc

NOW = datetime(2026, 1, 10, 12, 0, tzinfo=UTC)
EVERY = timedelta(hours=4)


def firing(since=NOW - timedelta(hours=5), notified=None, **kw):
    return lc.InstanceState(
        state=lc.FIRING,
        firing_since=since,
        last_notified_at=notified or since,
        last_payload=kw.pop("last_payload", {"v": 1}),
        refs=kw.pop("refs", {"slack": {"ts": "1"}}),
        **kw,
    )


def obs(fired, action=lc.DELIVER, payload=None):
    return lc.Observation(fired=fired, action=action, payload=payload or {"v": 1})


def test_normal_fired_deliver_fires():
    t = lc.plan(lc.InstanceState(), obs(True), now=NOW, remind_every=EVERY)
    assert t.notify == lc.FIRE
    s = t.new_state
    assert (s.state, s.firing_since, s.ack, s.refs) == (lc.FIRING, NOW, None, {})
    assert s.last_payload == {"v": 1}
    assert s.last_notified_at == NOW


def test_normal_fired_hold_holds():
    t = lc.plan(lc.InstanceState(), obs(True, lc.HOLD), now=NOW, remind_every=EVERY)
    assert t.notify == lc.HOLD_NOTE
    assert t.new_state.state == lc.HELD


def test_held_fired_hold_is_silent():
    held = lc.InstanceState(state=lc.HELD)
    assert lc.plan(held, obs(True, lc.HOLD), now=NOW, remind_every=EVERY) is None


def test_held_fired_deliver_fires_fresh():
    held = lc.InstanceState(state=lc.HELD, firing_since=NOW - timedelta(days=1))
    t = lc.plan(held, obs(True), now=NOW, remind_every=EVERY)
    assert t.notify == lc.FIRE
    assert t.new_state.state == lc.FIRING
    assert t.new_state.firing_since == NOW


def test_held_not_fired_goes_normal_silently():
    held = lc.InstanceState(state=lc.HELD)
    t = lc.plan(held, obs(False), now=NOW, remind_every=EVERY)
    assert t.notify is None
    assert t.new_state.state == lc.NORMAL


def test_firing_reminder_due():
    prev = firing()
    t = lc.plan(prev, obs(True), now=NOW, remind_every=EVERY)
    assert t.notify == lc.REMINDER
    assert t.new_state.last_notified_at == NOW
    assert t.new_state.firing_since == prev.firing_since
    assert t.new_state.refs == prev.refs


def test_firing_reminder_not_due():
    prev = firing(notified=NOW - timedelta(hours=1))
    assert lc.plan(prev, obs(True), now=NOW, remind_every=EVERY) is None


def test_firing_acked_holds_reminder_even_when_due():
    since = NOW - timedelta(hours=5)
    ack = lc.Ack(episode=since, at=NOW, by="a", reason="r")
    prev = firing(since=since, ack=ack)
    assert lc.plan(prev, obs(True), now=NOW, remind_every=EVERY) is None


def test_firing_never_remind():
    assert lc.plan(firing(), obs(True), now=NOW, remind_every=None) is None


def test_firing_hold_sends_no_message():
    assert lc.plan(firing(), obs(True, lc.HOLD), now=NOW, remind_every=EVERY) is None


def test_firing_silent_payload_refresh():
    t = lc.plan(firing(), obs(True, payload={"v": 2}), now=NOW, remind_every=None)
    assert t.notify is None
    assert t.new_state.last_payload == {"v": 2}
    assert t.new_state.last_notified_at == firing().last_notified_at


def test_firing_not_fired_resolves_keeping_ack_and_refs():
    since = NOW - timedelta(hours=5)
    ack = lc.Ack(episode=since, at=NOW, by="a", reason="r")
    prev = firing(since=since, ack=ack)
    t = lc.plan(prev, obs(False), now=NOW, remind_every=EVERY)
    assert t.notify == lc.RESOLVED
    assert t.new_state.state == lc.NORMAL
    assert t.new_state.ack == ack
    assert t.new_state.refs == prev.refs
    assert t.new_state.last_notified_at == NOW


def test_normal_not_fired_is_none():
    assert lc.plan(lc.InstanceState(), obs(False), now=NOW, remind_every=EVERY) is None


def test_none_prev_is_normal():
    assert lc.plan(None, obs(False), now=NOW, remind_every=EVERY) is None
    assert lc.plan(None, obs(True), now=NOW, remind_every=EVERY).notify == lc.FIRE


def test_reminder_firing_for_hours():
    prev = firing()
    t = lc.plan(prev, obs(True), now=NOW, remind_every=EVERY)
    assert t.firing_for == NOW - prev.firing_since


def test_ack_only_covers_its_episode():
    since = NOW - timedelta(hours=2)
    ack = lc.Ack(episode=since, at=NOW, by="a", reason="r")
    assert ack.covers(firing(since=since))
    assert not ack.covers(firing(since=NOW))
    assert not ack.covers(lc.InstanceState())


def test_acknowledge():
    s = lc.acknowledge(firing(), at=NOW, by="me", reason="why")
    assert s.ack == lc.Ack(episode=s.firing_since, at=NOW, by="me", reason="why")


def test_acknowledge_not_firing_raises():
    with pytest.raises(lc.NotFiring):
        lc.acknowledge(lc.InstanceState(), at=NOW, by="me", reason="x")


def test_parse_interval():
    assert lc.parse_interval("90m") == timedelta(minutes=90)
    assert lc.parse_interval("4h") == timedelta(hours=4)
    assert lc.parse_interval("1d") == timedelta(days=1)
    assert lc.parse_interval("never") is None
    with pytest.raises(ValueError):
        lc.parse_interval("x")


def test_roundtrip_to_dict():
    ack = lc.Ack(episode=NOW, at=NOW, by="a", reason="r")
    s = lc.InstanceState(
        state=lc.FIRING,
        firing_since=NOW,
        last_notified_at=NOW,
        last_payload={"a": [1]},
        refs={"slack": {"ts": "1"}},
        ack=ack,
    )
    assert lc.InstanceState.from_dict(s.to_dict()) == s
    assert lc.Ack.from_dict(ack.to_dict()) == ack
    o = lc.Observation(fired=True, action=lc.HOLD, payload={"x": 1})
    assert lc.Observation.from_dict(o.to_dict()) == o
    t = lc.Transition(new_state=s, notify=lc.REMINDER, firing_for=timedelta(hours=3))
    assert lc.Transition.from_dict(t.to_dict()) == t
    assert t.to_dict()["firing_for"] == 10800
    assert lc.InstanceState.from_dict(lc.InstanceState().to_dict()) == lc.InstanceState()


def test_deliver_collects_refs_and_failures():
    def send(name):
        if name == "boom":
            raise RuntimeError("x")
        if name == "none":
            return None
        return {"ts": "1"}

    refs, failed = lc.deliver(["boom", "none", "ok"], send)
    assert refs == {"ok": {"ts": "1"}}
    assert failed == ["boom", "none"]


def test_lifecycle_imports_stdlib_only():
    import sys

    src = Path(lc.__file__).read_text()
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0
            names = [node.module]
        else:
            continue
        for n in names:
            top = n.split(".")[0]
            assert top != "dashsmith"
            assert top == "__future__" or top in sys.stdlib_module_names


def test_resolve_keeps_last_firing_payload():
    prev = firing(last_payload={"v": 9})
    t = lc.plan(prev, obs(False, payload={"v": 0}), now=NOW, remind_every=EVERY)
    assert t.notify == lc.RESOLVED
    assert t.new_state.last_payload == {"v": 9}


def test_parse_interval_rejects_zero_and_non_ascii_digits():
    for bad in ("0m", "0h", "٣m", "-1h", "1.5h", ""):
        with pytest.raises(ValueError):
            lc.parse_interval(bad)


def test_held_payload_change_stays_silent():
    held = lc.InstanceState(state=lc.HELD, last_payload={"v": 1})
    o = obs(True, lc.HOLD, payload={"v": 2})
    assert lc.plan(held, o, now=NOW, remind_every=EVERY) is None


def test_reminder_due_exactly_at_boundary():
    prev = firing(notified=NOW - EVERY)
    assert lc.reminder_due(prev, now=NOW, remind_every=EVERY)
    assert lc.plan(prev, obs(True), now=NOW, remind_every=EVERY).notify == lc.REMINDER


def test_ack_from_older_episode_does_not_hold_reminder():
    old = lc.Ack(episode=NOW - timedelta(days=2), at=NOW, by="a", reason="r")
    prev = firing(ack=old)
    t = lc.plan(prev, obs(True), now=NOW, remind_every=EVERY)
    assert t.notify == lc.REMINDER


def test_fire_after_resolve_clears_ack():
    since = NOW - timedelta(hours=5)
    ack = lc.Ack(episode=since, at=NOW, by="a", reason="r")
    resolved = lc.plan(firing(since=since, ack=ack), obs(False), now=NOW, remind_every=EVERY).new_state
    later = NOW + timedelta(hours=1)
    t = lc.plan(resolved, obs(True), now=later, remind_every=EVERY)
    assert t.notify == lc.FIRE
    assert t.new_state.ack is None
    assert t.new_state.firing_since == later
