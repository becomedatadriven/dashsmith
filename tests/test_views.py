import dataclasses
import re
import threading
import time
from contextlib import contextmanager

import pytest

from dashsmith.config import AuthConfig
from dashsmith.sources import QueryError
from dashsmith.views import ViewRunner
from tests.conftest import FakeSource, write_dashboard, write_space
from tests.test_app import drain, make_client

ROWS = [
    {"state": "N", "year": 2026, "amount": 10},
    {"state": "N", "year": 2026, "amount": 20},
    {"state": "N", "year": 2025, "amount": 5},
    {"state": "S", "year": 2026, "amount": 7},
    {"state": "C", "year": 2026, "amount": 1},
]
FILTERS = {
    "state": {"type": "select", "multiple": True, "options": {"view": "states"}},
    "year": {"type": "select", "value": "int", "values": [2025, 2026], "default": 2026},
    "supplier": {"type": "text"},
    "period": {"type": "date-range", "default": "last_12_months"},
}
VIEWS = {
    "by_state": "SELECT state, sum(amount) AS total FROM big\n"
    "WHERE state IN :state AND year = :year GROUP BY state ORDER BY state",
    "states": "SELECT DISTINCT state FROM big ORDER BY state",
    "by_row": "SELECT * FROM big ORDER BY amount",
    "slow": "SELECT count(*) AS n FROM range(10000000000)",
    "slower": "SELECT sum(hash(range)) AS n FROM range(100000000000)",
}


def explorer(tmp_path, views=None, space=None, sql=None):
    folder = write_dashboard(
        tmp_path / "dashboards",
        "explorer",
        queries={"big": "SELECT big"},
        space=space,
        datasets={"big": {"serve": "query"}},
        filters=FILTERS,
        views=views or {},
    )
    (folder / "views").mkdir()
    for name, text in (sql or VIEWS).items():
        (folder / "views" / f"{name}.sql").write_text(text)
    return folder


@contextmanager
def explorer_client(tmp_path, views=None, sql=None, **settings):
    explorer(tmp_path, views, sql=sql)
    with make_client(tmp_path, FakeSource({"SELECT big": ROWS}), **settings) as c:
        yield c


def spy_run_view(client, view="by_state"):
    """Wraps the store's run_view; the list holds one entry per execution of `view`."""
    store = client.app.state.stores.stores["local"]
    original = store.run_view
    calls = []

    def run_view(sql, params, **kwargs):
        if kwargs["label"].endswith(f"view:{view}"):
            calls.append(sql)
        return original(sql, params, **kwargs)

    store.run_view = run_view
    return calls


def test_view_returns_filtered_rows(tmp_path):
    with explorer_client(tmp_path) as c:
        drain(c.app.state.refresher)
        body = c.get("/api/dashboards/explorer/views/by_state?state=N&year=2026").json()
    assert body["status"] == "ok" and body["truncated"] is False
    assert body["rows"] == [{"state": "N", "total": 30}]
    assert list(body) == ["name", "status", "rows", "truncated", "max_rows", "error"]
    assert (body["name"], body["max_rows"], body["error"]) == ("by_state", 50_000, None)


def test_unset_multi_select_means_everything(tmp_path):
    with explorer_client(tmp_path) as c:
        drain(c.app.state.refresher)
        body = c.get("/api/dashboards/explorer/views/by_state?year=2026").json()
    assert body["rows"] == [{"state": "C", "total": 1}, {"state": "N", "total": 30}, {"state": "S", "total": 7}]


def test_row_cap_marks_truncated(tmp_path):
    with explorer_client(tmp_path, views={"by_row": {"max_rows": 2}}) as c:
        drain(c.app.state.refresher)
        body = c.get("/api/dashboards/explorer/views/by_row").json()
    assert body["truncated"] is True and body["max_rows"] == 2
    assert body["rows"] == [{"state": "C", "year": 2026, "amount": 1}, {"state": "N", "year": 2025, "amount": 5}]


def test_cache_serves_repeat_until_the_data_version_changes(tmp_path):
    with explorer_client(tmp_path) as c:
        drain(c.app.state.refresher)
        calls = spy_run_view(c)
        for _ in range(3):
            c.get("/api/dashboards/explorer/views/by_state?state=N")
        assert len(calls) == 1
        c.post("/api/dashboards/explorer/refresh")
        drain(c.app.state.refresher)
        c.get("/api/dashboards/explorer/views/by_state?state=N")
        assert len(calls) == 2


def test_concurrent_identical_requests_share_one_execution(tmp_path):
    with explorer_client(tmp_path) as c:
        drain(c.app.state.refresher)
        runner: ViewRunner = c.app.state.views
        dashboard = c.app.state.dashboards["explorer"]
        values = runner.resolve(dashboard, [("state", "N")], None)
        store = c.app.state.stores.stores["local"]
        original = store.run_view
        calls = []

        def slow_run_view(sql, params, **kwargs):
            calls.append(kwargs["label"])
            time.sleep(0.2)
            return original(sql, params, **kwargs)

        store.run_view = slow_run_view
        results = []
        threads = [
            threading.Thread(target=lambda: results.append(runner.run_sync(dashboard, "by_state", values, None)))
            for _ in range(8)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    assert calls == ["explorer/view:by_state"]
    assert len(results) == 8 and all(r.rows == [{"state": "N", "total": 30}] for r in results)


def test_view_timeout_is_an_error_not_a_hang(tmp_path):
    with explorer_client(tmp_path, views={"slow": {"timeout": 0.2}}) as c:
        drain(c.app.state.refresher)
        started = time.monotonic()
        body = c.get("/api/dashboards/explorer/views/slow").json()
    assert time.monotonic() - started < 5
    assert body["status"] == "error" and body["error"] == "view timed out after 0.2 s"
    assert body["rows"] == []


def test_refresh_is_not_blocked_by_a_slow_view(tmp_path):
    with explorer_client(tmp_path, views={"slower": {"timeout": 2.5}}, view_workers=2) as c:
        refresher = c.app.state.refresher
        drain(refresher)
        bodies = []
        slow = [
            threading.Thread(
                target=lambda s=s: bodies.append(c.get(f"/api/dashboards/explorer/views/slower?supplier={s}").json())
            )
            for s in ("a", "b")
        ]
        for t in slow:
            t.start()
        time.sleep(0.3)
        started = time.monotonic()
        refresher.run_dataset(c.app.state.dashboards["explorer"], "big")
        elapsed = time.monotonic() - started
        for t in slow:
            t.join()
    assert elapsed < 2
    assert [b["status"] for b in bodies] == ["error", "error"]


@pytest.mark.parametrize(
    "qs",
    [
        "state=Z",
        "year=x",
        "year=1&year=2",
        "state=" + "&state=".join(["N"] * 5000),
        "supplier=" + "x" * 10000,
        "period=garbage",
        "unknown=1",
    ],
)
def test_tampered_filter_values_fall_back_and_never_fail(tmp_path, qs):
    with explorer_client(tmp_path) as c:
        drain(c.app.state.refresher)
        response = c.get(f"/api/dashboards/explorer/views/by_state?{qs}")
    assert response.status_code == 200 and response.json()["status"] == "ok"


def test_view_in_a_refused_space_is_404(tmp_path):
    root = tmp_path / "dashboards"
    write_space(root, "fin", title="Finance")
    explorer(tmp_path, space="fin")
    (tmp_path / "access.yml").write_text("spaces:\n  fin: [fiona@acme.com]\n")
    auth = AuthConfig(mode="proxy", email_header="X-Email")
    with make_client(tmp_path, FakeSource({"SELECT big": ROWS}), auth=auth) as c:
        drain(c.app.state.refresher)
        for path in ("views/by_state", "views/nope", "filters"):
            refused = c.get(f"/api/dashboards/explorer/{path}", headers={"X-Email": "x@acme.com"})
            assert refused.status_code == 404, path
            assert refused.json() == {"detail": "no dashboard named explorer"}
        allowed = c.get("/api/dashboards/explorer/views/by_state", headers={"X-Email": "fiona@acme.com"})
        assert allowed.status_code == 200 and allowed.json()["status"] == "ok"


def test_unknown_view_is_404(tmp_path):
    with explorer_client(tmp_path) as c:
        assert c.get("/api/dashboards/explorer/views/nope").status_code == 404


def test_view_endpoint_has_no_sql_parameter(tmp_path):
    with explorer_client(tmp_path) as c:
        drain(c.app.state.refresher)
        plain = c.get("/api/dashboards/explorer/views/by_state").json()
        tampered = c.get(
            "/api/dashboards/explorer/views/by_state",
            params={"sql": "DROP TABLE explorer__big", "table": "explorer__big"},
        ).json()
        again = c.get("/api/dashboards/explorer/views/by_row").json()
    assert tampered == plain and plain["status"] == "ok"
    assert len(again["rows"]) == len(ROWS)


def test_filters_endpoint_gives_values_and_options(tmp_path):
    with explorer_client(tmp_path) as c:
        drain(c.app.state.refresher)
        body = c.get("/api/dashboards/explorer/filters?state=N&state=Q&period=2026-01-01..2026-02-01").json()
    by_name = {f["name"]: f for f in body}
    assert list(by_name) == ["state", "year", "supplier", "period"]
    assert by_name["state"]["value"] == ["N"]
    assert [o["value"] for o in by_name["state"]["options"]] == ["C", "N", "S"]
    assert by_name["year"]["value"] == "2026"
    assert [o["value"] for o in by_name["year"]["options"]] == ["2025", "2026"]
    assert by_name["supplier"]["options"] is None
    assert by_name["period"]["value"] == "2026-01-01..2026-02-01"


def test_options_view_type_comes_from_its_result_column(tmp_path):
    sql = {**VIEWS, "states": "SELECT DISTINCT year FROM big WHERE year < 0"}
    with explorer_client(tmp_path, sql=sql) as c:
        drain(c.app.state.refresher)
        dashboard = c.app.state.dashboards["explorer"]
        options = c.app.state.views.options(dashboard, "state", {}, None)
    assert options == [] and options.value_type == "int"


def test_a_failing_options_view_leaves_the_filter_unset(tmp_path):
    sql = {**VIEWS, "states": "SELECT nope FROM big"}
    with explorer_client(tmp_path, sql=sql) as c:
        drain(c.app.state.refresher)
        body = c.get("/api/dashboards/explorer/views/by_state?state=N").json()
        filters = c.get("/api/dashboards/explorer/filters?state=N").json()
    assert body["status"] == "ok" and len(body["rows"]) == 3
    assert filters[0]["options"] is None and filters[0]["value"] == []


def test_view_over_a_dataset_not_loaded_is_an_error(tmp_path):
    explorer(tmp_path)
    with make_client(tmp_path, FakeSource({"SELECT big": QueryError("down")})) as c:
        drain(c.app.state.refresher)
        body = c.get("/api/dashboards/explorer/views/by_row").json()
    assert body["status"] == "error" and body["error"] == "dataset big has not loaded yet"


def test_view_before_the_first_load_is_pending_then_answers(tmp_path):
    explorer(tmp_path)
    release = threading.Event()

    def first_load():
        release.wait(5)
        yield ROWS

    with make_client(tmp_path, FakeSource(batches={"SELECT big": first_load})) as c:
        body = c.get("/api/dashboards/explorer/views/by_row").json()
        filters = c.get("/api/dashboards/explorer/filters").json()
        release.set()
        drain(c.app.state.refresher)
        after = c.get("/api/dashboards/explorer/views/by_row").json()
    assert body["status"] == "pending" and body["rows"] == []
    assert body["error"] == "dataset big has not loaded yet"
    assert filters[0]["options"] is None
    assert after["status"] == "ok" and len(after["rows"]) == len(ROWS)


@pytest.mark.parametrize("name", ["order", "user"])
def test_a_dataset_named_with_a_reserved_word_runs_its_views(tmp_path, name):
    folder = write_dashboard(
        tmp_path / "dashboards",
        "explorer",
        queries={name: "SELECT big"},
        datasets={name: {"serve": "query"}},
    )
    (folder / "views").mkdir()
    (folder / "views" / "quoted.sql").write_text(f'SELECT count(*) AS n FROM "{name}"')
    (folder / "views" / "upper.sql").write_text(f'SELECT count(*) AS n FROM "{name}" AS o WHERE o.amount > 1')
    with make_client(tmp_path, FakeSource({"SELECT big": ROWS})) as c:
        drain(c.app.state.refresher)
        quoted = c.get("/api/dashboards/explorer/views/quoted").json()
        upper = c.get("/api/dashboards/explorer/views/upper").json()
    assert quoted["status"] == "ok" and quoted["rows"] == [{"n": 5}], quoted
    assert upper["status"] == "ok" and upper["rows"] == [{"n": 4}], upper


def test_view_over_an_empty_dataset_returns_no_rows(tmp_path):
    explorer(tmp_path)
    with make_client(tmp_path, FakeSource({"SELECT big": []})) as c:
        drain(c.app.state.refresher)
        calls = spy_run_view(c, "by_row")
        body = c.get("/api/dashboards/explorer/views/by_row").json()
    assert body["status"] == "ok" and body["rows"] == [] and calls == []


def test_a_view_with_two_statements_is_refused(tmp_path):
    sql = {**VIEWS, "by_row": "SELECT 1; DROP TABLE big"}
    with explorer_client(tmp_path, sql=sql) as c:
        drain(c.app.state.refresher)
        body = c.get("/api/dashboards/explorer/views/by_row").json()
        rows = c.get("/api/dashboards/explorer/views/by_state").json()["rows"]
    assert body["status"] == "error" and "more than one statement" in body["error"]
    assert rows


def test_view_transform_reshapes_rows(tmp_path):
    folder = explorer(tmp_path)
    (folder / "views" / "by_state.py").write_text(
        "def build(rows, params):\n    return [{'n': len(rows), 'year': params['year']}]\n"
    )
    with make_client(tmp_path, FakeSource({"SELECT big": ROWS})) as c:
        drain(c.app.state.refresher)
        body = c.get("/api/dashboards/explorer/views/by_state").json()
    assert body["rows"] == [{"n": 3, "year": 2026}]


def test_today_is_read_in_the_dashboard_timezone(tmp_path):
    explorer(tmp_path)
    with make_client(tmp_path, FakeSource({"SELECT big": ROWS})) as c:
        dashboard = c.app.state.dashboards["explorer"]
        runner = c.app.state.views
        east = runner.today(dataclasses.replace(dashboard, timezone="Pacific/Kiritimati"))
        west = runner.today(dataclasses.replace(dashboard, timezone="Pacific/Pago_Pago"))
    assert (east - west).days in (1, 2)


def test_close_answers_the_views_still_queued(tmp_path):
    with explorer_client(tmp_path, views={"slower": {"timeout": 1}}, view_workers=1) as c:
        drain(c.app.state.refresher)
        runner: ViewRunner = c.app.state.views
        dashboard = c.app.state.dashboards["explorer"]
        first, queued = (
            runner._start_view(dashboard, "slower", runner.resolve(dashboard, [("supplier", s)], None), None, False)
            for s in ("a", "b")
        )
        threading.Thread(target=runner.close).start()
        assert queued.result(timeout=0.5).result.error == "the app is stopping"
        assert first.result(timeout=5).result.error == "view timed out after 1 s"


def test_refresh_worker_is_not_blocked_by_views_waiting_for_options(tmp_path):
    with explorer_client(tmp_path, views={"slower": {"timeout": 4}}, view_workers=1) as c:
        drain(c.app.state.refresher)
        runner: ViewRunner = c.app.state.views
        store = c.app.state.stores
        threads = [threading.Thread(target=lambda: c.get("/api/dashboards/explorer/views/slower"))]
        threads[0].start()
        time.sleep(0.3)
        # Every options view now misses the cache and queues behind the slow view.
        runner._cache.clear()
        runner._cached_rows = 0
        threads += [
            threading.Thread(target=lambda i=i: c.get(f"/api/dashboards/explorer/filters?supplier={i}"))
            for i in range(60)
        ]
        for t in threads[1:]:
            t.start()
        time.sleep(0.3)
        version = store.meta("explorer", "big").version
        started = time.monotonic()
        c.post("/api/dashboards/explorer/refresh")
        while store.meta("explorer", "big").version == version and time.monotonic() - started < 10:
            time.sleep(0.02)
        elapsed = time.monotonic() - started
        for t in threads:
            t.join()
    assert elapsed < 2


def test_a_failing_view_answers_no_engine_text_and_logs_it(tmp_path, caplog):
    sql = {**VIEWS, "bad": "SELECT CAST(state AS INTEGER) AS n FROM big"}
    with explorer_client(tmp_path, sql=sql) as c:
        drain(c.app.state.refresher)
        with caplog.at_level("ERROR", logger="dashsmith.views"):
            body = c.get("/api/dashboards/explorer/views/bad").json()
    assert body["status"] == "error"
    error_id = re.fullmatch(r"view bad failed \(error ([0-9a-f]{8})\)", body["error"]).group(1)
    logged = [r.getMessage() for r in caplog.records if error_id in r.getMessage()]
    assert logged and "explorer/view:bad" in logged[0] and "Conversion" in logged[0]
    assert "big" not in body["error"] and "'N'" not in body["error"]


def test_a_failing_transform_answers_no_exception_text(tmp_path):
    folder = explorer(tmp_path)
    (folder / "views" / "by_state.py").write_text("def build(rows, params):\n    raise ValueError(rows[0]['state'])\n")
    with make_client(tmp_path, FakeSource({"SELECT big": ROWS})) as c:
        drain(c.app.state.refresher)
        body = c.get("/api/dashboards/explorer/views/by_state").json()
    assert re.fullmatch(r"view by_state failed \(error [0-9a-f]{8}\)", body["error"])


def test_shutdown_waits_for_a_refresh_in_progress(tmp_path, caplog):
    from dashsmith.stores.duckdb import DuckDBStore

    folder = write_dashboard(tmp_path / "dashboards", "slow", queries={"rows": "SELECT 1 AS x"})
    marker = tmp_path / "building"
    (folder / "transforms").mkdir()
    (folder / "transforms" / "t.py").write_text(
        "import pathlib, time\n"
        "INPUTS = ['rows']\n"
        "def build(rows):\n"
        f"    pathlib.Path({str(marker)!r}).touch()\n"
        "    time.sleep(0.5)\n"
        "    return [{'n': len(rows)}]\n"
    )
    with caplog.at_level("ERROR"), make_client(tmp_path, FakeSource({"SELECT 1 AS x": [{"x": 1}]})):
        for _ in range(100):
            if marker.exists():
                break
            time.sleep(0.02)
        assert marker.exists()
    assert [r.getMessage() for r in caplog.records if r.levelname == "ERROR"] == []
    store = DuckDBStore.open(tmp_path / "cache" / "dashsmith.duckdb")
    try:
        meta = store.meta("slow", "t")
        assert meta.error is None and store.rows("slow", "t") == [{"n": 1}]
    finally:
        store.close()
