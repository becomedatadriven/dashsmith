import json

import pytest

from dashsmith.access import AccessError
from dashsmith.config import AuthConfig, Settings
from dashsmith.export import export, normalise_base
from dashsmith.sources import QueryError
from tests.conftest import FakeSource, held_by_another_process, write_alert, write_dashboard, write_space


def settings_for(tmp_path, **overrides) -> Settings:
    return Settings(
        root=tmp_path,
        dashboards_dir=tmp_path / "dashboards",
        cache_dir=tmp_path / "cache",
        default_source="warehouse",
        **overrides,
    )


def run(tmp_path, fake, base="/", **overrides) -> tuple[int, object]:
    out = tmp_path / "site"
    code = export(settings_for(tmp_path, **overrides), out, base, lambda: {"warehouse": fake})
    return code, out


def test_normalise_base():
    assert normalise_base("") == "/"
    assert normalise_base("/") == "/"
    assert normalise_base("dashsmith") == "/dashsmith/"
    assert normalise_base("/a/b/") == "/a/b/"


def test_writes_pages_datasets_and_assets(tmp_path):
    write_dashboard(tmp_path / "dashboards", queries={"rows": "SELECT 1 AS x"})
    code, out = run(tmp_path, FakeSource({"SELECT 1 AS x": [{"x": 1}]}))
    assert code == 0
    assert (out / "index.html").is_file()
    assert (out / "d" / "demo" / "index.html").is_file()
    assert (out / "static" / "dash.js").is_file()
    assert (out / ".nojekyll").is_file()
    dataset = json.loads((out / "api" / "dashboards" / "demo" / "datasets" / "rows.json").read_text())
    assert dataset["status"] == "ok" and dataset["rows"] == [{"x": 1}]
    state = json.loads((out / "api" / "dashboards" / "demo.json").read_text())
    assert [d["name"] for d in state["datasets"]] == ["rows"]


def test_links_start_with_the_base_and_pages_are_marked_static(tmp_path):
    write_dashboard(tmp_path / "dashboards")
    _, out = run(tmp_path, FakeSource(), base="dashsmith")
    home = (out / "index.html").read_text()
    page = (out / "d" / "demo" / "index.html").read_text()
    for html in (home, page):
        assert 'data-base="/dashsmith/"' in html and "data-static" in html
        assert 'src="/dashsmith/static/dash.css' in html or 'href="/dashsmith/static/dash.css' in html
        assert 'href="/d/' not in html and 'href="/static/' not in html
    assert 'href="/dashsmith/d/demo/"' in home
    assert 'id="dash-refresh"' not in page


def test_runs_outdated_datasets_and_reuses_fresh_ones(tmp_path):
    write_dashboard(tmp_path / "dashboards")
    fake = FakeSource()
    run(tmp_path, fake)
    assert len(fake.calls) == 1
    run(tmp_path, fake)
    assert len(fake.calls) == 1


def test_leaves_out_restricted_spaces(tmp_path, capsys):
    root = tmp_path / "dashboards"
    write_space(root, "fin", title="Finance")
    write_dashboard(root, "budget", space="fin")
    write_dashboard(root, "open")
    (tmp_path / "access.yml").write_text("spaces:\n  fin: [cfo@acme.com]\n")
    fake = FakeSource()
    code, out = run(tmp_path, fake)
    assert code == 0
    assert not (out / "d" / "budget").exists()
    assert "budget" not in (out / "index.html").read_text()
    assert (out / "d" / "open" / "index.html").is_file()
    assert all(label.startswith("open/") for _, label in fake.calls)
    assert "left out budget" in capsys.readouterr().out


def test_a_failed_dataset_fails_the_export(tmp_path, capsys):
    write_dashboard(tmp_path / "dashboards", queries={"rows": "SELECT broken"})
    code, out = run(tmp_path, FakeSource({"SELECT broken": QueryError("syntax error")}))
    assert code == 1
    assert (out / "d" / "demo" / "index.html").is_file()
    assert "demo/rows: syntax error" in capsys.readouterr().err


def test_alerts_are_not_evaluated_and_auth_is_ignored(tmp_path):
    folder = write_dashboard(tmp_path / "dashboards", alerts={"always": {"notify": ["nowhere"]}})
    write_alert(
        folder,
        "always",
        """
        INPUTS = ["rows"]

        def check(rows):
            raise AssertionError("alerts do not run in an export")
        """,
    )
    code, out = run(tmp_path, FakeSource(), auth=AuthConfig(mode="proxy"))
    assert code == 0
    assert "bell" not in (out / "d" / "demo" / "index.html").read_text()
    assert not list((tmp_path / "cache").rglob("*alert*"))


def test_cli_export(tmp_path, monkeypatch):
    from dashsmith.cli import main

    (tmp_path / "dashsmith.yml").write_text(
        "default_source: warehouse\nsources:\n  warehouse: {type: clickhouse, host: localhost}\n"
    )
    write_dashboard(tmp_path / "dashboards")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("dashsmith.export.build_sources", lambda *a, **k: {"warehouse": FakeSource(name="warehouse")})
    assert main(["export", "site", "--base", "/demo/"]) == 0
    assert 'data-base="/demo/"' in (tmp_path / "site" / "index.html").read_text()


def test_export_while_the_store_is_in_use_fails_cleanly(tmp_path, monkeypatch, capsys):
    from dashsmith.cli import main

    write_dashboard(tmp_path / "dashboards")
    (tmp_path / "dashsmith.yml").write_text("sources:\n  warehouse: {type: clickhouse, host: ch.example.com}\n")
    path = tmp_path / ".cache" / "dashsmith.duckdb"
    path.parent.mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DASHSMITH_CONFIG", raising=False)
    monkeypatch.delenv("DASHSMITH_CACHE_DIR", raising=False)
    with held_by_another_process(path):
        assert main(["export", "site"]) == 2
    err = capsys.readouterr().err
    assert err.startswith("dashsmith: ") and "in use" in err
    assert "Traceback" not in err
    assert not (tmp_path / "site").exists()


def test_export_leaves_out_dashboards_with_views_or_filters(tmp_path, capsys):
    roots = tmp_path / "dashboards"
    write_dashboard(roots, "plain")
    explorer = write_dashboard(roots, "explorer")
    (explorer / "views").mkdir()
    (explorer / "views" / "trend.sql").write_text("SELECT 1")
    write_dashboard(roots, "pick", filters={"q": {"type": "text"}})
    code, out = run(tmp_path, FakeSource())
    text = capsys.readouterr().out
    assert code == 0
    assert "left out explorer: it uses views or filters, which a static host cannot run" in text
    assert "left out pick: it uses views or filters, which a static host cannot run" in text
    assert (out / "d" / "plain" / "index.html").is_file()
    assert not (out / "d" / "explorer").exists() and not (out / "d" / "pick").exists()
    assert "exported 1 dashboards" in text


def test_export_skips_query_datasets(tmp_path):
    roots = tmp_path / "dashboards"
    write_dashboard(
        roots, "plain", queries={"small": "SELECT 1", "big": "SELECT 2"}, datasets={"big": {"serve": "query"}}
    )
    code, out = run(tmp_path, FakeSource())
    assert code == 0
    assert (out / "api" / "dashboards" / "plain" / "datasets" / "small.json").is_file()
    assert not (out / "api" / "dashboards" / "plain" / "datasets" / "big.json").exists()


ROW_FILTERED = "row_filters:\n  route:\n    datasets: [deliveries]\n    values:\n      ana@example.com: [NORTE]\n"


def test_exports_a_project_with_row_filters_leaving_out_their_dashboards(tmp_path, capsys):
    root = tmp_path / "dashboards"
    write_dashboard(root, "open")
    write_dashboard(
        root, "explorer", queries={"deliveries": "SELECT deliveries"}, datasets={"deliveries": {"serve": "query"}}
    )
    (tmp_path / "access.yml").write_text(ROW_FILTERED)
    fake = FakeSource()
    code, out = run(tmp_path, fake, auth=AuthConfig(mode="proxy", email_header="X-Email"))
    assert code == 0
    assert (out / "d" / "open" / "index.html").is_file()
    assert not (out / "d" / "explorer").exists()
    assert "explorer" not in (out / "index.html").read_text()
    assert "left out explorer: row_filters in access.yml cover its dataset deliveries" in capsys.readouterr().out
    assert all(label.startswith("open/") for _, label in fake.calls)


def test_export_refuses_a_row_filter_on_a_browser_dataset(tmp_path):
    root = tmp_path / "dashboards"
    write_dashboard(root, "open")
    write_dashboard(root, "explorer", queries={"deliveries": "SELECT deliveries"})
    (tmp_path / "access.yml").write_text(ROW_FILTERED)
    with pytest.raises(AccessError, match="lists deliveries, which is serve: browser"):
        run(tmp_path, FakeSource(), auth=AuthConfig(mode="proxy", email_header="X-Email"))
