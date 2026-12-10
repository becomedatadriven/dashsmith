"""Row filters rest on a CTE named after a dataset hiding any table of that name. Every store proves it holds, and a
view that names a stored table (which no CTE hides) is refused."""

import dataclasses

import pytest

from dashsmith import validate as validate_module
from dashsmith.config import Settings
from dashsmith.sql.compose import compose, direct_tables, qualified_tables
from dashsmith.stores import base as store_base
from dashsmith.stores.base import DOCS_TABLE, META_TABLE
from dashsmith.stores.duckdb import DuckDBStore, quote
from dashsmith.validate import validate
from tests.conftest import FakeSource, held_by_another_process, write_dashboard
from tests.test_app import drain, make_client
from tests.test_row_access import PROXY
from tests.test_row_access import project as row_project
from tests.test_store_clickhouse import ch_store  # noqa: F401 - fixture
from tests.test_store_clickhouse import tables as ch_tables
from tests.test_store_postgres import pg_store  # noqa: F401 - fixture
from tests.test_store_postgres import tables as pg_tables
from tests.test_stores import fake_entry_point


def duckdb_tables(store: DuckDBStore) -> list[str]:
    return sorted(r[0] for r in store.connection().execute("SELECT table_name FROM duckdb_tables()").fetchall())


def test_duckdb_shadowing_holds(tmp_path):
    store = DuckDBStore.open(tmp_path / "s.duckdb")
    assert store.check_shadowing() is None
    assert duckdb_tables(store) == [META_TABLE]
    assert store.connection().execute(f"SELECT count(*) FROM {META_TABLE}").fetchone() == (0,)
    store.close()


def test_duckdb_shadowing_probe_leaves_the_file_alone(tmp_path):
    path = tmp_path / "s.duckdb"
    DuckDBStore.open(path).close()
    with held_by_another_process(path):
        assert DuckDBStore.open(None, name="local").check_shadowing() is None


def test_the_probe_reports_a_store_where_the_name_reaches_the_table(monkeypatch):
    def misnamed(sql, shadows, dialect, types=None):
        return compose(sql, [dataclasses.replace(s, name="elsewhere") for s in shadows], dialect, types)

    monkeypatch.setattr(store_base, "compose", misnamed)
    reason = DuckDBStore.open(None).check_shadowing()
    assert reason is not None and "counted 2 rows, not 1" in reason


def test_clickhouse_shadowing_holds(ch_store):  # noqa: F811
    assert ch_store.check_shadowing() is None
    assert ch_tables(ch_store) == [META_TABLE]
    assert ch_store.run_admin(f"SELECT count() FROM {META_TABLE} FINAL").strip() == "0"


def test_clickhouse_probes_a_with_list_mixing_expressions_and_ctes(ch_store):  # noqa: F811
    views = ch_store.shadowing_probes("t")
    assert "WITH (SELECT 1) AS one SELECT count(*) AS n FROM t WHERE x >= one" in views
    assert "WITH (SELECT count(*) FROM t) AS c SELECT c AS n" in views


def test_postgres_shadowing_holds(pg_store):  # noqa: F811
    assert pg_store.check_shadowing() is None
    assert pg_tables(pg_store) == [META_TABLE]
    assert pg_store.run_admin(f"SELECT count(*) FROM {META_TABLE}") == [(0,)]


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM demo__deliveries",
        'SELECT * FROM "demo__deliveries"',
        "SELECT * FROM main.demo__deliveries",
        "SELECT * FROM Demo__Deliveries",
    ],
    ids=["plain", "quoted", "schema-qualified", "mixed-case"],
)
def test_view_naming_the_stored_table_is_refused(tmp_path, capsys, sql):
    fake = stored_table_project(tmp_path, sql)
    assert validate(project_settings(tmp_path), []) == 1
    message = "view x names the stored table demo__deliveries; use the dataset name deliveries"
    assert f"demo: {message}" in capsys.readouterr().err
    with make_client(tmp_path, fake) as c:
        drain(c.app.state.refresher)
        body = c.get("/api/dashboards/demo/views/x").json()
    assert body["status"] == "error"
    assert body["error"] == message


def test_view_naming_the_meta_table_is_refused(tmp_path, capsys):
    fake = stored_table_project(tmp_path, f"SELECT * FROM {META_TABLE}")
    assert validate(project_settings(tmp_path), []) == 1
    message = f"view x names the metadata table {META_TABLE}; views read datasets by their names"
    assert f"demo: {message}" in capsys.readouterr().err
    with make_client(tmp_path, fake) as c:
        drain(c.app.state.refresher)
        body = c.get("/api/dashboards/demo/views/x").json()
    assert body["status"] == "error"
    assert body["error"] == message


@pytest.mark.parametrize(
    "sql",
    [
        f"SELECT * FROM {DOCS_TABLE}",
        f'SELECT * FROM "{DOCS_TABLE}"',
        f"SELECT * FROM main.{DOCS_TABLE}",
        f"WITH d AS (SELECT 1) SELECT * FROM d, {DOCS_TABLE}",
    ],
    ids=["plain", "quoted", "schema-qualified", "after-a-cte"],
)
def test_view_naming_the_docs_table_is_refused(tmp_path, capsys, sql):
    fake = stored_table_project(tmp_path, sql)
    assert validate(project_settings(tmp_path), []) == 1
    message = f"view x names the dashsmith table {DOCS_TABLE}; views read datasets by their names"
    assert f"demo: {message}" in capsys.readouterr().err
    with make_client(tmp_path, fake) as c:
        drain(c.app.state.refresher)
        body = c.get("/api/dashboards/demo/views/x").json()
    assert body["status"] == "error"
    assert body["error"] == message


def test_view_naming_another_dashboards_stored_table_is_refused(tmp_path, capsys):
    stored_table_project(tmp_path, "SELECT * FROM deliveries")
    write_dashboard(
        tmp_path / "dashboards", "other", queries={"rows": "SELECT 1"}, datasets={"rows": {"serve": "query"}}
    )
    folder = tmp_path / "dashboards" / "other"
    (folder / "index.html").write_text("<div></div>")
    (folder / "views").mkdir()
    (folder / "views" / "peek.sql").write_text("SELECT * FROM demo__deliveries")
    assert validate(project_settings(tmp_path), []) == 1
    err = capsys.readouterr().err
    assert "other: view peek names the stored table demo__deliveries; use the dataset name deliveries" in err


def test_a_dataset_named_like_a_stored_table_is_read_by_its_name(tmp_path, capsys):
    folder = write_dashboard(
        tmp_path / "dashboards",
        "demo",
        queries={"deliveries": "SELECT deliveries", "demo__deliveries": "SELECT copy"},
        datasets={"deliveries": {"serve": "query"}, "demo__deliveries": {"serve": "query"}},
    )
    (folder / "index.html").write_text("<div></div>")
    (folder / "views").mkdir()
    (folder / "views" / "x.sql").write_text("SELECT * FROM demo__deliveries")
    assert validate(project_settings(tmp_path), []) == 0, capsys.readouterr().err


def test_view_naming_a_staging_table_is_refused(tmp_path, capsys):
    fake = stored_table_project(tmp_path, "SELECT * FROM demo__deliveries__staging")
    assert validate(project_settings(tmp_path), []) == 1
    message = "view x names the stored table demo__deliveries__staging; use the dataset name deliveries"
    assert f"demo: {message}" in capsys.readouterr().err
    with make_client(tmp_path, fake) as c:
        drain(c.app.state.refresher)
        body = c.get("/api/dashboards/demo/views/x").json()
    assert body["status"] == "error"
    assert body["error"] == message


@pytest.mark.parametrize(
    "table",
    ["_dashsmith_staging_0123456789_abcdef01", "`_DASHSMITH_STAGING_x`", "cache._dashsmith_staging_x"],
)
def test_view_naming_a_per_write_staging_table_is_refused(tmp_path, capsys, table):
    fake = stored_table_project(tmp_path, f"SELECT * FROM {table}")
    assert validate(project_settings(tmp_path), []) == 1
    assert "view x names a staging table" in capsys.readouterr().err
    with make_client(tmp_path, fake) as c:
        drain(c.app.state.refresher)
        body = c.get("/api/dashboards/demo/views/x").json()
    assert body["status"] == "error" and "names a staging table" in body["error"]


def two_dashboards_sharing_a_name(tmp_path, sql: str) -> FakeSource:
    """Dashboard demo with a dataset named other__secret and view x reading `sql`; dashboard other with a dataset
    secret, whose stored table is other__secret."""
    folder = write_dashboard(
        tmp_path / "dashboards",
        "demo",
        queries={"other__secret": "SELECT mine"},
        datasets={"other__secret": {"serve": "query"}},
    )
    (folder / "index.html").write_text("<div></div>")
    (folder / "views").mkdir()
    (folder / "views" / "x.sql").write_text(sql)
    folder = write_dashboard(
        tmp_path / "dashboards", "other", queries={"secret": "SELECT secret"}, datasets={"secret": {"serve": "query"}}
    )
    (folder / "index.html").write_text("<div></div>")
    return FakeSource({"SELECT mine": [{"x": 1}], "SELECT secret": [{"x": 1}, {"x": 2}]})


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT count(*) AS n FROM main.other__secret",
        'SELECT count(*) AS n FROM "main" . "other__secret"',
        "SELECT count(*) AS n FROM query_table('other__secret')",
        "SELECT count(*) AS n, '\\' -- ' FROM main.other__secret",
    ],
    ids=["qualified", "quoted-qualified", "in-a-string", "after-a-clickhouse-escape"],
)
def test_a_dataset_named_like_another_stored_table_is_refused_unless_unqualified(tmp_path, capsys, sql):
    fake = two_dashboards_sharing_a_name(tmp_path, sql)
    assert validate(project_settings(tmp_path), []) == 1
    message = "view x names the stored table other__secret; use the dataset name secret"
    assert f"demo: {message}" in capsys.readouterr().err
    with make_client(tmp_path, fake) as c:
        drain(c.app.state.refresher)
        body = c.get("/api/dashboards/demo/views/x").json()
    assert body["status"] == "error"
    assert body["error"] == message


def test_a_dataset_named_like_another_stored_table_reads_its_own_rows(tmp_path, capsys):
    fake = two_dashboards_sharing_a_name(tmp_path, "SELECT count(*) AS n FROM other__secret -- main.x")
    assert validate(project_settings(tmp_path), []) == 0, capsys.readouterr().err
    with make_client(tmp_path, fake) as c:
        drain(c.app.state.refresher)
        body = c.get("/api/dashboards/demo/views/x").json()
    assert body["status"] == "ok" and body["rows"] == [{"n": 1}]


def test_qualified_tables_reads_clickhouse_escapes_and_standard_comments():
    names = {"other__secret"}
    # ClickHouse reads \\' as an escaped quote, so the string runs to the second quote and the FROM is code.
    assert qualified_tables("SELECT '\\' -- ' FROM main.other__secret", names) == ["other__secret"]
    assert qualified_tables('SELECT "\\" -- " FROM main.other__secret', names) == ["other__secret"]
    # Standard SQL reads '\\' as a whole string, so the FROM is code there.
    assert qualified_tables("SELECT '\\', 'x' FROM main.other__secret", names) == ["other__secret"]
    assert qualified_tables("SELECT * FROM other__secret -- main.other__secret", names) == []


def test_direct_tables_matches_every_spelling_of_a_name():
    tables = {"demo__deliveries", "demo__d"}
    assert direct_tables("SELECT * FROM `demo__deliveries`", tables) == ["demo__deliveries"]
    assert direct_tables('SELECT * FROM cache."DEMO__D" JOIN demo__deliveries', tables) == [
        "demo__d",
        "demo__deliveries",
    ]
    assert direct_tables("SELECT * FROM demo__deliveries_x, x_demo__d", tables) == []


class NoShadowStore(DuckDBStore):
    """An in-memory DuckDB store, registered by a plugin, whose CTEs do not hide tables."""

    type = "noshadow"

    @classmethod
    def from_config(cls, name, options, *, root, cache_dir):
        return cls.open(None, name=name)

    def check_shadowing(self):
        return "no CTEs"

    def drop(self, slug, dataset):
        cur = self.connection()
        cur.execute(f"DROP TABLE IF EXISTS {quote(store_base.table_name(slug, dataset))}")
        cur.execute(f"DELETE FROM {META_TABLE} WHERE slug = ? AND dataset = ?", [slug, dataset])


def test_row_filters_on_a_store_without_shadowing_is_a_validate_error(tmp_path, monkeypatch, capsys):
    fake = row_project(tmp_path)
    fake_entry_point(monkeypatch, NoShadowStore)
    monkeypatch.setattr(validate_module, "build_sources", lambda config, strict: {"warehouse": fake})
    settings = Settings(
        root=tmp_path,
        dashboards_dir=tmp_path / "dashboards",
        cache_dir=tmp_path / "cache",
        default_source="warehouse",
        sources={"warehouse": {"type": "fake"}},
        stores={"wh": {"type": "noshadow"}},
        default_store="wh",
        auth=PROXY,
    )
    assert validate(settings, [], run=True) == 1
    assert "row_filters are unsupported on store wh: no CTEs" in capsys.readouterr().err


class NoShadowNoDropStore(DuckDBStore):
    """An in-memory DuckDB store, registered by a plugin, that cannot drop datasets and whose CTEs do not hide
    tables."""

    type = "noshadow"

    @classmethod
    def from_config(cls, name, options, *, root, cache_dir):
        return cls.open(None, name=name)

    def check_shadowing(self):
        return "no CTEs"


def test_row_filters_on_a_store_without_drop_or_shadowing_is_a_validate_error(tmp_path, monkeypatch, capsys):
    fake = row_project(tmp_path)
    fake_entry_point(monkeypatch, NoShadowNoDropStore)
    monkeypatch.setattr(validate_module, "build_sources", lambda config, strict: {"warehouse": fake})
    settings = Settings(
        root=tmp_path,
        dashboards_dir=tmp_path / "dashboards",
        cache_dir=tmp_path / "cache",
        default_source="warehouse",
        sources={"warehouse": {"type": "fake"}},
        stores={"wh": {"type": "noshadow"}},
        default_store="wh",
        auth=PROXY,
    )
    assert validate(settings, [], run=True) == 1
    assert "row_filters are unsupported on store wh: no CTEs" in capsys.readouterr().err


def test_row_filters_on_a_store_with_shadowing_pass_validate_run(tmp_path, monkeypatch, capsys):
    fake = row_project(tmp_path)
    monkeypatch.setattr(validate_module, "build_sources", lambda config, strict: {"warehouse": fake})
    settings = Settings(
        root=tmp_path,
        dashboards_dir=tmp_path / "dashboards",
        cache_dir=tmp_path / "cache",
        default_source="warehouse",
        sources={"warehouse": {"type": "fake"}},
        auth=PROXY,
    )
    assert validate(settings, [], run=True) == 0, capsys.readouterr()


def stored_table_project(tmp_path, sql: str) -> FakeSource:
    """Dashboard demo over dataset `deliveries`, with view x reading `sql`."""
    folder = write_dashboard(
        tmp_path / "dashboards",
        "demo",
        queries={"deliveries": "SELECT deliveries"},
        datasets={"deliveries": {"serve": "query"}},
    )
    (folder / "index.html").write_text("<div></div>")
    (folder / "views").mkdir()
    (folder / "views" / "x.sql").write_text(sql)
    return FakeSource({"SELECT deliveries": [{"route": "NORTE"}]})


def project_settings(tmp_path) -> Settings:
    return Settings(
        root=tmp_path,
        dashboards_dir=tmp_path / "dashboards",
        cache_dir=tmp_path / "cache",
        default_source="warehouse",
        sources={"warehouse": {"type": "fake"}},
    )


@pytest.mark.parametrize("error", [ValueError("bad value"), validate_module.ParamError("bad param")])
def test_a_probe_failing_with_any_error_is_the_reason(monkeypatch, error):
    def failing(*args, **kwargs):
        raise error

    monkeypatch.setattr(store_base, "compose", failing)
    reason = DuckDBStore.open(None).check_shadowing()
    assert reason is not None and str(error) in reason


class FailingProbeStore(NoShadowNoDropStore):
    """A plugin store whose shadowing check raises an error that is not a StoreError."""

    def check_shadowing(self):
        raise ValueError("probe exploded")


def test_validate_reports_a_shadowing_check_that_raises(tmp_path, monkeypatch, capsys):
    fake = row_project(tmp_path)
    fake_entry_point(monkeypatch, FailingProbeStore)
    monkeypatch.setattr(validate_module, "build_sources", lambda config, strict: {"warehouse": fake})
    settings = Settings(
        root=tmp_path,
        dashboards_dir=tmp_path / "dashboards",
        cache_dir=tmp_path / "cache",
        default_source="warehouse",
        sources={"warehouse": {"type": "fake"}},
        stores={"wh": {"type": "noshadow"}},
        default_store="wh",
        auth=PROXY,
    )
    assert validate(settings, [], run=True) == 1
    assert "row_filters are unsupported on store wh: ValueError: probe exploded" in capsys.readouterr().err
