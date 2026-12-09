import json
import logging
import re
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from dashsmith import app as app_module
from dashsmith.access import AccessError
from dashsmith.app import create_app, isolate_scripts, static_version
from dashsmith.config import AuthConfig, Settings
from dashsmith.sources import QueryError
from dashsmith.stores import StoreError
from tests.conftest import FakeSource, write_dashboard, write_space


def make_client(tmp_path, fake, **settings):
    settings.setdefault("scheduler", False)
    settings = Settings(
        root=tmp_path,
        dashboards_dir=tmp_path / "dashboards",
        cache_dir=tmp_path / "cache",
        default_source="warehouse",
        **settings,
    )
    client = TestClient(create_app(settings, lambda: {"warehouse": fake}))
    client.fake = fake
    return client


@pytest.fixture
def client(tmp_path):
    write_dashboard(tmp_path / "dashboards", queries={"rows": "SELECT 1 AS x"})
    with make_client(tmp_path, FakeSource({"SELECT 1 AS x": [{"x": 1}]})) as c:
        yield c


def wait_loaded(client, slug="demo", name="rows"):
    for _ in range(100):
        body = client.get(f"/api/dashboards/{slug}/datasets/{name}").json()
        if body["status"] != "pending":
            return body
        time.sleep(0.05)
    raise AssertionError("dataset never loaded")


def test_health(client):
    assert client.get("/health").json()["ok"] is True


def test_startup_loads_missing_datasets(client):
    body = wait_loaded(client)
    assert body["rows"] == [{"x": 1}]
    assert body["status"] == "ok"
    assert body["stale"] is False
    assert client.fake.calls[0][1] == "demo/rows"


ROWS = [{"i": 1, "f": 0.5, "s": "a", "b": True, "n": None, "d": "2026-01-02", "l": [1, {"k": "v"}]}]


def test_dataset_body_keeps_its_shape_and_values(tmp_path):
    write_dashboard(tmp_path / "dashboards", queries={"rows": "SELECT rows"})
    with make_client(tmp_path, FakeSource({"SELECT rows": ROWS})) as c:
        body = wait_loaded(c)
    assert list(body) == [
        "name",
        "description",
        "refresh",
        "next_run",
        "refreshed_at",
        "duration_ms",
        "rows",
        "error",
        "stale",
        "status",
    ]
    assert json.dumps(body["rows"]) == json.dumps(ROWS)
    assert (body["status"], body["error"], body["stale"]) == ("ok", None, False)


def test_page_embeds_dashboard_and_manifest(client):
    html = client.get("/d/demo/").text
    assert 'data-draw="n"' in html
    assert '"datasets": ["rows"]' in html
    assert "/static/dash.js" in html


def test_home_lists_dashboards_under_the_project_title(tmp_path):
    write_dashboard(tmp_path / "dashboards")
    with make_client(tmp_path, FakeSource(), title="Acme data", repo_url="https://github.com/acme/dash") as c:
        html = c.get("/").text
    assert "Acme data" in html and "Demo" in html
    assert 'href="https://github.com/acme/dash"' in html


def test_unknown_dashboard_and_dataset(client):
    assert client.get("/d/nope/").status_code == 404
    assert client.get("/api/dashboards/demo/datasets/nope").status_code == 404


def test_manual_refresh_runs_queries_again(client):
    wait_loaded(client)
    calls = len(client.fake.calls)
    assert client.post("/api/dashboards/demo/refresh").json() == {"queued": True}
    for _ in range(100):
        if len(client.fake.calls) > calls:
            break
        time.sleep(0.05)
    assert len(client.fake.calls) == calls + 1


def test_dataset_that_never_loaded_reports_its_error(tmp_path):
    write_dashboard(tmp_path / "dashboards", queries={"rows": "SELECT boom"})
    with make_client(tmp_path, FakeSource({"SELECT boom": QueryError("Code: 47. Unknown identifier")})) as c:
        body = wait_loaded(c)
    assert body["status"] == "error"
    assert "Unknown identifier" in body["error"]


def test_page_sidebar_lists_every_dashboard(tmp_path):
    write_dashboard(tmp_path / "dashboards", "alpha", title="Alpha")
    write_dashboard(tmp_path / "dashboards", "beta", title="Beta")
    with make_client(tmp_path, FakeSource()) as c:
        html = c.get("/d/beta/").text
    assert '<a href="/d/alpha/" title="Alpha">Alpha</a>' in html
    assert '<a href="/d/beta/" title="Beta" aria-current="page">Beta</a>' in html


def test_only_serves_the_named_dashboards(tmp_path):
    write_dashboard(tmp_path / "dashboards", "alpha")
    write_dashboard(tmp_path / "dashboards", "beta")
    with make_client(tmp_path, FakeSource(), only=frozenset({"beta"})) as c:
        assert [d["slug"] for d in c.get("/api/dashboards").json()] == ["beta"]


def test_static_urls_carry_the_build_version(client):
    html = client.get("/d/demo/").text
    assert f"/static/dash.css?v={static_version()}" in html
    assert f"/static/nav.js?v={static_version()}" in html


def test_inline_scripts_get_their_own_scope():
    page = '<script>const F = 1;</script><p>x</p><script src="a.js"></script><script>const F = 2;</script>'
    out = isolate_scripts(page)
    assert out.count("<script>{\n") == 2
    assert '<script src="a.js"></script>' in out


def test_pages_carry_the_project_theme_and_the_theme_button(tmp_path):
    write_dashboard(tmp_path / "dashboards")
    with make_client(tmp_path, FakeSource(), theme="light") as c:
        for path in ("/", "/d/demo/"):
            page = c.get(path).text
            assert '<html lang="en" data-theme-default="light" data-base="/">' in page
            assert "/static/theme.js" in page
            assert "data-theme-toggle" in page


def project_with_spaces(tmp_path, access="spaces:\n  fin: [fiona@acme.com]\n"):
    """`infra` in Default, `fin/budget` open only to fiona."""
    root = tmp_path / "dashboards"
    write_dashboard(root, "infra")
    write_space(root, "fin", title="Finance")
    write_dashboard(root, "budget", space="fin")
    (tmp_path / "access.yml").write_text(access)
    return tmp_path


def proxy_client(tmp_path):
    return make_client(tmp_path, FakeSource(), auth=AuthConfig(mode="proxy", email_header="X-Email"))


def drain(refresher):
    """Wait for the start-up refresh to finish, after which the worker leaves the store and the queue alone."""
    for _ in range(100):
        if not refresher.queued and refresher.running is None:
            return
        time.sleep(0.05)
    raise AssertionError("start-up refresh never finished")


X = {"X-Email": "x@acme.com"}
FIONA = {"X-Email": "fiona@acme.com"}


def test_dashboard_page_loads_export_js(client):
    page = client.get("/d/demo/").text
    assert "/static/export.js" in page
    assert page.index("/static/dash.js") < page.index("/static/export.js")


def test_filter_bar_is_rendered_only_with_filters(tmp_path):
    filters = {"supplier": {"type": "text", "label": "Supplier name"}, "period": {"type": "date-range"}}
    write_dashboard(tmp_path / "dashboards", "plain")
    write_dashboard(tmp_path / "dashboards", "filtered", filters=filters)
    with make_client(tmp_path, FakeSource()) as c:
        plain = c.get("/d/plain/").text
        filtered = c.get("/d/filtered/").text
    assert 'id="dash-filters"' not in plain
    assert "/static/filters.js" not in plain
    assert 'id="dash-filters"' in filtered
    assert "Supplier name" in filtered
    assert 'class="filter-toggle' in filtered
    assert filtered.index('id="dash-filters"') < filtered.index('<main class="page">')
    assert filtered.index("/static/dash.js") < filtered.index("/static/filters.js")


def test_filter_styles_use_theme_variables():
    css = (Path(app_module.__file__).parent / "static" / "dash.css").read_text()
    rules = re.findall(r"[^{}]*\.filter[-\w]*[^{}]*\{[^}]*\}", css)
    assert rules, "dash.css has no .filter-bar rules"
    assert not [r for r in rules if re.search(r"#[0-9a-fA-F]{3,8}\b", r)]


def test_export_off_marks_the_page(tmp_path):
    access = "spaces:\n  fin: {allow: [fiona@acme.com], export: false}\n"
    with proxy_client(project_with_spaces(tmp_path, access)) as c:
        budget = c.get("/d/budget/", headers=FIONA).text
        infra = c.get("/d/infra/", headers=FIONA).text
    assert "data-export-off" in budget
    assert "data-export-off" not in infra


def test_refused_page_matches_missing_page(tmp_path):
    with proxy_client(project_with_spaces(tmp_path)) as c:
        refused, missing = c.get("/d/budget/", headers=X), c.get("/d/nope/", headers=X)
        bare = c.get("/d/budget", headers=X)
    assert refused.status_code == missing.status_code == bare.status_code == 404
    assert refused.content == missing.content == bare.content

    def headers(r):
        return {k: v for k, v in r.headers.items() if k not in ("content-length", "date")}

    assert headers(refused) == headers(missing)
    assert refused.headers["content-length"] == missing.headers["content-length"]
    assert "Dashboard not found" in refused.text
    assert "This dashboard doesn&#39;t exist, or your account can&#39;t open it." in refused.text or (
        "This dashboard doesn't exist, or your account can't open it." in refused.text
    )
    assert "Go back home" in refused.text
    assert "Signed in as x@acme.com" in refused.text
    assert "Sign out" not in refused.text
    assert "budget" not in refused.text and "nope" not in missing.text


def test_member_opens_page(tmp_path):
    with proxy_client(project_with_spaces(tmp_path)) as c:
        assert c.get("/d/budget/", headers=FIONA).status_code == 200


def test_refused_api_matches_missing_api(tmp_path):
    with proxy_client(project_with_spaces(tmp_path)) as c:
        for method, path in [
            ("GET", "/api/dashboards/{}"),
            ("GET", "/api/dashboards/{}/datasets/rows"),
            ("POST", "/api/dashboards/{}/refresh"),
        ]:
            refused = c.request(method, path.format("budget"), headers=X)
            missing = c.request(method, path.format("nope"), headers=X)
            assert refused.status_code == missing.status_code == 404, path
            assert refused.json() == {"detail": "no dashboard named budget"}
            assert missing.json() == {"detail": "no dashboard named nope"}


def test_refused_dataset_never_reads_store(tmp_path):
    with proxy_client(project_with_spaces(tmp_path)) as c:
        drain(c.app.state.refresher)
        calls = []
        store = c.app.state.refresher.store
        store.meta = store.rows = store.read = lambda *a: calls.append(a)
        assert c.get("/api/dashboards/budget/datasets/rows", headers=X).status_code == 404
        assert c.get("/api/dashboards/budget", headers=X).status_code == 404
        assert c.get("/d/budget/", headers=X).status_code == 404
    assert calls == []


def test_refused_refresh_queues_nothing(tmp_path):
    with proxy_client(project_with_spaces(tmp_path)) as c:
        refresher = c.app.state.refresher
        drain(refresher)
        assert c.post("/api/dashboards/budget/refresh", headers=X).status_code == 404
        assert "budget" not in c.app.state.refresher.queued


def test_refused_is_logged(tmp_path, caplog):
    with proxy_client(project_with_spaces(tmp_path)) as c:
        caplog.clear()
        with caplog.at_level(logging.INFO, logger="dashsmith"):
            c.get("/d/budget/", headers=X)
            assert "refused fin/budget for x@acme.com" in caplog.messages
            caplog.clear()
            c.get("/d/nope/", headers=X)
    assert not [m for m in caplog.messages if "nope" in m]


def test_list_is_filtered(tmp_path):
    with proxy_client(project_with_spaces(tmp_path)) as c:
        assert {d["slug"] for d in c.get("/api/dashboards", headers=X).json()} == {"infra"}
        assert {d["slug"] for d in c.get("/api/dashboards", headers=FIONA).json()} == {"infra", "budget"}


def test_hidden_dashboards_stay_off_home_and_sidebar(tmp_path):
    with proxy_client(project_with_spaces(tmp_path)) as c:
        home = c.get("/", headers=X).text
        page = c.get("/d/infra/", headers=X).text
        assert "/d/infra/" in home and "/d/budget/" not in home and '"budget"' not in home
        assert "/d/budget/" not in page and '"budget"' not in page
        assert "/d/budget/" in c.get("/", headers=FIONA).text


def test_mode_none_sees_all_and_warns(tmp_path, caplog):
    project_with_spaces(tmp_path)
    with caplog.at_level(logging.WARNING, logger="dashsmith"), make_client(tmp_path, FakeSource()) as c:
        assert c.get("/d/budget/").status_code == 200
    assert "access.yml restricts fin, but auth.mode is none: every space is open" in caplog.messages


def test_proxy_without_jwt_warns(tmp_path, caplog):
    project_with_spaces(tmp_path)
    with caplog.at_level(logging.WARNING, logger="dashsmith"), proxy_client(tmp_path):
        pass
    assert (
        "access.yml restricts fin, but auth.mode proxy has no Cloudflare JWT check: the email header can be forged"
        in caplog.messages
    )


def test_no_rule_no_warning(tmp_path, caplog):
    project_with_spaces(tmp_path, access="admins: [boss@acme.com]\n")
    with caplog.at_level(logging.WARNING, logger="dashsmith"), make_client(tmp_path, FakeSource()):
        pass
    assert not [m for m in caplog.messages if "access.yml" in m]


def test_bad_access_yml_stops_startup(tmp_path):
    project_with_spaces(tmp_path, access="spaces:\n  nosuch: [a@acme.com]\n")
    with pytest.raises(AccessError), make_client(tmp_path, FakeSource()):
        pass


def project_with_ordered_spaces(tmp_path):
    root = tmp_path / "dashboards"
    write_dashboard(root, "infra", title="Infra")
    write_space(root, "growth", title="Growth", order=10, description="Acquisition")
    write_space(root, "fin", title="Fin", order=5)
    write_dashboard(root, "acq", space="growth", title="Acquisition")
    write_dashboard(root, "budget", space="fin", title="Budget")
    return tmp_path


def test_flat_project_sidebar_unchanged(client):
    html = client.get("/d/demo/").text
    assert "nav-space" not in html
    assert "Default" not in html
    assert '<ul class="nav-list">' in html
    assert "home-space" not in client.get("/").text


def test_sidebar_groups_in_order(tmp_path):
    with make_client(project_with_ordered_spaces(tmp_path), FakeSource()) as c:
        html = c.get("/d/infra/").text
        home = c.get("/").text
    heads = re.findall(r'class="nav-space-head"[^>]*>([^<]+)<', html)
    assert heads == ["Default", "Fin", "Growth"]
    assert re.findall(r'data-space="([^"]+)"', html) == ["default", "fin", "growth"]
    assert re.findall(r'class="home-space-toggle"[^>]*><svg[^>]*>.*?</svg>([^<]+)<', home) == [
        "Default",
        "Fin",
        "Growth",
    ]
    assert "<p>Acquisition</p>" in home


def test_home_space_folds_from_its_name(tmp_path):
    with make_client(project_with_ordered_spaces(tmp_path), FakeSource()) as c:
        home = c.get("/").text
    toggles = re.findall(
        r'<button class="home-space-toggle" aria-expanded="true" aria-controls="space-(\w+)"><svg[^>]*>.*?</svg>(\w+)'
        r'<span class="home-space-count"> \((\d+)\)</span>',
        home,
    )
    assert [(space, title) for space, title, _ in toggles] == [
        ("default", "Default"),
        ("fin", "Fin"),
        ("growth", "Growth"),
    ]
    for space, _, count in toggles:
        assert f'<div class="home-list" id="space-{space}">' in home
        assert int(count) >= 1
    assert "/static/home.js" in home or "home.js" in home


def test_home_without_spaces_has_no_fold(client):
    home = client.get("/").text
    assert "home-space-toggle" not in home and "home.js" not in home


def test_home_space_width_follows_its_dashboard_count(tmp_path):
    root = tmp_path / "dashboards"
    write_dashboard(root, "infra", title="Infra")
    write_space(root, "pair", title="Pair")
    write_space(root, "trio", title="Trio")
    for slug in ("p1", "p2"):
        write_dashboard(root, slug, space="pair", title=slug)
    for slug in ("t1", "t2", "t3"):
        write_dashboard(root, slug, space="trio", title=slug)
    write_space(root, "big", title="Big")
    for i in range(7):
        write_dashboard(root, f"b{i}", space="big", title=f"b{i}")
    with make_client(tmp_path, FakeSource()) as c:
        home = c.get("/").text
    assert '<div class="home-spaces">' in home
    assert re.findall(r'class="home-group home-span-(\w+)" data-space="([^"]+)"', home) == [
        ("1", "default"),
        ("all", "big"),
        ("2", "pair"),
        ("3", "trio"),
    ]


def test_flat_home_has_no_space_grid(client):
    assert "home-spaces" not in client.get("/").text


def index_of(html):
    """The search palette's index embedded in a page."""
    return json.loads(re.search(r'id="dash-index" type="application/json">(.*?)</script>', html, re.S).group(1))


def test_space_with_nothing_visible_is_hidden(tmp_path):
    with proxy_client(project_with_spaces(tmp_path)) as c:
        for path in ("/", "/d/infra/"):
            html = c.get(path, headers=X).text
            assert "Finance" not in html and 'data-space="fin"' not in html, path
            # Default alone shows as the flat list: no heading, no space in the index.
            assert "Default</" not in html and 'data-space="default"' not in html, path
            assert [sorted(e) for e in index_of(html)] == [["description", "owner", "slug", "title"]], path
        html = c.get("/d/infra/", headers=FIONA).text
        assert 'data-space="fin"' in html and "Default</" in html
        assert {e["slug"]: e["space"] for e in index_of(html)} == {"infra": "Default", "budget": "Finance"}


def test_sidebar_tooltip_has_full_title(tmp_path):
    write_dashboard(tmp_path / "dashboards", "ltv", title="LTV180 — forecasts and model error", description="D")
    with make_client(tmp_path, FakeSource()) as c:
        html = c.get("/d/ltv/").text
    link = re.search(r'<a href="/d/ltv/" title="([^"]*)"', html)
    assert link and link.group(1) == "LTV180 — forecasts and model error\n\nD"


def test_sidebar_tooltip_without_description_is_the_title(tmp_path):
    write_dashboard(tmp_path / "dashboards", "ltv", title="Long one")
    with make_client(tmp_path, FakeSource()) as c:
        html = c.get("/d/ltv/").text
    assert re.search(r'<a href="/d/ltv/" title="Long one"', html)


def test_index_carries_space_title(tmp_path):
    with make_client(project_with_ordered_spaces(tmp_path), FakeSource()) as c:
        html = c.get("/").text
    assert {e["slug"]: e["space"] for e in index_of(html)} == {"infra": "Default", "acq": "Growth", "budget": "Fin"}


def test_alerts_evaluate_after_startup_refresh_and_orphans_warn(tmp_path, caplog):
    from datetime import UTC, datetime

    from dashsmith.alerting.files import FileStateStore
    from dashsmith.alerting.lifecycle import FIRING, InstanceState
    from tests.conftest import write_alert

    folder = write_dashboard(
        tmp_path / "dashboards", queries={"rows": "SELECT 1 AS x"}, alerts={"high": {"notify": ["local", "broken"]}}
    )
    write_alert(
        folder, "high", 'INPUTS = ["rows"]\n\ndef check(rows):\n    return [{"key": "x", "summary": "x is high"}]\n'
    )
    since = datetime(2026, 12, 1, tzinfo=UTC)
    FileStateStore(tmp_path / "cache").save(("demo", "removed", "AWS"), InstanceState(state=FIRING, firing_since=since))
    notifiers = {"local": {"type": "log"}, "broken": {"type": "slack"}}
    fake = FakeSource({"SELECT 1 AS x": [{"x": 1}]})
    with caplog.at_level(logging.INFO, logger="dashsmith"), make_client(tmp_path, fake, notifiers=notifiers) as c:
        wait_loaded(c)
        states = c.app.state.engine.states
        for _ in range(100):
            if states.load(("demo", "high", "x")):
                break
            time.sleep(0.05)
        assert states.load(("demo", "high", "x")).refs.keys() == {"local"}
        assert states.load_pending(("demo", "high", "x")) is None
    assert (
        "alert state demo/removed has open episodes (AWS) but no such alert is configured; it is ignored"
        in caplog.messages
    )
    assert any("notifier broken could not be built" in m for m in caplog.messages)
    assert any("[FIRING] High — x" in m for m in caplog.messages)


def test_a_failed_start_closes_the_stores_and_sources(tmp_path, monkeypatch):
    import dashsmith.app
    from dashsmith.stores.duckdb import DuckDBStore

    write_dashboard(tmp_path / "dashboards")
    closed = []
    real_close = DuckDBStore.close
    monkeypatch.setattr(DuckDBStore, "close", lambda self: (closed.append("store"), real_close(self)))

    def broken_engine(*args, **kwargs):
        raise RuntimeError("engine setup failed")

    monkeypatch.setattr(dashsmith.app, "AlertEngine", broken_engine)
    fake = FakeSource()
    fake.close = lambda: closed.append("source")
    with pytest.raises(RuntimeError, match="engine setup failed"), make_client(tmp_path, fake):
        pass
    assert sorted(closed) == ["source", "store"]


def views_dashboard(tmp_path):
    folder = write_dashboard(
        tmp_path / "dashboards",
        queries={"small": "SELECT 1 AS x", "big": "SELECT 2 AS x"},
        datasets={"big": {"serve": "query"}},
        filters={
            "state": {"type": "select", "multiple": True, "options": {"view": "states"}},
            "when": {"type": "date-range"},
        },
    )
    (folder / "views").mkdir()
    for name in ("trend", "states", "unused"):
        (folder / "views" / f"{name}.sql").write_text("SELECT 1")
    (folder / "index.html").write_text("<script>dash.view('trend'); dash.data('small'); dash.view(\"trend\")</script>")


def test_manifest_has_views_and_filters_but_no_query_datasets(tmp_path):
    views_dashboard(tmp_path)
    with make_client(tmp_path, FakeSource()) as c:
        html = c.get("/d/demo/").text
    manifest = json.loads(re.search(r'<script[^>]*id="dash-manifest"[^>]*>(.*?)</script>', html, re.S).group(1))
    assert manifest["datasets"] == ["small"]
    assert manifest["views"] == ["trend"]
    assert manifest["filters"] == [
        {"name": "state", "type": "select", "multiple": True},
        {"name": "when", "type": "date-range", "multiple": False},
    ]


def test_query_dataset_endpoint_is_404(tmp_path):
    views_dashboard(tmp_path)
    with make_client(tmp_path, FakeSource()) as c:
        assert c.get("/api/dashboards/demo/datasets/big").status_code == 404
        assert c.get("/api/dashboards/demo/datasets/small").status_code == 200


def test_a_store_outage_leaves_the_pages_up(client, caplog):
    drain(client.app.state.refresher)

    def down(slug, dataset):
        raise StoreError("store 'local' unreachable")

    client.app.state.stores.stores["local"].meta = down
    client.app.state.stores.stores["local"].read = down
    home = client.get("/")
    listed = client.get("/api/dashboards")
    state = client.get("/api/dashboards/demo")
    assert home.status_code == listed.status_code == state.status_code == 200
    dataset = state.json()["datasets"][0]
    assert dataset["name"] == "rows" and dataset["rows"] is None and dataset["refreshed_at"] is None
    assert dataset["error"] == "the store could not be read"
    assert listed.json()[0]["datasets"][0] == dataset
    rows = client.get("/api/dashboards/demo/datasets/rows")
    assert rows.status_code == 200 and rows.json()["status"] == "error"
    assert rows.json()["error"] == "the store could not be read"
    assert "store 'local' unreachable" in caplog.text
