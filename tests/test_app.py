import time

import pytest
from fastapi.testclient import TestClient

from dashsmith.app import create_app, isolate_scripts, static_version
from dashsmith.config import Settings
from dashsmith.sources import QueryError
from tests.conftest import FakeSource, write_dashboard


def make_client(tmp_path, fake, **settings):
    settings = Settings(
        root=tmp_path,
        dashboards_dir=tmp_path / "dashboards",
        cache_dir=tmp_path / "cache",
        default_source="warehouse",
        scheduler=False,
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
            assert '<html lang="en" data-theme-default="light">' in page
            assert "/static/theme.js" in page
            assert "data-theme-toggle" in page
