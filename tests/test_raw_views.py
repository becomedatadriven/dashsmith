import threading
from contextlib import contextmanager

import httpx
import pytest

from dashsmith.access import Access
from dashsmith.config import AuthConfig, Settings
from dashsmith.sources import QueryError
from dashsmith.sql.dialects import ClickHouseDialect
from dashsmith.stores.base import ViewRows
from dashsmith.validate import validate
from dashsmith.views import ViewRunner
from tests.conftest import FakeSource, clickhouse, load, make_stores, write_dashboard
from tests.test_app import drain, make_client

ACCESS = """\
admins: [boss@example.com]
row_filters:
  route:
    datasets: [deliveries]
    values:
      ana@example.com: [NORTE]
    unmatched: {unmatched}
"""
PROXY = AuthConfig(mode="proxy", email_header="X-Email")
REFUSED = "this view is not available to accounts with row access rules"


class RawSource(FakeSource):
    """A fake warehouse that runs raw-row views: each answers one row naming the bound unit."""

    dialect = ClickHouseDialect()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.views: list[tuple[str, dict, str]] = []
        self.rows_per_view = 1

    def run_view(self, sql, params, *, max_rows, timeout_s, label):
        self.views.append((sql, params, label))
        return ViewRows([{"unit": params.get("param_unit")}] * self.rows_per_view, False)


def explorer(tmp_path, max_per_minute=None, access=None):
    lots = {"source": "warehouse"}
    if max_per_minute is not None:
        lots["max_per_minute"] = max_per_minute
    folder = write_dashboard(
        tmp_path / "dashboards",
        "explorer",
        queries={"deliveries": "SELECT deliveries"},
        datasets={"deliveries": {"serve": "query"}},
        filters={"unit": {"type": "text"}},
        views={"lots": lots},
    )
    (folder / "index.html").write_text("<script>dash.view('lots')</script>")
    (folder / "views").mkdir()
    (folder / "views" / "lots.sql").write_text("SELECT lot FROM lots WHERE unit = :unit")
    if access is not None:
        (tmp_path / "access.yml").write_text(access)
    return folder


@contextmanager
def raw_client(tmp_path, access=None, **kw):
    explorer(tmp_path, access=access, **kw)
    fake = RawSource({"SELECT deliveries": [{"route": "NORTE", "amount": 1}]})
    with make_client(tmp_path, fake, **({"auth": PROXY} if access else {})) as c:
        drain(c.app.state.refresher)
        yield c


def lots(client, email=None, unit="U1"):
    headers = {"X-Email": email} if email else {}
    return client.get(f"/api/dashboards/explorer/views/lots?unit={unit}", headers=headers).json()


def test_raw_view_binds_parameters_and_labels_the_query():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, text='{"lot":"L1"}\n')

    ch = clickhouse(handler)
    rows = ch.run_view(
        "SELECT lot FROM d WHERE unit = {unit:Nullable(String)}",
        {"param_unit": "U'1"},
        max_rows=10,
        timeout_s=5,
        label="explorer/view:lots",
    )
    assert rows.rows == [{"lot": "L1"}]
    params = seen[0].url.params
    assert params["readonly"] == "1" and params["param_unit"] == "U'1"
    assert params["log_comment"] == "dashsmith:explorer/view:lots"
    assert params["max_execution_time"] == "5"
    assert params["max_result_rows"] == "11" and params["result_overflow_mode"] == "break"
    assert "U'1" not in seen[0].content.decode()


def test_raw_view_runs_on_the_source_with_the_filter_bound(tmp_path):
    with raw_client(tmp_path) as c:
        body = lots(c, unit="U'1")
        sql, params, label = c.fake.views[0]
    assert body["status"] == "ok" and body["rows"] == [{"unit": "U'1"}]
    assert sql == "SELECT lot FROM lots WHERE unit = {unit:Nullable(String)}"
    assert params == {"param_unit": "U'1"}
    assert label == "explorer/view:lots"


def test_raw_view_is_refused_for_row_filtered_people(tmp_path):
    with raw_client(tmp_path, access=ACCESS.format(unmatched="all")) as c:
        body = lots(c, "ana@example.com")
        assert (body["status"], body["error"], body["rows"]) == ("error", REFUSED, [])
        assert c.fake.views == []
    with raw_client(tmp_path / "deny", access=ACCESS.format(unmatched="deny")) as c:
        # unmatched: deny covers everyone not listed.
        assert lots(c, "someone@example.com")["error"] == REFUSED
        assert c.fake.views == []


def test_raw_view_refusal_is_not_served_from_the_cache(tmp_path):
    with raw_client(tmp_path, access=ACCESS.format(unmatched="all")) as c:
        assert lots(c, "boss@example.com")["status"] == "ok"
        assert lots(c, "ana@example.com")["error"] == REFUSED


def test_raw_view_serves_admins_and_unfiltered_people(tmp_path):
    with raw_client(tmp_path, access=ACCESS.format(unmatched="all")) as c:
        assert lots(c, "boss@example.com", unit="A")["rows"] == [{"unit": "A"}]
        assert lots(c, "someone@example.com", unit="B")["rows"] == [{"unit": "B"}]
    with raw_client(tmp_path / "open") as c:
        # auth mode none: no identity, no row filter.
        assert lots(c, unit="C")["rows"] == [{"unit": "C"}]


def test_raw_view_rate_limit_and_cache_hits_are_free(tmp_path):
    with raw_client(tmp_path, max_per_minute=2) as c:
        assert lots(c, unit="A")["status"] == "ok"
        assert lots(c, unit="B")["status"] == "ok"
        body = lots(c, unit="C")
        assert (body["status"], body["error"]) == (
            "error",
            "view lots runs at most 2 times a minute; try again shortly",
        )
        assert lots(c, unit="A")["rows"] == [{"unit": "A"}]
        assert len(c.fake.views) == 2


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def direct_runner(tmp_path, max_per_minute=2, cache_rows=1000):
    explorer(tmp_path, max_per_minute=max_per_minute)
    dashboard = load(tmp_path / "dashboards" / "explorer")
    fake = RawSource()
    clock = Clock()
    runner = ViewRunner(
        make_stores(tmp_path),
        {"warehouse": fake},
        Access(),
        workers=1,
        cache_entries=16,
        cache_rows=cache_rows,
        max_rows=100,
        timeout_s=5,
        clock=clock,
    )
    return runner, dashboard, fake, clock


def run(runner, dashboard, unit):
    return runner.run_sync(dashboard, "lots", runner.resolve(dashboard, [("unit", unit)], None), None)


def test_raw_view_limit_counts_per_view_across_people_and_refills(tmp_path):
    runner, dashboard, fake, clock = direct_runner(tmp_path)
    try:
        assert run(runner, dashboard, "A").error is None
        assert run(runner, dashboard, "B").error is None
        assert run(runner, dashboard, "C").error is not None
        clock.now += 30
        assert run(runner, dashboard, "C").error is None
        assert run(runner, dashboard, "D").error is not None
    finally:
        runner.close()
    assert [p["param_unit"] for _, p, _ in fake.views] == ["A", "B", "C"]


def test_raw_view_cache_entries_expire_after_a_minute(tmp_path):
    runner, dashboard, fake, clock = direct_runner(tmp_path, max_per_minute=100)
    try:
        run(runner, dashboard, "A")
        clock.now += 59
        run(runner, dashboard, "A")
        assert len(fake.views) == 1
        clock.now += 2
        run(runner, dashboard, "A")
        assert len(fake.views) == 2
    finally:
        runner.close()


def test_raw_view_failure_answers_an_error_id(tmp_path):
    runner, dashboard, fake, _ = direct_runner(tmp_path)

    def failing(*args, **kwargs):
        raise QueryError("Code: 60. Table secret_lots does not exist, value 'U1'")

    fake.run_view = failing
    try:
        result = run(runner, dashboard, "U1")
    finally:
        runner.close()
    assert result.error.startswith("view lots failed (error ")
    assert "secret_lots" not in result.error and "U1" not in result.error


def test_postgres_raw_view_is_read_only_and_capped(postgres):
    rows = postgres.run_view(
        "SELECT n, %(unit)s AS unit FROM generate_series(1, 10) AS n",
        {"unit": "U'1"},
        max_rows=3,
        timeout_s=5,
        label="explorer/view:lots",
    )
    assert rows.rows == [{"n": 1, "unit": "U'1"}, {"n": 2, "unit": "U'1"}, {"n": 3, "unit": "U'1"}]
    assert rows.truncated is True
    name = postgres.run_view(
        "SELECT current_setting('application_name') AS a, '100%%' AS p", {}, max_rows=5, timeout_s=5, label="x/view:y"
    )
    assert name.rows == [{"a": "dashsmith:x/view:y", "p": "100%"}]
    with pytest.raises(QueryError, match="read-only"):
        postgres.run_view("CREATE TABLE raw_view_probe (x int)", {}, max_rows=5, timeout_s=5, label="x/view:y")
    with pytest.raises(QueryError, match="statement timeout"):
        postgres.run_view("SELECT pg_sleep(5)", {}, max_rows=5, timeout_s=0.2, label="x/view:y")


def test_postgres_raw_view_runs_while_a_refresh_holds_the_source(postgres):
    stream = postgres.stream("SELECT n FROM generate_series(1, 3) AS n", "explorer/deliveries", batch_rows=1)
    assert next(stream) == [{"n": 1}]
    done = []
    worker = threading.Thread(
        target=lambda: done.append(
            postgres.run_view("SELECT 1 AS one", {}, max_rows=5, timeout_s=5, label="explorer/view:lots").rows
        ),
        daemon=True,
    )
    worker.start()
    worker.join(10)
    assert done == [[{"one": 1}]]
    assert [batch for batch in stream] == [[{"n": 2}], [{"n": 3}]]


def raw_project(tmp_path, view_sql="SELECT lot FROM lots WHERE unit = :unit", source="bq") -> Settings:
    folder = write_dashboard(
        tmp_path / "dashboards",
        "explorer",
        queries={"deliveries": "SELECT deliveries"},
        datasets={"deliveries": {"serve": "query"}},
        filters={"unit": {"type": "text"}},
        views={"lots": {"source": source}},
    )
    (folder / "index.html").write_text("<div></div>")
    (folder / "views").mkdir()
    (folder / "views" / "lots.sql").write_text(view_sql)
    return Settings(
        root=tmp_path,
        dashboards_dir=tmp_path / "dashboards",
        cache_dir=tmp_path / "cache",
        default_source="warehouse",
        sources={"warehouse": {"type": "clickhouse", "host": "ch.example.com"}, "bq": {"type": "bigquery"}},
    )


def test_bigquery_raw_view_is_a_validate_error(tmp_path, capsys):
    assert validate(raw_project(tmp_path), []) == 1
    assert "explorer: view lots: source bq (bigquery) does not run views" in capsys.readouterr().err


def test_clickhouse_raw_view_passes_validate(tmp_path, capsys):
    assert validate(raw_project(tmp_path, source="warehouse"), []) == 0, capsys.readouterr().err


def test_raw_view_on_an_unknown_source_is_a_validate_error(tmp_path, capsys):
    assert validate(raw_project(tmp_path, source="nowhere"), []) == 1
    assert "explorer: view lots runs on source 'nowhere', which dashsmith.yml does not define" in (
        capsys.readouterr().err
    )


def test_raw_view_reading_a_dataset_is_a_validate_error(tmp_path, capsys):
    settings = raw_project(tmp_path, view_sql="SELECT * FROM deliveries WHERE unit = :unit", source="warehouse")
    assert validate(settings, []) == 1
    err = capsys.readouterr().err
    assert "explorer: view lots runs on source warehouse and reads dataset deliveries" in err


def test_raw_view_with_two_statements_is_a_validate_error(tmp_path, capsys):
    settings = raw_project(tmp_path, view_sql="SELECT 1; SELECT 2", source="warehouse")
    assert validate(settings, []) == 1
    assert "explorer: view lots holds more than one statement" in capsys.readouterr().err


def cached_units(runner) -> list[str]:
    return [outcome.result.rows[0]["unit"] for outcome, _ in runner._cache.values()]


def test_view_cache_holds_at_most_cache_rows_rows(tmp_path):
    runner, dashboard, fake, _ = direct_runner(tmp_path, max_per_minute=100, cache_rows=3)
    try:
        for unit in "ABC":
            run(runner, dashboard, unit)
        assert cached_units(runner) == ["A", "B", "C"]
        fake.rows_per_view = 2
        run(runner, dashboard, "D")
        assert cached_units(runner) == ["C", "D"]
        assert runner._cached_rows == 3
    finally:
        runner.close()


def test_a_result_larger_than_the_cache_is_not_cached(tmp_path):
    runner, dashboard, fake, _ = direct_runner(tmp_path, max_per_minute=100, cache_rows=3)
    try:
        run(runner, dashboard, "A")
        fake.rows_per_view = 4
        assert len(run(runner, dashboard, "B").rows) == 4
        assert cached_units(runner) == ["A"]
        run(runner, dashboard, "B")
        assert len(fake.views) == 3
    finally:
        runner.close()


def test_expired_raw_results_leave_the_cache_on_the_next_insert(tmp_path):
    runner, dashboard, fake, clock = direct_runner(tmp_path, max_per_minute=100)
    try:
        run(runner, dashboard, "A")
        run(runner, dashboard, "B")
        clock.now += 61
        run(runner, dashboard, "C")
        assert cached_units(runner) == ["C"]
        assert runner._cached_rows == 1
    finally:
        runner.close()


def test_expired_raw_results_leave_the_cache_on_access(tmp_path):
    runner, dashboard, fake, clock = direct_runner(tmp_path, max_per_minute=100)
    try:
        run(runner, dashboard, "A")
        run(runner, dashboard, "B")
        clock.now += 30
        run(runner, dashboard, "C")
        clock.now += 31
        run(runner, dashboard, "C")
        assert cached_units(runner) == ["C"]
    finally:
        runner.close()
