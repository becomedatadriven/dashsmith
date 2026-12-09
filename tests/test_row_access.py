from contextlib import contextmanager

import pytest

from dashsmith.access import AccessError
from dashsmith.config import AuthConfig, Settings
from dashsmith.stores.duckdb import DuckDBStore
from dashsmith.validate import validate
from tests.conftest import FakeSource, write_dashboard
from tests.test_app import drain, make_client

ACCESS = """\
admins: [boss@example.com]
groups: {north-team: [ana@example.com, "@north.example.com"]}
row_filters:
  route:
    datasets: [deliveries]
    values:
      north-team: [NORTE]
      ana@example.com: [NORTE, CENTRO]
      nobody@example.com: []
    unmatched: deny
"""
ROWS = [
    {"route": "NORTE", "kind": "a", "amount": 1},
    {"route": "CENTRO", "kind": "a", "amount": 2},
    {"route": "SUR", "kind": "a", "amount": 3},
]
FILTERS = {"route": {"type": "select", "multiple": True, "options": {"view": "route_options"}}}
VIEWS = {
    "routes": "SELECT route FROM deliveries WHERE route IN :route ORDER BY route",
    "route_options": "SELECT DISTINCT route FROM deliveries ORDER BY route",
    "every_row": "SELECT * FROM deliveries",
    "self_join": "SELECT a.route FROM deliveries a JOIN deliveries b ON a.route = b.route",
    "own_cte": "WITH d AS (SELECT * FROM deliveries) SELECT route FROM d",
    "counted": "SELECT route, count(*) AS n FROM deliveries GROUP BY route",
}
PROXY = AuthConfig(mode="proxy", email_header="X-Email")


def project(tmp_path, access=ACCESS, rows=ROWS, datasets=None, stops=None, views=None):
    """The explorer dashboard over `deliveries` (and `stops` when its rows are given), with access.yml."""
    queries = {"deliveries": "SELECT deliveries"}
    results = {"SELECT deliveries": rows}
    if stops is not None:
        queries["stops"] = "SELECT stops"
        results["SELECT stops"] = stops
    folder = write_dashboard(
        tmp_path / "dashboards",
        "explorer",
        queries=queries,
        datasets=datasets or {name: {"serve": "query"} for name in queries},
        filters=FILTERS,
    )
    (folder / "index.html").write_text("<div></div>")
    (folder / "views").mkdir()
    for name, text in {**VIEWS, **(views or {})}.items():
        (folder / "views" / f"{name}.sql").write_text(text)
    if access is not None:
        (tmp_path / "access.yml").write_text(access)
    return FakeSource(results)


@contextmanager
def row_client(tmp_path, access=ACCESS, rows=ROWS, **kw):
    fake = project(tmp_path, access, rows, **kw)
    with make_client(tmp_path, fake, auth=PROXY) as c:
        yield c


def routes_of(client, email, view="routes", query=""):
    body = client.get(f"/api/dashboards/explorer/views/{view}{query}", headers={"X-Email": email}).json()
    assert body["status"] == "ok", body
    return sorted(r["route"] for r in body["rows"])


@pytest.mark.parametrize(
    ("email", "routes"),
    [
        ("ana@example.com", ["CENTRO", "NORTE"]),  # group ∪ own email
        ("x@north.example.com", ["NORTE"]),
        ("boss@example.com", ["CENTRO", "NORTE", "SUR"]),
        ("stranger@example.com", []),  # unmatched: deny
        ("nobody@example.com", []),  # listed with no values: no rows, never all
    ],
)
def test_view_rows_follow_row_access(tmp_path, email, routes):
    with row_client(tmp_path) as c:
        drain(c.app.state.refresher)
        rows = c.get("/api/dashboards/explorer/views/routes", headers={"X-Email": email}).json()["rows"]
    assert sorted(r["route"] for r in rows) == routes


def test_url_and_view_choice_cannot_widen_rows(tmp_path):
    queries = ["", "?route=SUR", "?route=SUR&route=NORTE", "?__row_route=SUR", "?__row_route=SUR&route=SUR"]
    with row_client(tmp_path) as c:
        drain(c.app.state.refresher)
        for view in VIEWS:
            for query in queries:
                assert routes_of(c, "stranger@example.com", view, query) == [], (view, query)
                assert routes_of(c, "nobody@example.com", view, query) == [], (view, query)
                assert set(routes_of(c, "x@north.example.com", view, query)) == {"NORTE"}, (view, query)
                assert "SUR" not in routes_of(c, "ana@example.com", view, query), (view, query)


def test_options_are_row_filtered(tmp_path):
    with row_client(tmp_path) as c:
        drain(c.app.state.refresher)
        ana = {"X-Email": "ana@example.com"}
        filters = c.get("/api/dashboards/explorer/filters?route=SUR&route=NORTE", headers=ana).json()
        nobody = c.get("/api/dashboards/explorer/filters", headers={"X-Email": "nobody@example.com"}).json()
        boss = c.get("/api/dashboards/explorer/filters", headers={"X-Email": "boss@example.com"}).json()
    assert [o["value"] for o in filters[0]["options"]] == ["CENTRO", "NORTE"]
    # A value outside the person's options is dropped.
    assert filters[0]["value"] == ["NORTE"]
    assert nobody[0]["options"] == []
    assert [o["value"] for o in boss[0]["options"]] == ["CENTRO", "NORTE", "SUR"]


def test_cache_is_per_row_scope(tmp_path):
    with row_client(tmp_path) as c:
        drain(c.app.state.refresher)
        assert routes_of(c, "ana@example.com") == ["CENTRO", "NORTE"]
        assert routes_of(c, "x@north.example.com") == ["NORTE"]
        assert routes_of(c, "stranger@example.com") == []
        assert routes_of(c, "ana@example.com") == ["CENTRO", "NORTE"]


def test_refresh_without_the_column_fails_closed(tmp_path):
    with row_client(tmp_path) as c:
        drain(c.app.state.refresher)
        c.app.state.refresher.sources["warehouse"].results["SELECT deliveries"] = [{"kind": "a", "amount": 9}]
        c.post("/api/dashboards/explorer/refresh", headers={"X-Email": "boss@example.com"})
        drain(c.app.state.refresher)
        meta = c.app.state.stores.meta("explorer", "deliveries")
        ana = routes_of(c, "ana@example.com")
    assert "has no column 'route'" in meta.error
    assert meta.row_count == 3
    assert ana == ["CENTRO", "NORTE"]


@pytest.mark.parametrize("value", [True, {"nested": 1}])
def test_row_filter_column_of_another_type_fails_the_refresh(tmp_path, value):
    rows = [{"route": value, "amount": 1}]
    with row_client(tmp_path, rows=rows) as c:
        drain(c.app.state.refresher)
        meta = c.app.state.stores.meta("explorer", "deliveries")
    assert meta.row_count is None
    assert "column 'route'" in meta.error


def test_empty_refresh_of_a_row_filtered_dataset_returns_no_rows(tmp_path):
    with row_client(tmp_path, rows=[]) as c:
        drain(c.app.state.refresher)
        meta = c.app.state.stores.meta("explorer", "deliveries")
        ana = routes_of(c, "ana@example.com", "every_row")
    assert meta.error is None and meta.row_count == 0
    assert ana == []


def test_two_row_filters_combine_with_and(tmp_path):
    access = ACCESS + "  kind:\n    datasets: [explorer/deliveries]\n    values:\n      ana@example.com: [b]\n"
    rows = [*ROWS, {"route": "NORTE", "kind": "b", "amount": 4}, {"route": "SUR", "kind": "b", "amount": 5}]
    with row_client(tmp_path, access, rows) as c:
        drain(c.app.state.refresher)
        body = c.get("/api/dashboards/explorer/views/every_row", headers={"X-Email": "ana@example.com"}).json()
        north = routes_of(c, "x@north.example.com", "every_row")
    assert [(r["route"], r["kind"]) for r in body["rows"]] == [("NORTE", "b")]
    # x@north is listed for route only; kind's unmatched: deny leaves them no rows.
    assert north == []


def test_unmatched_all_sees_every_row(tmp_path):
    access = ACCESS.replace("unmatched: deny", "unmatched: all")
    with row_client(tmp_path, access) as c:
        drain(c.app.state.refresher)
        stranger = routes_of(c, "stranger@example.com")
        ana = routes_of(c, "ana@example.com")
        nobody = routes_of(c, "nobody@example.com")
    assert stranger == ["CENTRO", "NORTE", "SUR"]
    assert ana == ["CENTRO", "NORTE"]
    assert nobody == []


def test_row_filter_values_take_the_stored_column_type(tmp_path, caplog):
    access = "row_filters:\n  zone:\n    datasets: [deliveries]\n    values:\n      ana@example.com: [2, '3', x]\n"
    rows = [{"route": r, "zone": z} for r, z in (("NORTE", 1), ("CENTRO", 2), ("SUR", 3))]
    with row_client(tmp_path, access, rows) as c:
        drain(c.app.state.refresher)
        ana = routes_of(c, "ana@example.com")
    assert ana == ["CENTRO", "SUR"]
    assert "'x'" in caplog.text and "zone" in caplog.text


def test_serve_refuses_a_row_filter_on_a_browser_dataset(tmp_path):
    # A browser dataset goes out whole, and transforms and alerts read every row of it: no row filter holds there.
    fake = project(tmp_path, datasets={"deliveries": {"serve": "browser"}})
    with pytest.raises(AccessError, match="explorer: row_filters.route lists deliveries, which is serve: browser"):
        with make_client(tmp_path, fake, auth=PROXY):
            pass


def test_serve_refuses_a_row_filter_on_a_store_without_them(tmp_path, monkeypatch):
    fake = project(tmp_path)
    monkeypatch.setattr(DuckDBStore, "supports_row_filters", False)
    with pytest.raises(AccessError, match="lists deliveries, which is in store local, which cannot filter rows"):
        with make_client(tmp_path, fake, auth=PROXY):
            pass


def test_a_view_on_a_store_without_row_filters_fails_closed(tmp_path, monkeypatch):
    with row_client(tmp_path) as c:
        drain(c.app.state.refresher)
        monkeypatch.setattr(DuckDBStore, "supports_row_filters", False)
        covered = c.get("/api/dashboards/explorer/views/every_row", headers={"X-Email": "ana@example.com"}).json()
        boss = c.get("/api/dashboards/explorer/views/every_row", headers={"X-Email": "boss@example.com"}).json()
    assert covered["status"] == "error" and covered["rows"] == []
    assert covered["error"] == "dataset deliveries is row-filtered, and store local cannot filter rows"
    assert len(boss["rows"]) == 3


def test_proxy_without_jwt_check_warns_about_row_filters(tmp_path, caplog):
    with row_client(tmp_path) as c:
        drain(c.app.state.refresher)
    assert (
        "access.yml sets row_filters, but auth.mode proxy has no Cloudflare JWT check: the email header can be forged"
        in caplog.text
    )


def settings(tmp_path, auth=PROXY):
    return Settings(
        root=tmp_path,
        dashboards_dir=tmp_path / "dashboards",
        cache_dir=tmp_path / "cache",
        default_source="warehouse",
        sources={"warehouse": {"type": "fake"}},
        auth=auth,
    )


def test_validate_refuses_row_filters_on_a_browser_dataset(tmp_path, capsys):
    project(tmp_path, datasets={"deliveries": {"serve": "browser"}})
    assert validate(settings(tmp_path), []) == 1
    assert "row_filters.route lists deliveries, which is serve: browser" in capsys.readouterr().err


def test_validate_refuses_row_filters_on_a_store_without_them(tmp_path, capsys, monkeypatch):
    project(tmp_path)
    monkeypatch.setattr(DuckDBStore, "supports_row_filters", False)
    assert validate(settings(tmp_path), []) == 1
    err = capsys.readouterr().err
    assert "row_filters.route lists deliveries" in err and "cannot filter rows" in err


def test_validate_refuses_row_filters_naming_no_dataset(tmp_path, capsys):
    project(tmp_path, access=ACCESS.replace("[deliveries]", "[deliveries, delivries]"))
    assert validate(settings(tmp_path), []) == 1
    assert "row_filters.route lists delivries, which is no dataset" in capsys.readouterr().err


def test_validate_accepts_row_filters(tmp_path, capsys):
    project(tmp_path)
    assert validate(settings(tmp_path), []) == 0, capsys.readouterr().err


def test_validate_refuses_row_filters_without_auth(tmp_path, capsys):
    project(tmp_path)
    assert validate(settings(tmp_path, auth=AuthConfig()), []) == 1
    assert "row_filters needs auth: auth.mode is none" in capsys.readouterr().err


STOPS = [{"route": "NORTE", "stop": "n1"}, {"route": "SUR", "stop": "s1"}, {"route": "CENTRO", "stop": "c1"}]
JOINED = {"joined": "SELECT d.route, s.stop FROM deliveries d JOIN stops s ON d.route = s.route"}


def test_a_view_joining_two_row_filtered_datasets_filters_both(tmp_path):
    access = ACCESS.replace("[deliveries]", "[deliveries, stops]")
    # Stops of every route, so a join that filtered only deliveries would still leak nothing: check stops alone too.
    with row_client(tmp_path, access, stops=STOPS, views={**JOINED, "stops_only": "SELECT route FROM stops"}) as c:
        drain(c.app.state.refresher)
        assert routes_of(c, "ana@example.com", "joined") == ["CENTRO", "NORTE"]
        assert routes_of(c, "x@north.example.com", "joined") == ["NORTE"]
        assert routes_of(c, "x@north.example.com", "stops_only") == ["NORTE"]
        assert routes_of(c, "stranger@example.com", "joined") == []
        assert routes_of(c, "boss@example.com", "joined") == ["CENTRO", "NORTE", "SUR"]


def test_a_row_filter_column_of_two_types_in_one_view_is_an_error(tmp_path):
    access = ACCESS.replace("[deliveries]", "[deliveries, stops]")
    stops = [{"route": 1, "stop": "n1"}]
    views = {"joined": "SELECT d.route FROM deliveries d, stops s"}
    with row_client(tmp_path, access, stops=stops, views=views) as c:
        drain(c.app.state.refresher)
        body = c.get("/api/dashboards/explorer/views/joined", headers={"X-Email": "ana@example.com"}).json()
        boss = c.get("/api/dashboards/explorer/views/joined", headers={"X-Email": "boss@example.com"}).json()
    assert body["status"] == "error" and body["rows"] == []
    assert "row filter route has different types" in body["error"]
    assert boss["status"] == "ok"


@pytest.mark.parametrize("ref", ['"Deliveries"', "DELIVERIES", '"deliveries"', "main.deliveries"])
def test_a_quoted_or_case_variant_reference_is_shadowed(tmp_path, ref):
    with row_client(tmp_path, views={"variant": f"SELECT route FROM {ref}"}) as c:
        drain(c.app.state.refresher)
        body = c.get("/api/dashboards/explorer/views/variant", headers={"X-Email": "stranger@example.com"}).json()
    # Either the shadow applies (no rows) or the view fails; it never reads the stored rows.
    assert body["rows"] == []


def test_a_service_token_entry_scopes_that_token(tmp_path):
    access = ACCESS.replace("nobody@example.com: []", "nobody@example.com: []\n      9f2c.access: [SUR]")
    with row_client(tmp_path, access) as c:
        drain(c.app.state.refresher)
        token = routes_of(c, "9f2c.access")
        other = routes_of(c, "77aa.access")
    assert token == ["SUR"]
    assert other == []


def test_data_stored_before_the_filter_existed_fails_closed(tmp_path):
    rows = [{"kind": "a", "amount": 1}, {"kind": "b", "amount": 2}]
    fake = project(tmp_path, None, rows)
    with make_client(tmp_path, fake, auth=PROXY) as c:
        drain(c.app.state.refresher)
    (tmp_path / "access.yml").write_text(ACCESS)
    with make_client(tmp_path, fake, auth=PROXY) as c:
        drain(c.app.state.refresher)
        assert c.app.state.stores.meta("explorer", "deliveries").row_count == 2
        body = c.get("/api/dashboards/explorer/views/every_row", headers={"X-Email": "ana@example.com"}).json()
        boss = c.get("/api/dashboards/explorer/views/every_row", headers={"X-Email": "boss@example.com"}).json()
    assert body["status"] == "error" and body["rows"] == []
    assert body["error"] == "dataset deliveries has no column route to filter rows by"
    assert len(boss["rows"]) == 2


@pytest.mark.parametrize("listed", ["Deliveries", "delivries", "explorer/Deliveries", "explorer/delivries"])
def test_serve_refuses_a_row_filter_naming_no_dataset(tmp_path, listed):
    fake = project(tmp_path, ACCESS.replace("[deliveries]", f"[{listed}]"))
    with pytest.raises(AccessError, match="which is no dataset|neither a dataset name"):
        with make_client(tmp_path, fake, auth=PROXY):
            pass


def test_serve_with_only_checks_the_entries_of_loaded_dashboards(tmp_path):
    fake = project(tmp_path, ACCESS.replace("[deliveries]", "[deliveries, other/stops, explorer/stopz]"))
    with pytest.raises(AccessError, match="row_filters.route lists explorer/stopz, which is no dataset"):
        with make_client(tmp_path, fake, auth=PROXY, only=frozenset({"explorer"})):
            pass


def test_validate_with_slugs_checks_entries_of_those_dashboards(tmp_path, capsys):
    project(tmp_path, ACCESS.replace("[deliveries]", "[deliveries, explorer/delivries, other/x, stopz]"))
    assert validate(settings(tmp_path), ["explorer"]) == 1
    err = capsys.readouterr().err
    assert "row_filters.route lists explorer/delivries, which is no dataset" in err
    assert "other/x" not in err and "stopz" not in err


def test_state_api_hides_count_and_error_of_a_row_filtered_dataset(tmp_path):
    with row_client(tmp_path) as c:
        drain(c.app.state.refresher)
        c.app.state.refresher.sources["warehouse"].results["SELECT deliveries"] = [{"kind": "SUR-secret"}]
        c.post("/api/dashboards/explorer/refresh", headers={"X-Email": "boss@example.com"})
        drain(c.app.state.refresher)
        states = {
            who: c.get("/api/dashboards/explorer", headers={"X-Email": who}).json()["datasets"][0]
            for who in ("ana@example.com", "boss@example.com")
        }
        listed = c.get("/api/dashboards", headers={"X-Email": "ana@example.com"}).json()[0]["datasets"][0]
    assert states["boss@example.com"]["rows"] == 3
    assert "has no column 'route'" in states["boss@example.com"]["error"]
    for state in (states["ana@example.com"], listed):
        assert state["rows"] is None
        assert state["error"] == "the last refresh failed"
