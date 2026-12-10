import ast
from dataclasses import replace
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


# Fire after, resolve after

CASES = [
    ("normal", None, True, lc.DELIVER),
    ("normal", None, True, lc.HOLD),
    ("normal", None, False, lc.DELIVER),
    ("held", lc.InstanceState(state=lc.HELD, last_notified_at=NOW, last_payload={"v": 1}), True, lc.HOLD),
    ("held", lc.InstanceState(state=lc.HELD, last_notified_at=NOW, last_payload={"v": 1}), True, lc.DELIVER),
    ("held", lc.InstanceState(state=lc.HELD, last_notified_at=NOW, last_payload={"v": 1}), False, lc.DELIVER),
    ("firing due", firing(notified=NOW - timedelta(hours=5)), True, lc.DELIVER),
    ("firing not due", firing(notified=NOW - timedelta(hours=1)), True, lc.DELIVER),
    ("firing hold", firing(), True, lc.HOLD),
    ("firing new payload", firing(notified=NOW - timedelta(hours=1)), True, lc.DELIVER),
    ("firing clears", firing(), False, lc.DELIVER),
]


@pytest.mark.parametrize("name,prev,fired,action", CASES, ids=[c[0] for c in CASES])
@pytest.mark.parametrize("counts", [True, False])
def test_counts_of_one_give_the_plain_table(name, prev, fired, action, counts):
    payload = {"v": 2} if name == "firing new payload" else {"v": 1}
    plain = lc.plan(prev, lc.Observation(fired, action, payload), now=NOW, remind_every=EVERY)
    with_counts = lc.plan(
        prev,
        lc.Observation(fired, action, payload, counts=counts),
        now=NOW,
        remind_every=EVERY,
        fire_after=1,
        resolve_after=1,
    )
    assert with_counts == plain


def pending(streak=1, since=NOW - timedelta(hours=24), **kw):
    return lc.InstanceState(state=lc.PENDING, streak=streak, pending_since=since, last_payload={"v": 1}, **kw)


def recovering(streak=1, **kw):
    return replace(firing(**kw), state=lc.RECOVERING, streak=streak)


def test_normal_breach_with_fire_after_goes_pending_silently():
    t = lc.plan(None, obs(True, payload={"v": 7}), now=NOW, remind_every=EVERY, fire_after=3)
    assert t.notify is None
    assert t.new_state.state == lc.PENDING
    assert t.new_state.streak == 1
    assert t.new_state.pending_since == NOW
    assert t.new_state.last_payload == {"v": 7}
    assert t.new_state.firing_since is None


def test_pending_breach_below_fire_after_counts_up():
    t = lc.plan(pending(1), obs(True, payload={"v": 8}), now=NOW, remind_every=EVERY, fire_after=3)
    assert t.notify is None
    assert t.new_state.state == lc.PENDING
    assert t.new_state.streak == 2
    assert t.new_state.pending_since == NOW - timedelta(hours=24)
    assert t.new_state.last_payload == {"v": 8}


def test_pending_breach_reaching_fire_after_fires():
    since = NOW - timedelta(hours=48)
    t = lc.plan(pending(2, since=since), obs(True, payload={"v": 9}), now=NOW, remind_every=EVERY, fire_after=3)
    assert t.notify == lc.FIRE
    assert t.new_state.state == lc.FIRING
    assert t.new_state.firing_since == NOW
    assert t.new_state.last_notified_at == NOW
    assert t.new_state.streak == 0
    assert t.new_state.pending_since is None
    assert t.new_state.last_payload == {"v": 9}
    assert t.evaluations == 3
    assert t.breaching_since == since


def test_pending_clear_goes_normal_silently():
    t = lc.plan(pending(2), obs(False), now=NOW, remind_every=EVERY, fire_after=3)
    assert t.notify is None
    assert t.new_state.state == lc.NORMAL
    assert t.new_state.streak == 0
    assert t.new_state.pending_since is None


def test_firing_clear_with_resolve_after_recovers_then_resolves():
    ack = lc.Ack(episode=NOW - timedelta(hours=5), at=NOW, by="a", reason="r")
    prev = firing(ack=ack, last_payload={"v": 3})
    t = lc.plan(prev, obs(False, payload={}), now=NOW, remind_every=EVERY, resolve_after=2)
    assert t.notify is None
    assert t.new_state.state == lc.RECOVERING
    assert t.new_state.streak == 1
    assert t.new_state.last_payload == {"v": 3}
    assert t.new_state.ack == ack
    later = NOW + timedelta(hours=1)
    t2 = lc.plan(t.new_state, obs(False, payload={}), now=later, remind_every=EVERY, resolve_after=2)
    assert t2.notify == lc.RESOLVED
    assert t2.new_state.state == lc.NORMAL
    assert t2.new_state.streak == 0
    assert t2.new_state.ack == ack
    assert t2.new_state.refs == prev.refs
    assert t2.new_state.last_payload == {"v": 3}
    assert t2.new_state.last_notified_at == later
    assert t2.firing_for == timedelta(hours=6)
    assert t2.evaluations == 2


def test_recovering_breach_returns_to_firing_in_the_same_episode():
    ack = lc.Ack(episode=NOW - timedelta(hours=5), at=NOW, by="a", reason="r")
    prev = recovering(2, ack=ack)
    t = lc.plan(prev, obs(True, payload={"v": 4}), now=NOW, remind_every=EVERY, resolve_after=3)
    assert t.notify is None
    assert t.new_state.state == lc.FIRING
    assert t.new_state.streak == 0
    assert t.new_state.firing_since == prev.firing_since
    assert t.new_state.ack == ack
    assert t.new_state.refs == prev.refs
    assert t.new_state.last_payload == {"v": 4}


def test_recovering_clear_below_resolve_after_counts_up():
    t = lc.plan(recovering(1), obs(False), now=NOW, remind_every=EVERY, resolve_after=3)
    assert t.notify is None
    assert t.new_state.state == lc.RECOVERING
    assert t.new_state.streak == 2


def test_no_reminder_while_recovering():
    prev = recovering(1, notified=NOW - timedelta(days=3))
    assert not lc.reminder_due(prev, now=NOW, remind_every=EVERY)


def test_ack_works_while_recovering_and_survives_return_to_firing():
    prev = recovering(1)
    acked = lc.acknowledge(prev, at=NOW, by="a", reason="r")
    assert acked.ack.covers(acked)
    t = lc.plan(acked, obs(True), now=NOW, remind_every=EVERY, resolve_after=2)
    assert t.new_state.state == lc.FIRING
    assert t.new_state.ack.covers(t.new_state)


def test_acknowledge_pending_raises():
    with pytest.raises(lc.NotFiring):
        lc.acknowledge(pending(1), at=NOW, by="a", reason="r")


def test_state_without_counts_loads_with_defaults():
    d = firing().to_dict()
    del d["streak"]
    del d["pending_since"]
    s = lc.InstanceState.from_dict(d)
    assert s.streak == 0
    assert s.pending_since is None
    p = pending(2)
    assert lc.InstanceState.from_dict(p.to_dict()) == p
    o = lc.Observation(fired=True, payload={"x": 1}, counts=False)
    assert lc.Observation.from_dict(o.to_dict()) == o
    assert lc.Observation.from_dict({"fired": True}).counts is True
    t = lc.Transition(new_state=p, notify=lc.FIRE, evaluations=3, breaching_since=NOW)
    assert lc.Transition.from_dict(t.to_dict()) == t


def test_lowered_fire_after_fires_on_the_next_breach():
    t = lc.plan(pending(3), obs(True), now=NOW, remind_every=EVERY, fire_after=2)
    assert t.notify == lc.FIRE


def test_lowered_resolve_after_resolves_on_the_next_clear():
    t = lc.plan(recovering(1), obs(False), now=NOW, remind_every=EVERY, resolve_after=1)
    assert t.notify == lc.RESOLVED


def test_hold_on_pending_holds_and_drops_the_streak():
    t = lc.plan(pending(2), obs(True, action=lc.HOLD), now=NOW, remind_every=EVERY, fire_after=3)
    assert t.notify == lc.HOLD_NOTE
    assert t.new_state.state == lc.HELD
    assert t.new_state.streak == 0
    assert t.new_state.pending_since is None


def test_hold_on_recovering_sends_nothing():
    t = lc.plan(recovering(1), obs(True, action=lc.HOLD), now=NOW, remind_every=EVERY, resolve_after=2)
    assert t is None or t.notify is None


# An observation that does not count


def test_uncounted_breach_does_not_start_pending():
    o = lc.Observation(fired=True, payload={"v": 1}, counts=False)
    assert lc.plan(None, o, now=NOW, remind_every=EVERY, fire_after=2) is None


def test_uncounted_breach_does_not_advance_pending_but_keeps_its_payload():
    o = lc.Observation(fired=True, payload={"v": 5}, counts=False)
    t = lc.plan(pending(1), o, now=NOW, remind_every=EVERY, fire_after=2)
    assert t.notify is None
    assert t.new_state.state == lc.PENDING
    assert t.new_state.streak == 1
    assert t.new_state.last_payload == {"v": 5}


def test_uncounted_clear_does_not_reset_pending():
    o = lc.Observation(fired=False, counts=False)
    assert lc.plan(pending(1), o, now=NOW, remind_every=EVERY, fire_after=2) is None


def test_uncounted_clear_does_not_start_recovering():
    o = lc.Observation(fired=False, counts=False)
    assert lc.plan(firing(), o, now=NOW, remind_every=EVERY, resolve_after=2) is None


def test_uncounted_clear_does_not_advance_recovering():
    o = lc.Observation(fired=False, counts=False)
    assert lc.plan(recovering(1), o, now=NOW, remind_every=EVERY, resolve_after=3) is None


def test_uncounted_breach_does_not_reset_recovering():
    o = lc.Observation(fired=True, payload={"v": 6}, counts=False)
    t = lc.plan(recovering(1), o, now=NOW, remind_every=EVERY, resolve_after=3)
    assert t.notify is None
    assert t.new_state.state == lc.RECOVERING
    assert t.new_state.streak == 1


def test_uncounted_observation_with_counts_of_one_fires_and_resolves():
    breach = lc.Observation(fired=True, payload={"v": 1}, counts=False)
    assert lc.plan(pending(1), breach, now=NOW, remind_every=EVERY, fire_after=1).notify == lc.FIRE
    clear = lc.Observation(fired=False, counts=False)
    assert lc.plan(recovering(1), clear, now=NOW, remind_every=EVERY, resolve_after=1).notify == lc.RESOLVED
