import re
import time
from datetime import UTC, datetime, timedelta

from dashsmith.alerting.lifecycle import FIRING, NORMAL, PENDING, RECOVERING, InstanceState
from dashsmith.config import AuthConfig
from tests.conftest import FakeSource, write_alert, write_dashboard, write_space
from tests.test_alert_engine import Recorder
from tests.test_app import FIONA, X, drain, make_client

SPEND = "SELECT provider, amount FROM spend"
OVER = """
    INPUTS = ["spend"]
    TITLE = "Cloud spend over budget"

    def check(spend):
        return [
            {"key": r["provider"], "summary": f"{r['provider']} at {r['amount']}", "values": {"amount": r["amount"]}}
            for r in spend
            if r["amount"] > 100
        ]
"""
ORIGIN = {"Origin": "http://testserver"}


def project(tmp_path, rows, space=None, **entry):
    root = tmp_path / "dashboards"
    if space:
        write_space(root, space)
    folder = write_dashboard(
        root,
        "cloud-costs",
        queries={"spend": SPEND},
        space=space,
        title="Cloud costs",
        alerts={"over_budget": {"notify": ["local"], "owners": ["someone@example.com"], **entry}},
    )
    write_alert(folder, "over_budget", OVER)
    write_dashboard(root, "plain", title="Plain")
    return FakeSource({SPEND: rows})


def client_for(tmp_path, fake, **settings):
    settings.setdefault("notifiers", {"local": {"type": "log"}})
    settings.setdefault("public_url", "https://dashboards.example.com")
    return make_client(tmp_path, fake, **settings)


def settle(c, key="AWS"):
    """Wait for the start-up refresh and the evaluation after it; swap the log notifier for a Recorder."""
    drain(c.app.state.refresher)
    engine = c.app.state.engine
    for _ in range(100):
        if engine.states.read_meta("cloud-costs", "over_budget")["last_evaluated_at"]:
            break
        time.sleep(0.05)
    engine.notifiers["local"] = Recorder("local")
    return engine


def ack(c, key="AWS", reason="looking into it", headers=None, alert="over_budget", slug="cloud-costs"):
    return c.post(
        f"/d/{slug}/alerts/{alert}/ack",
        data={"key": key, "reason": reason},
        headers={**ORIGIN, **(headers or {})},
        follow_redirects=False,
    )


def test_alerts_page_lists_firing_first(tmp_path):
    fake = project(tmp_path, [{"provider": "AWS", "amount": 150}, {"provider": "GCP", "amount": 50}])
    with client_for(tmp_path, fake) as c:
        engine = settle(c)
        recent = engine.clock() - timedelta(days=2)
        engine.states.save(
            ("cloud-costs", "over_budget", "Azure"),
            InstanceState(state=NORMAL, firing_since=recent, last_notified_at=recent, last_payload={"summary": "old"}),
        )
        html = c.get("/d/cloud-costs/alerts/").text
        assert c.get("/d/cloud-costs/alerts").status_code == 200
    assert "Cloud spend over budget" in html
    assert 'id="over_budget/AWS"' in html and 'id="over_budget/Azure"' in html
    assert html.index('id="over_budget/AWS"') < html.index('id="over_budget/Azure"')
    assert "AWS at 150" in html
    assert "someone@example.com" in html and "local" in html and "24h" in html
    assert 'action="/d/cloud-costs/alerts/over_budget/ack"' in html
    assert '<input type="hidden" name="key" value="AWS">' in html
    assert re.search(r"<textarea[^>]*name=\"reason\"[^>]*required", html)
    assert "[FIRING] Cloud spend over budget — AWS" in html  # the event log


def test_alerts_page_respects_access(tmp_path):
    fake = project(tmp_path, [{"provider": "AWS", "amount": 150}], space="fin")
    (tmp_path / "access.yml").write_text("spaces:\n  fin: [fiona@acme.com]\n")
    with client_for(tmp_path, fake, auth=AuthConfig(mode="proxy", email_header="X-Email")) as c:
        settle(c)
        refused, missing = c.get("/d/cloud-costs/alerts/", headers=X), c.get("/d/nope/alerts/", headers=X)
        assert refused.status_code == missing.status_code == 404
        assert refused.content == missing.content
        refused_ack = ack(c, headers=X)
        missing_ack = ack(c, headers=X, slug="nope")
        assert refused_ack.status_code == missing_ack.status_code == 404
        assert refused_ack.content == missing_ack.content == missing.content
        assert c.get("/api/dashboards/cloud-costs/alerts", headers=X).status_code == 404
        assert c.get("/d/cloud-costs/alerts/", headers=FIONA).status_code == 200
        assert c.app.state.engine.notifiers["local"].calls == []


def test_no_alerts_page_is_404(tmp_path):
    fake = project(tmp_path, [])
    with client_for(tmp_path, fake) as c:
        settle(c)
        none, missing = c.get("/d/plain/alerts/"), c.get("/d/nope/alerts/")
    assert none.status_code == 404
    assert none.content == missing.content


def test_ack_requires_same_origin(tmp_path):
    fake = project(tmp_path, [{"provider": "AWS", "amount": 150}])
    with client_for(tmp_path, fake) as c:
        engine = settle(c)
        url = "/d/cloud-costs/alerts/over_budget/ack"
        form = {"key": "AWS", "reason": "x"}
        assert c.post(url, data=form).status_code == 403
        assert c.post(url, data=form, headers={"Origin": "https://evil.example.com"}).status_code == 403
        assert c.post(url, data=form, headers={"Origin": "null"}).status_code == 403
        assert c.post(url, data=form, headers={"Referer": "https://evil.example.com/x"}).status_code == 403
        good = c.post(
            url, data=form, headers={"Referer": "http://testserver/d/cloud-costs/alerts/"}, follow_redirects=False
        )
        assert good.status_code == 303
        assert engine.states.load(("cloud-costs", "over_budget", "AWS")).ack.reason == "x"


def test_ack_requires_reason(tmp_path):
    fake = project(tmp_path, [{"provider": "AWS", "amount": 150}])
    with client_for(tmp_path, fake) as c:
        engine = settle(c)
        assert ack(c, reason="   ").status_code == 400
        assert ack(c, alert="nope").status_code == 404
        assert engine.states.load(("cloud-costs", "over_budget", "AWS")).ack is None


def test_ack_not_firing_is_409(tmp_path):
    fake = project(tmp_path, [{"provider": "GCP", "amount": 50}])
    with client_for(tmp_path, fake) as c:
        settle(c)
        response = ack(c, key="AWS")
    assert response.status_code == 409
    assert "Nothing to acknowledge" in response.text


def test_ack_then_resolve_then_refire(tmp_path):
    fake = project(tmp_path, [{"provider": "AWS", "amount": 150}])
    with client_for(tmp_path, fake, auth=AuthConfig(mode="proxy", email_header="X-Email")) as c:
        engine = settle(c)
        recorder = engine.notifiers["local"]
        response = ack(c, headers=X, reason="budget raised next week")
        assert response.status_code == 303
        assert response.headers["location"] == "/d/cloud-costs/alerts/#over_budget/AWS"
        assert [m.headline for what, _, m in recorder.calls if what == "reply" and m.kind == "acked"] == [
            "[ACKED] Cloud spend over budget — AWS"
        ]
        assert any("x@acme.com: budget raised next week" in line for line in recorder.calls[0][2].lines)
        html = c.get("/d/cloud-costs/alerts/", headers=X).text
        assert "budget raised next week" in html and 'name="reason"' not in html

        dashboard = c.app.state.dashboards["cloud-costs"]
        alert = dashboard.alerts["over_budget"]
        store = c.app.state.refresher.store
        entry = store.read("cloud-costs", "spend")
        store.write("cloud-costs", "spend", {**entry, "rows": [{"provider": "AWS", "amount": 50}]})
        engine.evaluate(dashboard, alert)
        resolved = [m for _, _, m in recorder.calls if m.kind == "resolved"]
        assert resolved and any("by x@acme.com: budget raised next week" in line for line in resolved[0].lines)

        store.write("cloud-costs", "spend", {**entry, "rows": [{"provider": "AWS", "amount": 200}]})
        engine.evaluate(dashboard, alert)
        state = engine.states.load(("cloud-costs", "over_budget", "AWS"))
        assert state.state == FIRING and not (state.ack and state.ack.covers(state))
        assert 'name="reason"' in c.get("/d/cloud-costs/alerts/", headers=X).text


def test_ack_identity_anonymous_in_mode_none(tmp_path):
    fake = project(tmp_path, [{"provider": "AWS", "amount": 150}])
    with client_for(tmp_path, fake) as c:
        engine = settle(c)
        assert ack(c).status_code == 303
        assert engine.states.load(("cloud-costs", "over_budget", "AWS")).ack.by == "anonymous"


def test_bell_shows_firing_count(tmp_path):
    fake = project(tmp_path, [{"provider": "AWS", "amount": 150}, {"provider": "GCP", "amount": 120}])
    with client_for(tmp_path, fake) as c:
        settle(c)
        html = c.get("/d/cloud-costs/").text
        plain = c.get("/d/plain/").text
        c.app.state.engine.states.save(("cloud-costs", "over_budget", "AWS"), InstanceState())
        c.app.state.engine.states.save(("cloud-costs", "over_budget", "GCP"), InstanceState())
        quiet = c.get("/d/cloud-costs/").text
    bell = re.search(r'<a [^>]*href="/d/cloud-costs/alerts/"[^>]*aria-label="Alerts"[^>]*>(.*?)</a>', html, re.S)
    assert bell and '<span class="bell-count">2</span>' in bell.group(1)
    assert 'aria-label="Alerts"' not in plain
    assert 'aria-label="Alerts"' in quiet and "bell-count" not in quiet


def test_api_alerts(tmp_path):
    fake = project(tmp_path, [{"provider": "AWS", "amount": 150}])
    since = datetime(2026, 1, 1, tzinfo=UTC)
    with client_for(tmp_path, fake) as c:
        settle(c)
        body = c.get("/api/dashboards/cloud-costs/alerts").json()
        assert c.get("/api/dashboards/plain/alerts").json() == {"alerts": []}
        assert c.get("/api/dashboards/nope/alerts").status_code == 404
    [alert] = body["alerts"]
    assert alert["name"] == "over_budget" and alert["title"] == "Cloud spend over budget"
    assert alert["firing"] == 1 and alert["error"] is None
    [instance] = alert["instances"]
    assert instance["key"] == "AWS" and instance["state"] == FIRING
    assert instance["summary"] == "AWS at 150" and instance["values"] == {"amount": 150}
    assert instance["ack"] is None
    assert datetime.fromisoformat(instance["firing_since"]) > since


def test_ack_same_origin_by_host_or_public_url(tmp_path):
    fake = project(tmp_path, [{"provider": "AWS", "amount": 150}, {"provider": "GCP", "amount": 150}])
    with client_for(tmp_path, fake) as c:
        engine = settle(c)
        url = "/d/cloud-costs/alerts/over_budget/ack"
        by_host = c.post(
            url, data={"key": "AWS", "reason": "x"}, headers={"Origin": "http://testserver"}, follow_redirects=False
        )
        assert by_host.status_code == 303
        public = {"Origin": "https://dashboards.example.com"}
        by_public_url = c.post(url, data={"key": "GCP", "reason": "y"}, headers=public, follow_redirects=False)
        assert by_public_url.status_code == 303
        referer = {"Referer": "https://dashboards.example.com/d/cloud-costs/alerts/"}
        assert (
            c.post(url, data={"key": "GCP", "reason": "z"}, headers=referer, follow_redirects=False).status_code == 303
        )
        assert engine.states.load(("cloud-costs", "over_budget", "GCP")).ack.reason == "z"


def test_ack_other_origin_refused_without_public_url(tmp_path):
    fake = project(tmp_path, [{"provider": "AWS", "amount": 150}])
    with client_for(tmp_path, fake, public_url="") as c:
        settle(c)
        public = {"Origin": "https://dashboards.example.com"}
        assert ack(c).status_code == 303
        assert (
            c.post(
                "/d/cloud-costs/alerts/over_budget/ack", data={"key": "AWS", "reason": "x"}, headers=public
            ).status_code
            == 403
        )


def test_pending_delivery_is_visible(tmp_path):
    fake = project(tmp_path, [{"provider": "AWS", "amount": 150}])
    with client_for(tmp_path, fake) as c:
        engine = settle(c)
        engine.notifiers["local"] = Recorder("local", fail=99)
        store = c.app.state.refresher.store
        entry = store.read("cloud-costs", "spend")
        rows = [{"provider": "AWS", "amount": 150}, {"provider": "GCP", "amount": 300}]
        store.write("cloud-costs", "spend", {**entry, "rows": rows})
        dashboard = c.app.state.dashboards["cloud-costs"]
        engine.evaluate(dashboard, dashboard.alerts["over_budget"])
        assert engine.states.load(("cloud-costs", "over_budget", "GCP")) is None
        html = c.get("/d/cloud-costs/alerts/").text
        body = c.get("/api/dashboards/cloud-costs/alerts").json()
        page = c.get("/d/cloud-costs/").text
    assert "Delivery failing" in html
    assert "Firing · not delivered" in html
    assert "local: NotifyError: local is down" in html
    [alert] = body["alerts"]
    assert alert["delivery_failing"] is True and alert["firing"] == 2
    gcp = next(i for i in alert["instances"] if i["key"] == "GCP")
    assert gcp["pending"] == {"kind": "fire", "failing": ["local"], "errors": {"local": "NotifyError: local is down"}}
    assert gcp["summary"] == "GCP at 300"
    assert next(i for i in alert["instances"] if i["key"] == "AWS")["pending"] is None
    assert '<span class="bell-count">2</span>' in page


def test_ack_body_over_16_kb_is_413(tmp_path):
    fake = project(tmp_path, [{"provider": "AWS", "amount": 150}])
    with client_for(tmp_path, fake) as c:
        engine = settle(c)
        assert ack(c, reason="x" * 17_000).status_code == 413
        assert engine.states.load(("cloud-costs", "over_budget", "AWS")).ack is None


def test_missing_public_url_is_logged(tmp_path, caplog):
    fake = project(tmp_path, [])
    with caplog.at_level("ERROR", logger="dashsmith"), client_for(tmp_path, fake, public_url="") as c:
        settle(c)
    assert "dashsmith.yml sets no public_url: the links in alert messages do not reach the app" in caplog.messages


def test_pending_fire_shows_its_new_episode(tmp_path):
    fake = project(tmp_path, [{"provider": "AWS", "amount": 150}])
    old = datetime(2026, 1, 1, tzinfo=UTC)
    with client_for(tmp_path, fake) as c:
        engine = settle(c)
        engine.states.save(
            ("cloud-costs", "over_budget", "GCP"),
            InstanceState(state=NORMAL, firing_since=old, last_notified_at=old, last_payload={"summary": "old"}),
        )
        engine.notifiers["local"] = Recorder("local", fail=99)
        store = c.app.state.refresher.store
        entry = store.read("cloud-costs", "spend")
        store.write("cloud-costs", "spend", {**entry, "rows": [{"provider": "GCP", "amount": 300}]})
        dashboard = c.app.state.dashboards["cloud-costs"]
        engine.evaluate(dashboard, dashboard.alerts["over_budget"])
        body = c.get("/api/dashboards/cloud-costs/alerts").json()
        html = c.get("/d/cloud-costs/alerts/").text
    gcp = next(i for i in body["alerts"][0]["instances"] if i["key"] == "GCP")
    assert gcp["summary"] == "GCP at 300"
    assert datetime.fromisoformat(gcp["firing_since"]) > old
    assert "retried on the next scheduler tick or evaluation" in html


def source_links(html):
    return re.findall(r'<a class="alert-source" href="([^"]*)"', html)


def test_alerts_page_links_each_alert_to_its_source(tmp_path):
    fake = project(tmp_path, [])
    with client_for(tmp_path, fake, repo_url="https://github.com/acme/dash") as c:
        settle(c)
        html = c.get("/d/cloud-costs/alerts/").text
    assert source_links(html) == [
        "https://github.com/acme/dash/blob/main/dashboards/cloud-costs/alerts/over_budget.py#L5"
    ]
    assert "over_budget.py:5" in html


def test_alerts_page_has_no_source_link_without_repo_url(tmp_path):
    fake = project(tmp_path, [])
    with client_for(tmp_path, fake) as c:
        settle(c)
        html = c.get("/d/cloud-costs/alerts/").text
    assert source_links(html) == []
    assert "alert-source" not in html


def test_source_link_uses_repo_ref_and_repo_dir(tmp_path):
    fake = project(tmp_path, [], space="finance")
    with client_for(
        tmp_path, fake, repo_url="https://github.com/acme/mono/", repo_ref="release/2026", repo_dir="analytics"
    ) as c:
        settle(c)
        html = c.get("/d/cloud-costs/alerts/").text
    assert source_links(html) == [
        "https://github.com/acme/mono/blob/release/2026/analytics/dashboards/finance/cloud-costs/alerts/over_budget.py#L5"
    ]


def test_source_link_is_escaped(tmp_path):
    fake = project(tmp_path, [])
    with client_for(tmp_path, fake, repo_url='https://github.com/acme/dash"><b>x', repo_ref="a&b#c") as c:
        settle(c)
        html = c.get("/d/cloud-costs/alerts/").text
    assert source_links(html) == [
        "https://github.com/acme/dash&#34;&gt;&lt;b&gt;x/blob/a%26b%23c/dashboards/cloud-costs/alerts/over_budget.py#L5"
    ]
    assert '"><b>x' not in html


def descriptions(html):
    return re.findall(r'<p class="alert-description">(.*?)</p>', html, re.S)


def test_alerts_page_shows_the_description_in_paragraphs_escaped(tmp_path):
    fake = project(tmp_path, [])
    path = tmp_path / "dashboards" / "cloud-costs" / "alerts" / "over_budget.py"
    path.write_text('"""Posts when spend > budget & <b>rises</b>.\n\nFor the finance team."""\n' + path.read_text())
    with client_for(tmp_path, fake) as c:
        settle(c)
        html = c.get("/d/cloud-costs/alerts/").text
        api = c.get("/api/dashboards/cloud-costs/alerts").json()
    assert descriptions(html) == [
        "Posts when spend &gt; budget &amp; &lt;b&gt;rises&lt;/b&gt;.",
        "For the finance team.",
    ]
    assert api["alerts"][0]["description"] == "Posts when spend > budget & <b>rises</b>.\n\nFor the finance team."


def test_alerts_page_shows_no_description_without_one(tmp_path):
    fake = project(tmp_path, [])
    with client_for(tmp_path, fake) as c:
        settle(c)
        html = c.get("/d/cloud-costs/alerts/").text
        api = c.get("/api/dashboards/cloud-costs/alerts").json()
    assert descriptions(html) == []
    assert "alert-description" not in html
    assert api["alerts"][0]["description"] == ""


def test_alerts_page_prefers_the_dashboard_yml_description(tmp_path):
    fake = project(tmp_path, [], description="Fires above 100 per provider.")
    path = tmp_path / "dashboards" / "cloud-costs" / "alerts" / "over_budget.py"
    path.write_text('"""From the module."""\n' + path.read_text())
    with client_for(tmp_path, fake) as c:
        settle(c)
        html = c.get("/d/cloud-costs/alerts/").text
    assert descriptions(html) == ["Fires above 100 per provider."]


def test_alerts_page_shows_pending_and_recovering(tmp_path):
    fake = project(tmp_path, [{"provider": "AWS", "amount": 150}], fire_after=3, resolve_after=2)
    with client_for(tmp_path, fake) as c:
        engine = settle(c)
        now = engine.clock()
        engine.states.save(
            ("cloud-costs", "over_budget", "GCP"),
            InstanceState(
                state=PENDING, streak=1, pending_since=now, last_payload={"summary": "GCP at 130", "values": {"a": 1}}
            ),
        )
        engine.states.save(
            ("cloud-costs", "over_budget", "Azure"),
            InstanceState(
                state=RECOVERING,
                streak=1,
                firing_since=now - timedelta(hours=5),
                last_notified_at=now - timedelta(hours=5),
                last_payload={"summary": "Azure at 140"},
            ),
        )
        html = c.get("/d/cloud-costs/alerts/").text
        body = c.get("/api/dashboards/cloud-costs/alerts").json()
        bell = c.get("/d/cloud-costs/").text
    assert "Pending 1/3" in html and "GCP at 130" in html
    assert "Recovering 1/2" in html and "Azure at 140" in html
    assert "1 firing" in html and "1 pending" in html
    assert "Fires after" in html and "3 scheduled refreshes" in html
    assert "Resolves after" in html and "2 scheduled refreshes" in html
    assert html.index('id="over_budget/Azure"') < html.index('id="over_budget/GCP"')
    gcp = html[html.index('id="over_budget/GCP"') :]
    gcp = gcp[: gcp.index("</article>")]
    assert "ack-form" not in gcp
    assert '<article class="instance instance-breaching" id="over_budget/GCP">' in html
    azure = html[html.index('id="over_budget/Azure"') :]
    azure = azure[: azure.index("</article>")]
    assert "ack-form" in azure
    assert '<article class="instance instance-recovering" id="over_budget/Azure">' in html
    [alert] = body["alerts"]
    assert alert["firing"] == 1
    states = {i["key"]: (i["state"], i["streak"]) for i in alert["instances"]}
    assert states == {"Azure": (RECOVERING, 1), "GCP": (PENDING, 1)}
    count = re.search(r'<a [^>]*aria-label="Alerts"[^>]*>(.*?)</a>', bell, re.S).group(1)
    assert '<span class="bell-count">1</span>' in count


def test_ack_a_recovering_instance(tmp_path):
    fake = project(tmp_path, [{"provider": "AWS", "amount": 50}], resolve_after=2)
    with client_for(tmp_path, fake) as c:
        engine = settle(c)
        now = engine.clock()
        engine.states.save(
            ("cloud-costs", "over_budget", "Azure"),
            InstanceState(state=RECOVERING, streak=1, firing_since=now, last_notified_at=now),
        )
        assert ack(c, key="Azure").status_code == 303
        assert engine.states.load(("cloud-costs", "over_budget", "Azure")).ack is not None


def test_ack_a_pending_instance_is_409(tmp_path):
    fake = project(tmp_path, [{"provider": "AWS", "amount": 50}], fire_after=2)
    with client_for(tmp_path, fake) as c:
        engine = settle(c)
        engine.states.save(
            ("cloud-costs", "over_budget", "GCP"),
            InstanceState(state=PENDING, streak=1, pending_since=engine.clock()),
        )
        assert ack(c, key="GCP").status_code == 409
