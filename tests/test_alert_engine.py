import asyncio
import json
import textwrap
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from dashsmith.alerting import lifecycle as lc
from dashsmith.alerting.engine import AlertEngine
from dashsmith.alerting.files import FileStateStore
from dashsmith.notifiers import Notifier, NotifyError
from dashsmith.refresher import Refresher
from tests.conftest import FakeSource, load_root, make_stores, write_alert, write_dashboard

NOW = datetime(2026, 12, 8, 9, 0, tzinfo=UTC)
SLUG = "cloud-costs"
URL = "https://dashboards.example.com"

OVER_BUDGET = """
    INPUTS = ["spend"]
    TITLE = "Cloud spend over budget"

    def check(spend):
        items = []
        for r in spend:
            if r["amount"] > 100:
                item = {"key": r["provider"], "summary": f"{r['provider']} at {r['amount']}"}
                if "as_of" in r:
                    item["as_of"] = r["as_of"]
                items.append(item)
        return items
"""


class Clock:
    def __init__(self):
        self.now = NOW

    def __call__(self):
        return self.now

    def advance(self, **kw):
        self.now += timedelta(**kw)


class Recorder(Notifier):
    """Records every call; the first `fail` calls raise `exc`."""

    type = "recorder"

    def __init__(self, name, fail=0, exc=NotifyError):
        super().__init__(name)
        self.calls = []
        self.fail = fail
        self.exc = exc
        self.count = 0

    @classmethod
    def from_config(cls, name, options):
        return cls(name)

    def _attempt(self):
        if self.fail:
            self.fail -= 1
            raise self.exc(f"{self.name} is down")

    def send(self, message):
        self._attempt()
        self.count += 1
        self.calls.append(("send", None, message))
        return {"id": f"{self.name}-{self.count}"}

    def reply(self, parent, message):
        self._attempt()
        self.count += 1
        self.calls.append(("reply", parent, message))
        return {"id": f"{self.name}-{self.count}"}

    def update(self, parent, message):
        self.calls.append(("update", parent, message))

    def headlines(self):
        return [(what, m.headline) for what, _, m in self.calls]


class Harness:
    def __init__(
        self,
        tmp_path,
        body=OVER_BUDGET,
        notify=("a",),
        owners=(),
        remind="24h",
        notifiers=None,
        fire_after=None,
        resolve_after=None,
    ):
        entry = {"notify": list(notify), "remind_every": remind}
        if fire_after is not None:
            entry["fire_after"] = fire_after
        if resolve_after is not None:
            entry["resolve_after"] = resolve_after
        if owners:
            entry["owners"] = list(owners)
        folder = write_dashboard(
            tmp_path / "dashboards",
            SLUG,
            queries={"spend": "SELECT 1"},
            title="Cloud costs",
            alerts={"over_budget": entry},
        )
        write_alert(folder, "over_budget", body)
        self.dashboards = load_root(tmp_path / "dashboards")
        self.dashboard = self.dashboards[SLUG]
        self.alert = self.dashboard.alerts["over_budget"]
        self.clock = Clock()
        self.store = make_stores(tmp_path)
        self.states = FileStateStore(tmp_path / "cache", clock=self.clock)
        self.notifiers = notifiers or {name: Recorder(name) for name in notify}
        self.engine = AlertEngine(self.dashboards, self.store, self.states, self.notifiers, URL, clock=self.clock)

    def spend(self, *amounts, error=None, **extra):
        rows = [{"provider": p, "amount": a, **extra} for p, a in amounts]
        self.store.write(
            SLUG,
            "spend",
            {"rows": rows, "refreshed_at": "2026-12-07T06:00:00+00:00", "attempted_at": "x", "error": error},
        )

    def evaluate(self, dashboard=None, counts=True):
        dashboard = dashboard or self.dashboard
        self.engine.evaluate(dashboard, dashboard.alerts["over_budget"], counts=counts)

    def state(self, key):
        return self.states.load((SLUG, "over_budget", key))


def test_fire_then_reminder_then_resolve_thread(tmp_path):
    h = Harness(tmp_path)
    a = h.notifiers["a"]
    h.spend(("AWS", 150))
    h.evaluate()
    assert a.headlines() == [("send", "[FIRING] Cloud spend over budget — AWS")]
    fire = a.calls[0][2]
    assert fire.kind == "fire"
    assert fire.lines[0] == "AWS at 150"
    assert ("See the dashboard", f"{URL}/d/{SLUG}/") in fire.links
    assert ("Acknowledge", f"{URL}/d/{SLUG}/alerts/#over_budget/AWS") in fire.links
    assert h.state("AWS").state == lc.FIRING
    assert h.state("AWS").refs == {"a": {"id": "a-1"}}

    h.clock.advance(hours=23)
    h.engine.tick()
    assert len(a.calls) == 1

    h.clock.advance(hours=1)
    h.engine.tick()
    assert a.calls[1][:2] == ("reply", {"id": "a-1"})
    assert a.calls[2][:2] == ("update", {"id": "a-1"})
    assert a.calls[1][2] is a.calls[2][2]
    assert a.calls[1][2].headline == "[STILL FIRING 24h] Cloud spend over budget — AWS"
    h.engine.tick()
    assert len(a.calls) == 3

    h.clock.advance(hours=2)
    h.spend(("AWS", 50))
    h.evaluate()
    assert [c[:2] for c in a.calls[3:]] == [("reply", {"id": "a-1"}), ("update", {"id": "a-1"})]
    resolved = a.calls[3][2]
    assert resolved.headline == "[RESOLVED] Cloud spend over budget — AWS is back"
    assert "Fired for 26h; last: AWS at 150" in resolved.lines
    assert not any(label == "Acknowledge" for label, _ in resolved.links)
    assert h.state("AWS").state == lc.NORMAL


def test_two_keys_have_separate_episodes(tmp_path):
    h = Harness(tmp_path)
    a = h.notifiers["a"]
    h.spend(("AWS", 150), ("GCP", 200))
    h.evaluate()
    assert sorted(a.headlines()) == [
        ("send", "[FIRING] Cloud spend over budget — AWS"),
        ("send", "[FIRING] Cloud spend over budget — GCP"),
    ]
    gcp_ref = h.state("GCP").refs["a"]
    assert gcp_ref != h.state("AWS").refs["a"]

    h.spend(("AWS", 150))
    h.evaluate()
    assert [c[:2] for c in a.calls[2:]] == [("reply", gcp_ref), ("update", gcp_ref)]
    assert a.calls[2][2].headline == "[RESOLVED] Cloud spend over budget — GCP is back"
    assert h.state("AWS").state == lc.FIRING
    assert h.state("GCP").state == lc.NORMAL


def test_failed_send_retries_on_tick_without_duplicate(tmp_path):
    notifiers = {"a": Recorder("a"), "b": Recorder("b", fail=2)}
    h = Harness(tmp_path, notify=("a", "b"), notifiers=notifiers)
    h.spend(("AWS", 150))
    h.evaluate()
    assert len(notifiers["a"].calls) == 1 and notifiers["b"].calls == []
    assert h.state("AWS") is None

    h.engine.tick()
    assert h.state("AWS") is None
    h.clock.advance(minutes=1)
    h.engine.tick()
    assert len(notifiers["a"].calls) == 1
    assert notifiers["b"].headlines() == [("send", "[FIRING] Cloud spend over budget — AWS")]
    state = h.state("AWS")
    assert state.state == lc.FIRING
    assert state.firing_since == NOW
    assert state.refs == {"a": {"id": "a-1"}, "b": {"id": "b-1"}}
    assert h.states.load_pending((SLUG, "over_budget", "AWS")) is None

    h.engine.tick()
    h.evaluate()
    assert len(notifiers["a"].calls) == 1 and len(notifiers["b"].calls) == 1


def test_pending_delivery_is_retried_before_a_new_evaluation(tmp_path):
    notifiers = {"a": Recorder("a"), "b": Recorder("b", fail=1)}
    h = Harness(tmp_path, notify=("a", "b"), notifiers=notifiers)
    h.spend(("AWS", 150))
    h.evaluate()
    h.clock.advance(minutes=5)
    h.evaluate()
    assert len(notifiers["a"].calls) == 1 and len(notifiers["b"].calls) == 1
    assert h.state("AWS").firing_since == NOW


def test_input_error_freezes_state_and_notifies_once(tmp_path):
    h = Harness(tmp_path)
    a = h.notifiers["a"]
    h.spend(("AWS", 150))
    h.evaluate()
    for _ in range(3):
        h.clock.advance(minutes=10)
        h.spend(("AWS", 50), error="Code: 241. MEMORY_LIMIT_EXCEEDED")
        h.evaluate()
        h.engine.tick()
    assert [what for what, _ in a.headlines()] == ["send", "send"]
    error = a.calls[1][2]
    assert error.kind == "error"
    assert error.headline.startswith("[ERROR] Cloud spend over budget on Cloud costs: ")
    assert "MEMORY_LIMIT_EXCEEDED" in error.headline
    assert h.state("AWS").state == lc.FIRING
    assert h.states.read_meta(SLUG, "over_budget")["error"]

    h.spend(("AWS", 50))
    h.evaluate()
    assert a.headlines()[2:] == [
        ("send", "[ERROR CLEARED] Cloud spend over budget on Cloud costs evaluates again"),
        ("reply", "[RESOLVED] Cloud spend over budget — AWS is back"),
        ("update", "[RESOLVED] Cloud spend over budget — AWS is back"),
    ]
    assert h.states.read_meta(SLUG, "over_budget")["error"] is None


def test_error_notice_is_retried_on_tick(tmp_path):
    notifiers = {"a": Recorder("a", fail=1)}
    h = Harness(tmp_path, notifiers=notifiers)
    h.spend(("AWS", 50), error="boom")
    h.evaluate()
    assert notifiers["a"].calls == []
    assert h.states.read_meta(SLUG, "over_budget")["pending_error_kind"] == "error"
    h.engine.tick()
    assert notifiers["a"].headlines() == [
        ("send", "[ERROR] Cloud spend over budget on Cloud costs: input spend failed: boom")
    ]
    h.engine.tick()
    assert len(notifiers["a"].calls) == 1


@pytest.mark.parametrize(
    "result",
    [
        "None",
        "[1]",
        '[{"key": "AWS"}]',
        '[{"key": 1, "summary": "x"}]',
        '[{"key": "", "summary": "x"}]',
        '[{"key": "AWS", "summary": "x"}, {"key": "AWS", "summary": "y"}]',
        '[{"key": "k" * 201, "summary": "x"}]',
        "1 / 0",
    ],
)
def test_malformed_check_result_is_an_error(tmp_path, result):
    h = Harness(tmp_path, body=f'INPUTS = ["spend"]\n\ndef check(spend):\n    return {result}\n')
    a = h.notifiers["a"]
    h.spend(("AWS", 150))
    h.evaluate()
    assert len(a.calls) == 1
    assert a.calls[0][2].headline.startswith("[ERROR] Over budget on Cloud costs: ")
    assert h.states.read_meta(SLUG, "over_budget")["error"]
    assert h.states.load_all(SLUG, "over_budget") == {}


def test_key_of_200_characters_is_fine(tmp_path):
    key = "k" * 200
    h = Harness(
        tmp_path, body=f'INPUTS = ["spend"]\n\ndef check(spend):\n    return [{{"key": "{key}", "summary": "x"}}]\n'
    )
    h.spend(("AWS", 150))
    h.evaluate()
    assert h.state(key).state == lc.FIRING


def test_check_receives_now(tmp_path):
    body = 'INPUTS = ["spend"]\n\ndef check(spend, *, now):\n    return [{"key": now.isoformat(), "summary": "x"}]\n'
    h = Harness(tmp_path, body=body)
    h.spend(("AWS", 150))
    h.evaluate()
    assert h.state(NOW.isoformat()).state == lc.FIRING


def test_as_of_in_message(tmp_path):
    h = Harness(tmp_path)
    a = h.notifiers["a"]
    h.spend(("AWS", 150))
    h.evaluate()
    assert "Cloud costs · data through 2026-12-07" in a.calls[0][2].lines

    h.spend(("GCP", 150), as_of="2026-11-30")
    h.evaluate()
    fire = next(m for what, _, m in a.calls if m.headline.endswith("GCP"))
    assert "Cloud costs · data through 2026-11-30" in fire.lines


def test_owner_mentions_passed(tmp_path):
    h = Harness(tmp_path, owners=("someone@example.com", "other@example.com"))
    a = h.notifiers["a"]
    h.spend(("AWS", 150))
    h.evaluate()
    fire = a.calls[0][2]
    assert fire.mentions == ("someone@example.com", "other@example.com")
    assert not any(line.startswith("Owners:") for line in fire.lines)
    assert fire.text().endswith("\nOwners: someone@example.com, other@example.com")

    h.spend(("AWS", 50))
    h.evaluate()
    resolved = a.calls[-1][2]
    assert resolved.mentions == ()
    assert not any(line.startswith("Owners:") for line in resolved.lines)


def test_notifier_added_mid_episode_gets_send(tmp_path):
    notifiers = {"a": Recorder("a"), "b": Recorder("b"), "c": Recorder("c")}
    h = Harness(tmp_path, notify=("a", "c"), notifiers=notifiers)
    h.spend(("AWS", 150))
    h.evaluate()
    rerouted = replace(h.dashboard, alerts={"over_budget": replace(h.alert, notify=("a", "b"))})
    h.clock.advance(hours=25)
    h.evaluate(rerouted)
    assert [what for what, _ in notifiers["a"].headlines()] == ["send", "reply", "update"]
    assert notifiers["b"].headlines() == [("send", "[STILL FIRING 25h] Cloud spend over budget — AWS")]
    assert len(notifiers["c"].calls) == 1
    assert h.state("AWS").refs == {"a": {"id": "a-1"}, "b": {"id": "b-1"}}


def test_notifier_that_was_not_built_is_skipped(tmp_path, caplog):
    notifiers = {"a": Recorder("a")}
    h = Harness(tmp_path, notify=("a", "gone"), notifiers=notifiers)
    h.spend(("AWS", 150))
    with caplog.at_level("ERROR", logger="dashsmith.alerts"):
        h.evaluate()
    assert sum("gone" in m for m in caplog.messages) == 1
    assert len(notifiers["a"].calls) == 1
    assert h.state("AWS").state == lc.FIRING
    assert h.state("AWS").refs == {"a": {"id": "a-1"}}
    assert h.states.load_pending((SLUG, "over_budget", "AWS")) is None

    h.spend(("AWS", 50))
    h.evaluate()
    assert h.state("AWS").state == lc.NORMAL
    assert notifiers["a"].calls[-2][2].headline == "[RESOLVED] Cloud spend over budget — AWS is back"

    h.spend(("AWS", 50), error="boom")
    h.evaluate()
    assert h.states.read_meta(SLUG, "over_budget")["pending_error_kind"] is None


def test_ack_holds_reminder_and_resolved_carries_ack_line(tmp_path):
    h = Harness(tmp_path)
    a = h.notifiers["a"]
    h.spend(("GCP", 150))
    h.evaluate()
    with pytest.raises(lc.NotFiring):
        h.engine.acknowledge(h.dashboard, "over_budget", "AWS", "someone@example.com", "x")

    h.clock.advance(hours=1)
    acked = h.engine.acknowledge(h.dashboard, "over_budget", "GCP", "someone@example.com", "known, fixing")
    assert acked.ack.by == "someone@example.com"
    assert h.state("GCP").ack == acked.ack
    assert [c[:2] for c in a.calls[1:]] == [("reply", {"id": "a-1"}), ("update", {"id": "a-1"})]
    ack_line = "Acknowledged 2026-12-08 10:00 UTC by someone@example.com: known, fixing"
    assert a.calls[1][2].headline == "[ACKED] Cloud spend over budget — GCP"
    assert ack_line in a.calls[1][2].lines

    h.clock.advance(hours=48)
    h.engine.tick()
    h.evaluate()
    assert len(a.calls) == 3

    h.spend(("GCP", 50))
    h.evaluate()
    resolved = a.calls[3][2]
    assert resolved.headline == "[RESOLVED] Cloud spend over budget — GCP is back"
    assert ack_line in resolved.lines

    h.spend(("GCP", 150))
    h.evaluate()
    assert h.state("GCP").ack is None
    h.clock.advance(hours=24)
    h.engine.tick()
    assert a.calls[-1][2].headline == "[STILL FIRING 24h] Cloud spend over budget — GCP"


def test_ack_is_saved_when_sending_fails(tmp_path):
    notifiers = {"a": Recorder("a")}
    h = Harness(tmp_path, notifiers=notifiers)
    h.spend(("AWS", 150))
    h.evaluate()
    notifiers["a"].fail = 5
    acked = h.engine.acknowledge(h.dashboard, "over_budget", "AWS", "someone@example.com", "on it")
    assert h.state("AWS").ack == acked.ack


def test_events_log_newest_first(tmp_path):
    h = Harness(tmp_path)
    h.spend(("AWS", 150))
    h.evaluate()
    h.engine.acknowledge(h.dashboard, "over_budget", "AWS", "someone@example.com", "on it")
    h.spend(("AWS", 50))
    h.evaluate()
    events = h.states.events(SLUG)
    assert [e["kind"] for e in events] == ["resolved", "acked", "fire"]
    assert events[1]["by"] == "someone@example.com"
    assert "by" not in events[0]
    assert events[2]["alert"] == "over_budget" and events[2]["key"] == "AWS"
    assert events[2]["text"].startswith("[FIRING] Cloud spend over budget — AWS\n")
    assert h.states.events(SLUG, limit=1) == events[:1]


def test_events_log_keeps_the_last_thousand(tmp_path):
    states = FileStateStore(tmp_path)
    for i in range(1201):
        states.append_event(SLUG, {"n": i})
    lines = (tmp_path / "_alerts" / SLUG / "events.jsonl").read_text().splitlines()
    assert len(lines) == 1000
    assert json.loads(lines[-1]) == {"n": 1200}
    assert states.events(SLUG, limit=2) == [{"n": 1200}, {"n": 1199}]


def test_state_file_round_trip(tmp_path):
    states = FileStateStore(tmp_path)
    key = (SLUG, "over_budget", "a/b ü")
    state = lc.InstanceState(state=lc.FIRING, firing_since=NOW, last_notified_at=NOW, last_payload={"summary": "x"})
    states.save(key, state)
    states.save_pending(key, {"kind": "reminder"})
    states.write_meta(SLUG, "over_budget", {**states.read_meta(SLUG, "over_budget"), "error": "e"})
    again = FileStateStore(tmp_path)
    assert again.load(key) == state
    assert again.load_pending(key) == {"kind": "reminder"}
    assert again.load_all() == {key: state}
    assert again.load_all(SLUG, "other") == {}
    assert again.read_meta(SLUG, "over_budget")["error"] == "e"
    again.clear_pending(key)
    assert again.load_pending(key) is None
    assert again.load(key) == state
    assert list((tmp_path / "_alerts" / SLUG).iterdir()) == [tmp_path / "_alerts" / SLUG / "over_budget.json"]


def test_engine_never_raises_from_tick(tmp_path, monkeypatch):
    notifiers = {"a": Recorder("a", fail=10, exc=RuntimeError)}
    h = Harness(tmp_path, notifiers=notifiers)
    h.spend(("AWS", 150))
    h.engine.evaluate_affected(h.dashboard, {"spend"})
    h.engine.tick()
    assert h.state("AWS") is None

    def broken(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(h.states, "load_all", broken)
    monkeypatch.setattr(h.states, "read_meta", broken)
    h.engine.tick()
    h.engine.evaluate_affected(h.dashboard, {"spend"})


def test_evaluate_affected_only_runs_alerts_reading_a_refreshed_input(tmp_path):
    h = Harness(tmp_path)
    h.spend(("AWS", 150))
    h.engine.evaluate_affected(h.dashboard, {"other"})
    assert h.notifiers["a"].calls == []
    h.engine.evaluate_affected(h.dashboard, {"spend", "other"})
    assert len(h.notifiers["a"].calls) == 1


def test_orphaned_state_is_reported(tmp_path):
    h = Harness(tmp_path)
    h.spend(("AWS", 150))
    h.evaluate()
    h.states.save(("gone", "old_alert", "x"), lc.InstanceState(state=lc.FIRING, firing_since=NOW))
    h.states.save(("gone", "quiet", "x"), lc.InstanceState())
    assert h.engine.orphaned() == {("gone", "old_alert"): ["x"]}


TOTALS = """
    INPUTS = ["rows"]

    def build(rows):
        return [{"total": sum(r["x"] for r in rows)}]
"""

WATCH_TOTAL = """
    INPUTS = ["totals"]
    CALLS = []

    def check(totals):
        CALLS.append(totals)
        return [{"key": "total", "summary": f"total {totals[0]['total']}"}] if totals[0]["total"] > 5 else []
"""


def test_refresh_triggers_alert_evaluation(tmp_path):
    folder = write_dashboard(
        tmp_path / "dashboards", "alert-refresh", queries={"rows": "SELECT 1 AS x"}, alerts={"big": {"notify": ["a"]}}
    )
    (folder / "transforms").mkdir()
    (folder / "transforms" / "totals.py").write_text(textwrap.dedent(TOTALS))
    write_alert(folder, "big", WATCH_TOTAL)
    dashboards = load_root(tmp_path / "dashboards")
    store = make_stores(tmp_path)
    a = Recorder("a")
    engine = AlertEngine(dashboards, store, FileStateStore(tmp_path / "cache"), {"a": a}, URL)
    r = Refresher(dashboards, store, {"warehouse": FakeSource({"SELECT 1 AS x": [{"x": 2}, {"x": 5}]})}, engine=engine)

    async def go():
        worker = asyncio.create_task(r.worker())
        r.enqueue("alert-refresh", ["rows"])
        await r._queue.join()
        worker.cancel()

    asyncio.run(go())
    assert dashboards["alert-refresh"].alerts["big"].check.__globals__["CALLS"] == [[{"total": 7}]]
    assert a.headlines() == [("send", "[FIRING] Big — total")]


BUDGET = """
    INPUTS = ["spend"]

    def build(spend):
        return [{"provider": r["provider"], "amount": r["amount"]} for r in spend]
"""

OVER_BUDGET_TRANSFORM = """
    INPUTS = ["budget"]

    def check(budget):
        return [{"key": r["provider"], "summary": "over"} for r in budget if r["amount"] > 100]
"""


def test_upstream_failure_is_an_error(tmp_path):
    folder = write_dashboard(
        tmp_path / "dashboards", "alert-upstream", queries={"spend": "SELECT 1"}, alerts={"over": {"notify": ["a"]}}
    )
    (folder / "transforms").mkdir()
    (folder / "transforms" / "budget.py").write_text(textwrap.dedent(BUDGET))
    write_alert(folder, "over", OVER_BUDGET_TRANSFORM)
    d = load_root(tmp_path / "dashboards")["alert-upstream"]
    store = make_stores(tmp_path)
    states = FileStateStore(tmp_path / "cache")
    a = Recorder("a")
    engine = AlertEngine({d.slug: d}, store, states, {"a": a}, URL)
    ok = {"refreshed_at": "2026-12-07T06:00:00+00:00", "error": None}
    store.write(d.slug, "spend", {**ok, "rows": [{"provider": "AWS", "amount": 150}]})
    store.write(d.slug, "budget", {**ok, "rows": [{"provider": "AWS", "amount": 150}]})
    engine.evaluate(d, d.alerts["over"])
    assert a.headlines() == [("send", "[FIRING] Over — AWS")]

    # The query fails; the transform recomputed on its last good rows and has no error of its own.
    store.write(d.slug, "spend", {**ok, "rows": [], "error": "Code: 241. MEMORY_LIMIT_EXCEEDED"})
    store.write(d.slug, "budget", {**ok, "rows": []})
    engine.evaluate(d, d.alerts["over"])
    assert a.headlines()[1:] == [
        ("send", "[ERROR] Over on Demo: upstream spend of budget failed: Code: 241. MEMORY_LIMIT_EXCEEDED")
    ]
    assert states.load((d.slug, "over", "AWS")).state == lc.FIRING


def test_store_read_failure_is_an_error(tmp_path, monkeypatch):
    h = Harness(tmp_path)

    def broken(slug, name):
        raise OSError("disk gone")

    monkeypatch.setattr(h.store, "read", broken)
    h.evaluate()
    headline = h.notifiers["a"].calls[0][2].headline
    assert (
        headline == "[ERROR] Cloud spend over budget on Cloud costs: reading dataset spend failed: OSError: disk gone"
    )


def test_completed_delivery_saves_and_clears_pending_in_one_write(tmp_path, monkeypatch):
    notifiers = {"a": Recorder("a"), "b": Recorder("b", fail=1)}
    h = Harness(tmp_path, notify=("a", "b"), notifiers=notifiers)
    h.spend(("AWS", 150))
    h.evaluate()
    writes = []
    write_text = h.states._write_text
    monkeypatch.setattr(h.states, "_write_text", lambda path, text: (writes.append(path), write_text(path, text)))
    h.engine.tick()
    assert len([w for w in writes if w.suffix == ".json"]) == 1
    assert h.state("AWS").state == lc.FIRING
    assert h.states.load_pending((SLUG, "over_budget", "AWS")) is None


def test_refs_of_a_notifier_that_was_not_built_are_kept(tmp_path):
    notifiers = {"a": Recorder("a"), "b": Recorder("b")}
    h = Harness(tmp_path, notify=("a", "b"), notifiers=notifiers)
    h.spend(("AWS", 150))
    h.evaluate()
    del h.engine.notifiers["b"]
    h.spend(("AWS", 50))
    h.evaluate()
    assert h.state("AWS").state == lc.NORMAL
    assert h.state("AWS").refs == {"a": {"id": "a-1"}, "b": {"id": "b-1"}}


def test_error_cleared_goes_only_to_notifiers_that_got_the_error(tmp_path):
    notifiers = {"a": Recorder("a"), "b": Recorder("b", fail=1)}
    h = Harness(tmp_path, notify=("a", "b"), notifiers=notifiers)
    h.spend(("AWS", 50), error="boom")
    h.evaluate()
    h.spend(("AWS", 50))
    h.evaluate()
    assert [m for _, m in notifiers["a"].headlines()] == [
        "[ERROR] Cloud spend over budget on Cloud costs: input spend failed: boom",
        "[ERROR CLEARED] Cloud spend over budget on Cloud costs evaluates again",
    ]
    assert notifiers["b"].calls == []
    h.engine.tick()
    assert notifiers["b"].calls == []
    assert h.states.read_meta(SLUG, "over_budget")["pending_error_kind"] is None


def test_no_error_cleared_when_no_notifier_got_the_error(tmp_path):
    notifiers = {"a": Recorder("a", fail=1)}
    h = Harness(tmp_path, notifiers=notifiers)
    h.spend(("AWS", 50), error="boom")
    h.evaluate()
    h.spend(("AWS", 50))
    h.evaluate()
    h.engine.tick()
    assert notifiers["a"].calls == []
    assert h.states.read_meta(SLUG, "over_budget")["pending_error_kind"] is None


def test_old_quiet_instances_are_pruned_on_save(tmp_path):
    clock = Clock()
    states = FileStateStore(tmp_path, clock=clock)
    old = NOW - timedelta(days=31)
    since = NOW - timedelta(days=40)
    ack = lc.Ack(episode=since, at=since, by="someone@example.com", reason="r")
    states.save((SLUG, "over_budget", "old"), lc.InstanceState(last_notified_at=old, firing_since=since))
    states.save((SLUG, "over_budget", "acked"), lc.InstanceState(last_notified_at=old, firing_since=since, ack=ack))
    states.save(
        (SLUG, "over_budget", "firing"), lc.InstanceState(state=lc.FIRING, firing_since=since, last_notified_at=old)
    )
    states.save((SLUG, "over_budget", "recent"), lc.InstanceState(last_notified_at=NOW - timedelta(days=29)))
    states.save_pending((SLUG, "over_budget", "pending"), {"kind": "fire"})
    states.save((SLUG, "over_budget", "pending"), lc.InstanceState(last_notified_at=old))
    assert set(k for _, _, k in states.load_all()) == {"acked", "firing", "recent", "pending"}


def test_reminders_continue_on_the_tick_while_in_error(tmp_path):
    h = Harness(tmp_path)
    a = h.notifiers["a"]
    h.spend(("AWS", 150))
    h.evaluate()
    h.spend(("AWS", 150), error="boom")
    h.evaluate()
    h.clock.advance(hours=24)
    h.engine.tick()
    assert [m for _, m in a.headlines()] == [
        "[FIRING] Cloud spend over budget — AWS",
        "[ERROR] Cloud spend over budget on Cloud costs: input spend failed: boom",
        "[STILL FIRING 24h] Cloud spend over budget — AWS",
        "[STILL FIRING 24h] Cloud spend over budget — AWS",
    ]
    assert h.states.read_meta(SLUG, "over_budget")["error"]


def test_ack_while_resolved_is_pending_is_kept(tmp_path):
    notifiers = {"a": Recorder("a"), "b": Recorder("b")}
    h = Harness(tmp_path, notify=("a", "b"), notifiers=notifiers)
    h.spend(("AWS", 150))
    h.evaluate()
    notifiers["b"].fail = 1
    h.clock.advance(hours=1)
    h.spend(("AWS", 50))
    h.evaluate()
    assert h.states.load_pending((SLUG, "over_budget", "AWS"))["kind"] == "resolved"
    assert h.state("AWS").state == lc.FIRING

    acked = h.engine.acknowledge(h.dashboard, "over_budget", "AWS", "someone@example.com", "on it")
    h.engine.tick()
    state = h.state("AWS")
    assert state.state == lc.NORMAL
    assert state.ack == acked.ack
    assert h.states.load_pending((SLUG, "over_budget", "AWS")) is None
    assert [m for _, m in notifiers["b"].headlines()] == [
        "[FIRING] Cloud spend over budget — AWS",
        "[ACKED] Cloud spend over budget — AWS",
        "[ACKED] Cloud spend over budget — AWS",
        "[RESOLVED] Cloud spend over budget — AWS is back",
        "[RESOLVED] Cloud spend over budget — AWS is back",
    ]


class Counting(Recorder):
    """A Recorder that also counts every call, failed or not."""

    def __init__(self, name, **kw):
        super().__init__(name, **kw)
        self.attempts = 0

    def _attempt(self):
        self.attempts += 1
        super()._attempt()


def test_failing_notifier_is_called_once_per_pass(tmp_path):
    from dashsmith.notifiers import TransientError

    notifiers = {"a": Recorder("a"), "b": Counting("b", fail=1000, exc=TransientError)}
    h = Harness(tmp_path, notify=("a", "b"), notifiers=notifiers)
    h.spend(*[(f"k{i:02}", 150) for i in range(30)])
    h.evaluate()
    assert notifiers["b"].attempts == 1
    assert len(notifiers["a"].calls) == 30
    h.engine.tick()
    assert notifiers["b"].attempts == 2
    h.evaluate()
    assert notifiers["b"].attempts == 3
    pending = h.states.load_pending((SLUG, "over_budget", "k29"))
    assert pending["errors"] == {"b": "TransientError: b is down"}
    assert set(pending["delivered"]) == {"a"}
    notifiers["b"].fail = 0
    h.engine.tick()
    assert all(h.state(f"k{i:02}").state == lc.FIRING for i in range(30))
    assert len(notifiers["a"].calls) == 30


def test_pending_reminder_is_dropped_once_acked(tmp_path):
    notifiers = {"a": Recorder("a")}
    h = Harness(tmp_path, notifiers=notifiers)
    h.spend(("AWS", 150))
    h.evaluate()
    notifiers["a"].fail = 1
    h.clock.advance(hours=24)
    h.engine.tick()
    assert h.states.load_pending((SLUG, "over_budget", "AWS"))["kind"] == "reminder"
    h.engine.acknowledge(h.dashboard, "over_budget", "AWS", "someone@example.com", "on it")
    h.engine.tick()
    assert h.states.load_pending((SLUG, "over_budget", "AWS")) is None
    assert [m for _, m in notifiers["a"].headlines()] == [
        "[FIRING] Cloud spend over budget — AWS",
        "[ACKED] Cloud spend over budget — AWS",
        "[ACKED] Cloud spend over budget — AWS",
    ]
    assert h.state("AWS").ack is not None


class FailsFor(Recorder):
    """Raises `exc` for messages whose headline contains `marker`, every time."""

    def __init__(self, name, marker, exc):
        super().__init__(name)
        self.marker = marker
        self.exc_type = exc
        self.attempts = []

    def send(self, message):
        self.attempts.append(message.headline)
        if self.marker in message.headline:
            raise self.exc_type("x" * 500)
        return super().send(message)


def test_permanent_failure_fails_only_that_message(tmp_path):
    notifiers = {"a": FailsFor("a", "— A", NotifyError)}
    h = Harness(tmp_path, notifiers=notifiers)
    h.spend(("A", 150), ("B", 150), ("C", 150))
    h.evaluate()
    assert h.state("A") is None
    assert h.state("B").state == lc.FIRING and h.state("C").state == lc.FIRING
    error = h.states.load_pending((SLUG, "over_budget", "A"))["errors"]["a"]
    assert error.startswith("NotifyError: xxx") and len(error) == 300


def test_transient_failure_skips_later_keys_in_the_pass(tmp_path):
    from dashsmith.notifiers import TransientError

    notifiers = {"a": FailsFor("a", "— A", TransientError)}
    h = Harness(tmp_path, notifiers=notifiers)
    h.spend(("A", 150), ("B", 150), ("C", 150))
    h.evaluate()
    assert notifiers["a"].attempts == ["[FIRING] Cloud spend over budget — A"]
    assert h.state("B") is None and h.state("C") is None
    assert h.states.load_pending((SLUG, "over_budget", "C"))["errors"]["a"].startswith("TransientError: ")


# Fire after, resolve after


def page(h):
    return {k: s for (_, _, k), s in h.states.load_all(SLUG, "over_budget").items()}


def test_fire_after_waits_for_consecutive_breaches(tmp_path):
    h = Harness(tmp_path, fire_after=2)
    a = h.notifiers["a"]
    h.spend(("AWS", 150))
    h.evaluate()
    assert a.calls == []
    assert h.state("AWS").state == lc.PENDING
    assert h.state("AWS").streak == 1
    assert h.state("AWS").last_payload["summary"] == "AWS at 150"
    assert h.states.events(SLUG) == []
    h.clock.advance(hours=24)
    h.evaluate()
    assert a.headlines() == [("send", "[FIRING] Cloud spend over budget — AWS")]
    assert a.calls[0][2].lines[0] == "AWS at 150"
    assert "Breaching for 2 evaluations since 2026-12-08 09:00 UTC" in a.calls[0][2].lines
    assert h.state("AWS").state == lc.FIRING
    assert h.state("AWS").firing_since == NOW + timedelta(hours=24)


def test_fire_after_of_one_adds_no_breaching_line(tmp_path):
    h = Harness(tmp_path)
    h.spend(("AWS", 150))
    h.evaluate()
    assert not any(line.startswith("Breaching for") for line in h.notifiers["a"].calls[0][2].lines)


def test_keys_keep_separate_streaks(tmp_path):
    h = Harness(tmp_path, fire_after=2)
    a = h.notifiers["a"]
    h.spend(("AWS", 150), ("GCP", 150))
    h.evaluate()
    h.spend(("AWS", 150), ("GCP", 50))
    h.evaluate()
    assert a.headlines() == [("send", "[FIRING] Cloud spend over budget — AWS")]
    assert h.state("AWS").state == lc.FIRING
    assert h.state("GCP") is None or h.state("GCP").state == lc.NORMAL


def test_error_neither_resets_nor_advances_the_streak(tmp_path):
    h = Harness(tmp_path, fire_after=3)
    a = h.notifiers["a"]
    h.spend(("AWS", 150))
    h.evaluate()
    h.spend(("AWS", 150), error="boom")
    h.evaluate()
    assert h.state("AWS").state == lc.PENDING
    assert h.state("AWS").streak == 1
    h.spend(("AWS", 150))
    h.evaluate()
    assert h.state("AWS").streak == 2
    assert [m for _, m in a.headlines()] == [
        "[ERROR] Cloud spend over budget on Cloud costs: input spend failed: boom",
        "[ERROR CLEARED] Cloud spend over budget on Cloud costs evaluates again",
    ]
    h.evaluate()
    assert a.headlines()[-1] == ("send", "[FIRING] Cloud spend over budget — AWS")


def test_resolve_after_keeps_the_episode_through_one_clear_evaluation(tmp_path):
    h = Harness(tmp_path, resolve_after=2)
    a = h.notifiers["a"]
    h.spend(("AWS", 150))
    h.evaluate()
    h.engine.acknowledge(h.dashboard, "over_budget", "AWS", "someone@example.com", "looking")
    episode = h.state("AWS").firing_since
    h.spend()
    h.evaluate()
    assert h.state("AWS").state == lc.RECOVERING
    assert h.state("AWS").last_payload["summary"] == "AWS at 150"
    h.spend(("AWS", 160))
    h.evaluate()
    state = h.state("AWS")
    assert state.state == lc.FIRING
    assert state.firing_since == episode
    assert state.ack is not None and state.ack.covers(state)
    assert state.refs == {"a": {"id": "a-1"}}
    assert not any("RESOLVED" in m for _, m in a.headlines())


def test_resolve_after_resolves_on_the_last_clear_evaluation(tmp_path):
    h = Harness(tmp_path, resolve_after=2)
    a = h.notifiers["a"]
    h.spend(("AWS", 150))
    h.evaluate()
    h.clock.advance(hours=3)
    h.spend()
    h.evaluate()
    h.clock.advance(hours=3)
    h.evaluate()
    reply = [c for c in a.calls if c[0] == "reply"][-1]
    assert reply[2].headline == "[RESOLVED] Cloud spend over budget — AWS is back"
    assert reply[2].lines[0] == "Clear for 2 evaluations; fired for 6h; last: AWS at 150"
    assert h.state("AWS").state == lc.NORMAL


def test_tick_sends_no_reminder_while_recovering(tmp_path):
    h = Harness(tmp_path, resolve_after=2, remind="1h")
    a = h.notifiers["a"]
    h.spend(("AWS", 150))
    h.evaluate()
    h.spend()
    h.evaluate()
    h.clock.advance(hours=5)
    h.engine.tick()
    assert len(a.calls) == 1


FIRING_AWARE = """
    INPUTS = ["spend"]
    SEEN = []

    def check(spend, *, firing):
        SEEN.append(firing)
        return [
            {"key": r["provider"], "summary": "over"}
            for r in spend
            if r["amount"] > (90 if r["provider"] in firing else 100)
        ]
"""


def test_check_declaring_firing_gets_the_keys_in_an_episode(tmp_path):
    h = Harness(tmp_path, body=FIRING_AWARE, fire_after=2, resolve_after=2)
    seen = h.alert.check.__globals__["SEEN"]
    h.spend(("AWS", 150), ("GCP", 150))
    h.evaluate()
    h.spend(("AWS", 150), ("GCP", 50), ("AZ", 150))
    h.evaluate()
    h.spend(("AWS", 50), ("AZ", 150))
    h.evaluate()
    h.spend(("AWS", 95), ("AZ", 150))
    h.evaluate()
    assert seen[0] == frozenset()
    assert seen[1] == frozenset()
    assert seen[2] == frozenset({"AWS"})
    assert seen[3] == frozenset({"AWS", "AZ"})
    assert h.state("AWS").state == lc.FIRING


def test_check_without_firing_is_called_as_before(tmp_path):
    h = Harness(tmp_path, fire_after=2)
    h.spend(("AWS", 150))
    h.evaluate()
    assert h.state("AWS").state == lc.PENDING


def test_failed_fire_after_pending_is_retried_without_reentering_pending(tmp_path):
    notifiers = {"a": Recorder("a", fail=1)}
    h = Harness(tmp_path, fire_after=2, notifiers=notifiers)
    a = notifiers["a"]
    h.spend(("AWS", 150))
    h.evaluate()
    h.evaluate()
    assert a.calls == []
    assert h.state("AWS").state == lc.PENDING
    h.engine.tick()
    assert a.headlines() == [("send", "[FIRING] Cloud spend over budget — AWS")]
    assert h.state("AWS").state == lc.FIRING
    h.evaluate()
    assert len(a.calls) == 1


def test_streak_survives_a_rebuilt_engine(tmp_path):
    h = Harness(tmp_path, fire_after=2)
    h.spend(("AWS", 150))
    h.evaluate()
    states = FileStateStore(tmp_path / "cache", clock=h.clock)
    engine = AlertEngine(h.dashboards, h.store, states, h.notifiers, URL, clock=h.clock)
    engine.evaluate(h.dashboard, h.alert)
    assert h.notifiers["a"].headlines() == [("send", "[FIRING] Cloud spend over budget — AWS")]


def test_pending_and_recovering_instances_are_not_pruned(tmp_path):
    clock = Clock()
    states = FileStateStore(tmp_path, clock=clock)
    old = NOW - timedelta(days=40)
    states.save((SLUG, "over_budget", "p"), lc.InstanceState(state=lc.PENDING, streak=1, pending_since=old))
    states.save(
        (SLUG, "over_budget", "r"),
        lc.InstanceState(state=lc.RECOVERING, streak=1, firing_since=old, last_notified_at=old),
    )
    assert set(k for _, _, k in states.load_all()) == {"p", "r"}


def test_a_pending_instance_that_clears_leaves_nothing_behind(tmp_path):
    h = Harness(tmp_path, fire_after=2)
    h.spend(("AWS", 150))
    h.evaluate()
    h.spend()
    h.evaluate()
    assert h.state("AWS") is None


def test_an_evaluation_that_does_not_count_moves_no_streak(tmp_path):
    h = Harness(tmp_path, fire_after=2, resolve_after=2)
    a = h.notifiers["a"]
    h.spend(("AWS", 150))
    h.evaluate(counts=False)
    assert h.state("AWS") is None
    h.evaluate()
    h.evaluate(counts=False)
    assert h.state("AWS").state == lc.PENDING
    assert h.state("AWS").streak == 1
    h.spend()
    h.evaluate(counts=False)
    assert h.state("AWS").state == lc.PENDING
    h.spend(("AWS", 150))
    h.evaluate()
    assert a.headlines() == [("send", "[FIRING] Cloud spend over budget — AWS")]
    h.spend()
    h.evaluate(counts=False)
    assert h.state("AWS").state == lc.FIRING
    h.evaluate()
    h.evaluate(counts=False)
    assert h.state("AWS").state == lc.RECOVERING
    assert h.state("AWS").streak == 1


def test_evaluate_affected_counts_only_scheduled_inputs(tmp_path):
    h = Harness(tmp_path, fire_after=2)
    h.spend(("AWS", 150))
    h.engine.evaluate_affected(h.dashboard, {"spend"})
    assert h.state("AWS") is None
    h.engine.evaluate_affected(h.dashboard, {"spend"}, scheduled={"spend"})
    h.engine.evaluate_affected(h.dashboard, {"spend"}, scheduled={"spend"})
    assert h.notifiers["a"].headlines() == [("send", "[FIRING] Cloud spend over budget — AWS")]


def test_first_evaluations_do_not_count(tmp_path):
    h = Harness(tmp_path, fire_after=2)
    h.spend(("AWS", 150))
    h.engine.evaluate_unevaluated()
    assert h.states.read_meta(SLUG, "over_budget")["last_evaluated_at"] is not None
    assert h.state("AWS") is None


def write_state_file_without_counts(tmp_path):
    """An alert state file as written before fire_after and resolve_after existed: an instance firing since
    2026-12-07 09:00 UTC with its thread on notifier a."""
    path = tmp_path / "cache" / "_alerts" / SLUG / "over_budget.json"
    path.parent.mkdir(parents=True)
    since = "2026-12-07T09:00:00+00:00"
    meta = {
        "last_evaluated_at": since,
        "error": None,
        "error_refs": {},
        "cleared_refs": {},
        "error_notified": False,
        "pending_error_kind": None,
    }
    instance = {
        "state": "firing",
        "firing_since": since,
        "last_notified_at": since,
        "last_payload": {"summary": "AWS at 150"},
        "refs": {"a": {"id": "a-0"}},
        "ack": None,
    }
    path.write_text(json.dumps({"_meta": meta, "instances": {"AWS": {"instance": instance, "pending": None}}}))


def test_state_file_without_counts_keeps_working_with_defaults(tmp_path):
    write_state_file_without_counts(tmp_path)
    h = Harness(tmp_path)
    a = h.notifiers["a"]
    assert h.state("AWS").streak == 0
    assert h.state("AWS").pending_since is None
    h.spend()
    h.evaluate()
    assert a.headlines()[0] == ("reply", "[RESOLVED] Cloud spend over budget — AWS is back")
    assert a.calls[0][1] == {"id": "a-0"}
    assert a.calls[0][2].lines[0] == "Fired for 24h; last: AWS at 150"


def test_state_file_without_counts_keeps_working_with_resolve_after(tmp_path):
    write_state_file_without_counts(tmp_path)
    h = Harness(tmp_path, resolve_after=2)
    a = h.notifiers["a"]
    h.spend()
    h.evaluate()
    assert h.state("AWS").state == lc.RECOVERING
    h.evaluate()
    assert a.headlines()[0] == ("reply", "[RESOLVED] Cloud spend over budget — AWS is back")
    assert a.calls[0][1] == {"id": "a-0"}
    assert a.calls[0][2].lines[0] == "Clear for 2 evaluations; fired for 24h; last: AWS at 150"


def refresher_with_alert(tmp_path, entry):
    folder = write_dashboard(
        tmp_path / "dashboards", "alert-refresh", queries={"rows": "SELECT 1 AS x"}, alerts={"big": entry}
    )
    (folder / "transforms").mkdir()
    (folder / "transforms" / "totals.py").write_text(textwrap.dedent(TOTALS))
    write_alert(folder, "big", WATCH_TOTAL)
    dashboards = load_root(tmp_path / "dashboards")
    store = make_stores(tmp_path)
    a = Recorder("a")
    engine = AlertEngine(dashboards, store, FileStateStore(tmp_path / "cache"), {"a": a}, URL)
    r = Refresher(dashboards, store, {"warehouse": FakeSource({"SELECT 1 AS x": [{"x": 2}, {"x": 5}]})}, engine=engine)
    return r, a


def run_refreshes(r, a, *batches):
    """Run each batch of enqueue reasons as one refresh pass; the number of messages sent after each pass."""
    sent = []

    async def go():
        worker = asyncio.create_task(r.worker())
        for batch in batches:
            for reason in batch:
                r.enqueue("alert-refresh", ["rows"], reason=reason)
            await r._queue.join()
            sent.append(len(a.calls))
        worker.cancel()

    asyncio.run(go())
    return sent


def test_only_scheduled_refreshes_count_toward_fire_after(tmp_path):
    r, a = refresher_with_alert(tmp_path, {"notify": ["a"], "fire_after": 2})
    sent = run_refreshes(r, a, ["manual by someone@example.com"], ["startup"], ["schedule"], ["schedule"])
    assert sent == [0, 0, 0, 1]
    assert a.headlines() == [("send", "[FIRING] Big — total")]


def test_a_manual_refresh_merged_with_a_scheduled_one_counts(tmp_path):
    r, a = refresher_with_alert(tmp_path, {"notify": ["a"], "fire_after": 2})
    batches = (["manual by someone@example.com", "schedule"], ["schedule", "manual by someone@example.com"])
    assert run_refreshes(r, a, *batches) == [0, 1]
