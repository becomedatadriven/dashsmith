"""GET /health/alerts: whether each alert was evaluated when its inputs' schedules say it should have been."""

import textwrap
import time
from datetime import UTC, datetime

import pytest

from dashsmith.alerting.engine import ERROR
from dashsmith.alerting.files import default_meta
from dashsmith.alerting.lifecycle import FIRING, InstanceState
from dashsmith.config import AuthConfig
from dashsmith.refresher import alert_due
from dashsmith.sources import QueryError
from tests.conftest import FakeSource, load_root, write_alert, write_dashboard
from tests.test_alerts_page import SPEND, client_for, project, settle
from tests.test_app import drain

# The dashboards refresh at 06:00 UTC ("0 6 * * *"); with the default 30-minute grace the due fire is 06:00 today.
NOW = datetime(2026, 12, 9, 7, 0, tzinfo=UTC)
DUE = datetime(2026, 12, 9, 6, 0, tzinfo=UTC)
YESTERDAY = datetime(2026, 12, 8, 6, 0, tzinfo=UTC)
SLUG, ALERT = "cloud-costs", "over_budget"
SECRET = "password=hunter2 in relation spend_internal"


def scheduled(tmp_path, rows=(), **settings):
    """A client on the cloud-costs project, with the scheduler on unless `settings` turn it off."""
    fake = project(tmp_path, list(rows))
    settings.setdefault("scheduler", True)
    return client_for(tmp_path, fake, **settings)


def set_meta(engine, slug=SLUG, alert=ALERT, **fields):
    engine.states.write_meta(slug, alert, {**default_meta(), **fields})


def at(c, **fields):
    """Settle the app, pin its clock to NOW and give the alert the evaluation record `fields`."""
    engine = settle(c)
    engine.clock = lambda: NOW
    set_meta(engine, **fields)
    return engine


def only(body):
    [alert] = body["alerts"]
    return alert


def test_evaluated_after_the_due_fire_is_ok(tmp_path):
    with scheduled(tmp_path) as c:
        at(c, last_evaluated_at=DUE.replace(minute=5).isoformat())
        r = c.get("/health/alerts")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["late_after_minutes"] == 30
    assert datetime.fromisoformat(body["checked_at"]) == NOW
    assert only(body) == {
        "dashboard": SLUG,
        "alert": ALERT,
        "status": "ok",
        "expected_by": DUE.isoformat(),
        "last_evaluated_at": DUE.replace(minute=5).isoformat(),
    }


def test_evaluated_before_the_due_fire_is_late(tmp_path):
    with scheduled(tmp_path) as c:
        at(c, last_evaluated_at=YESTERDAY.replace(minute=5).isoformat())
        r = c.get("/health/alerts")
    assert r.status_code == 503
    assert r.json()["ok"] is False
    assert only(r.json())["status"] == "late"


def test_never_evaluated_is_never(tmp_path):
    with scheduled(tmp_path) as c:
        at(c)
        r = c.get("/health/alerts")
    assert r.status_code == 503
    alert = only(r.json())
    assert alert["status"] == "never"
    assert alert["last_evaluated_at"] is None
    assert alert["expected_by"] == DUE.isoformat()


def test_error_is_error_and_its_text_is_not_shown(tmp_path):
    with scheduled(tmp_path) as c:
        at(c, last_evaluated_at=DUE.replace(minute=5).isoformat(), error=SECRET, pending_error_kind=ERROR)
        r = c.get("/health/alerts")
    assert r.status_code == 503
    assert only(r.json())["status"] == "error"
    assert "hunter2" not in r.text and "spend_internal" not in r.text


def test_failing_delivery_is_delivery_failing_and_shows_no_values(tmp_path):
    with scheduled(tmp_path) as c:
        engine = at(c, last_evaluated_at=DUE.replace(minute=5).isoformat())
        state = InstanceState(state=FIRING, firing_since=NOW, last_payload={"summary": "AWS at 987654"})
        engine.states.save_pending(
            (SLUG, ALERT, "AWS"),
            {"kind": "fire", "message": {}, "new_state": state.to_dict(), "delivered": {}, "errors": {"local": SECRET}},
        )
        r = c.get("/health/alerts")
    assert r.status_code == 503
    assert only(r.json())["status"] == "delivery_failing"
    for hidden in ("987654", "AWS", "hunter2"):
        assert hidden not in r.text


def test_error_wins_over_a_failing_delivery_and_lateness(tmp_path):
    with scheduled(tmp_path) as c:
        engine = at(c, last_evaluated_at=YESTERDAY.isoformat(), error="boom")
        engine.states.save_pending(
            (SLUG, ALERT, "AWS"),
            {"kind": "fire", "message": {}, "new_state": InstanceState().to_dict(), "delivered": {}},
        )
        assert only(c.get("/health/alerts").json())["status"] == "error"
        set_meta(engine, last_evaluated_at=YESTERDAY.isoformat())
        assert only(c.get("/health/alerts").json())["status"] == "delivery_failing"
        set_meta(engine)
        assert only(c.get("/health/alerts").json())["status"] == "delivery_failing"


def test_scheduler_off_is_unscheduled_and_ok(tmp_path):
    with scheduled(tmp_path, scheduler=False) as c:
        at(c)
        r = c.get("/health/alerts")
    assert r.status_code == 200
    assert only(r.json()) == {
        "dashboard": SLUG,
        "alert": ALERT,
        "status": "unscheduled",
        "expected_by": None,
        "last_evaluated_at": None,
    }


def test_unscheduled_still_reports_an_error(tmp_path):
    with scheduled(tmp_path, scheduler=False) as c:
        at(c, last_evaluated_at=DUE.isoformat(), error="boom")
        r = c.get("/health/alerts")
    assert r.status_code == 503
    assert only(r.json())["status"] == "error"


def test_late_after_moves_the_due_fire(tmp_path):
    with scheduled(tmp_path) as c:
        at(c, last_evaluated_at=YESTERDAY.replace(minute=5).isoformat())
        r = c.get("/health/alerts?late_after=90")
        zero = c.get("/health/alerts?late_after=0")
    assert r.status_code == 200
    assert r.json()["late_after_minutes"] == 90
    assert only(r.json())["expected_by"] == YESTERDAY.isoformat()
    assert only(zero.json())["expected_by"] == DUE.isoformat()


@pytest.mark.parametrize("value", ["-1", "abc", "1.5", "", "²", "99999999999999999999"])
def test_bad_late_after_is_400(tmp_path, value):
    with scheduled(tmp_path) as c:
        at(c)
        r = c.get("/health/alerts", params={"late_after": value})
    assert r.status_code == 400


def test_filters_and_unknown_names_are_404(tmp_path):
    with scheduled(tmp_path) as c:
        at(c, last_evaluated_at=DUE.isoformat())
        assert only(c.get(f"/health/alerts?dashboard={SLUG}").json())["alert"] == ALERT
        assert only(c.get(f"/health/alerts?dashboard={SLUG}&alert={ALERT}").json())["alert"] == ALERT
        assert c.get("/health/alerts?dashboard=plain").json()["alerts"] == []
        assert c.get("/health/alerts?dashboard=nope").status_code == 404
        assert c.get(f"/health/alerts?dashboard={SLUG}&alert=nope").status_code == 404
        assert c.get("/health/alerts?dashboard=plain&alert=over_budget").status_code == 404
        assert only(c.get(f"/health/alerts?alert={ALERT}").json())["dashboard"] == SLUG
        assert c.get("/health/alerts?alert=nope").status_code == 404


def test_no_alerts_is_ok_and_empty(tmp_path):
    write_dashboard(tmp_path / "dashboards", "plain")
    with client_for(tmp_path, FakeSource(), scheduler=True) as c:
        r = c.get("/health/alerts")
    assert r.status_code == 200
    assert r.json()["ok"] is True and r.json()["alerts"] == []


def test_needs_no_sign_in_when_auth_is_on(tmp_path):
    auth = AuthConfig(mode="proxy", allowed_domains=("acme.com",))
    with scheduled(tmp_path, auth=auth) as c:
        at(c, last_evaluated_at=DUE.isoformat())
        assert c.get("/api/dashboards").status_code == 401
        r = c.get("/health/alerts")
    assert r.status_code == 200
    assert only(r.json())["status"] == "ok"


def test_a_failed_input_refresh_puts_the_alert_in_error(tmp_path):
    fake = project(tmp_path, [])
    fake.results[SPEND] = QueryError(SECRET)
    with client_for(tmp_path, fake, scheduler=True) as c:
        engine = settle(c)
        engine.clock = lambda: NOW
        r = c.get("/health/alerts")
    assert r.status_code == 503
    assert only(r.json())["status"] == "error"
    assert "hunter2" not in r.text


TOTALS = """
    INPUTS = ["spend"]

    def build(spend):
        return [{"provider": r["provider"], "amount": r["amount"]} for r in spend]
"""

OVER_TOTALS = """
    INPUTS = ["totals", "budget"]

    def check(totals, budget):
        return []
"""


def test_due_fire_is_the_latest_among_the_inputs_and_what_they_are_built_from(tmp_path):
    # totals is a transform of spend: a refresh of spend also runs totals, then the alert. The crons are read in
    # Bucharest (UTC+2): spend at 06:30 UTC, budget at 04:00 UTC, totals at 01:00 UTC.
    folder = write_dashboard(
        tmp_path / "dashboards",
        "mixed",
        queries={"spend": SPEND, "budget": "SELECT 1 AS b"},
        timezone="Europe/Bucharest",
        datasets={"spend": {"refresh": "30 8 * * *"}, "totals": {"refresh": "0 3 * * *"}},
        alerts={"watch": {"notify": ["local"]}},
    )
    (folder / "transforms").mkdir()
    (folder / "transforms" / "totals.py").write_text(textwrap.dedent(TOTALS))
    write_alert(folder, "watch", OVER_TOTALS)
    with client_for(tmp_path, FakeSource({SPEND: []}), scheduler=True) as c:
        drain(c.app.state.refresher)
        engine = c.app.state.engine
        engine.clock = lambda: NOW
        set_meta(engine, "mixed", "watch")
        alert = only(c.get("/health/alerts?late_after=10").json())
    assert alert["expected_by"] == DUE.replace(minute=30).isoformat()


def test_a_cron_with_no_past_fire_is_left_out(tmp_path):
    folder = write_dashboard(tmp_path / "dashboards", "feb", refresh="0 0 31 2 *", alerts={"watch": {"notify": ["a"]}})
    write_alert(folder, "watch", "INPUTS = ['rows']\n\ndef check(rows):\n    return []\n")
    d = load_root(tmp_path / "dashboards")["feb"]
    assert alert_due(d, d.alerts["watch"], NOW) is None


def test_api_alerts_keeps_its_fields(tmp_path):
    with scheduled(tmp_path, [{"provider": "AWS", "amount": 150}]) as c:
        settle(c)
        [alert] = c.get(f"/api/dashboards/{SLUG}/alerts").json()["alerts"]
    assert set(alert) == {"name", "title", "description", "firing", "error", "delivery_failing", "instances"}


def cached_then_alerted(tmp_path, rows):
    """The cloud-costs project, its cache filled by a first start that had no alert, then its alert added."""
    fake = project(tmp_path, rows)
    alert_file = tmp_path / "dashboards" / SLUG / "alerts" / f"{ALERT}.py"
    alert_body = alert_file.read_text()
    alert_file.unlink()
    yml = tmp_path / "dashboards" / SLUG / "dashboard.yml"
    with_alert = yml.read_text()
    yml.write_text("\n".join(line for line in with_alert.splitlines() if not line.startswith("alerts:")) + "\n")
    with client_for(tmp_path, fake) as c:
        drain(c.app.state.refresher)
    alert_file.write_text(alert_body)
    yml.write_text(with_alert)
    fake.calls.clear()
    return fake


def first_pass(c):
    """Wait for the start-up refresh and the first evaluation of the alerts never evaluated."""
    refresher = c.app.state.refresher
    for _ in range(100):
        if refresher.first_evaluations_done:
            return c.app.state.engine
        time.sleep(0.05)
    raise AssertionError("the first evaluations never finished")


def test_a_new_alert_on_fresh_inputs_is_evaluated_at_start_up(tmp_path):
    fake = cached_then_alerted(tmp_path, [{"provider": "AWS", "amount": 150}])
    with client_for(tmp_path, fake, scheduler=True) as c:
        engine = first_pass(c)
        assert fake.calls == []
        assert engine.states.read_meta(SLUG, ALERT)["last_evaluated_at"] is not None
        assert engine.states.load((SLUG, ALERT, "AWS")).state == FIRING
        r = c.get("/health/alerts")
    assert r.status_code == 200
    assert only(r.json())["status"] == "ok"


def test_an_alert_evaluated_before_is_not_evaluated_at_start_up(tmp_path):
    fake = project(tmp_path, [])
    with client_for(tmp_path, fake, scheduler=True) as c:
        first_pass(c)
        before = c.app.state.engine.states.read_meta(SLUG, ALERT)["last_evaluated_at"]
    assert before is not None
    fake.calls.clear()
    with client_for(tmp_path, fake, scheduler=True) as c:
        engine = first_pass(c)
        assert fake.calls == []
        assert engine.states.read_meta(SLUG, ALERT)["last_evaluated_at"] == before


def test_scheduler_off_does_not_evaluate_new_alerts_at_start_up(tmp_path):
    fake = cached_then_alerted(tmp_path, [{"provider": "AWS", "amount": 150}])
    with client_for(tmp_path, fake) as c:
        drain(c.app.state.refresher)
        time.sleep(0.3)
        engine = c.app.state.engine
        assert c.app.state.refresher.first_evaluations_done is False
        assert engine.states.read_meta(SLUG, ALERT)["last_evaluated_at"] is None
        assert engine.states.load((SLUG, ALERT, "AWS")) is None
