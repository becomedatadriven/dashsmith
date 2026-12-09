import json
import os
import secrets
import time

import pytest

from dashsmith.sources import QueryError
from dashsmith.sql.compose import Shadow, compose
from dashsmith.sql.params import translate
from dashsmith.stores import StoreConfigError, available
from dashsmith.stores.base import ROW_ORDINAL, StoreError, ViewTimeoutError, table_name
from dashsmith.stores.postgres import PostgresStore, alter_type_sql, create_table_sql
from tests.test_store_values import ROWS


def replace(store, batches, slug="demo", dataset="t", **kwargs):
    return store.replace(slug, dataset, batches, attempted_at="t1", source_hash="h", started=time.monotonic(), **kwargs)


def test_postgres_is_a_built_in_store():
    assert available()["postgres"] is PostgresStore
    assert PostgresStore.requires == ("psycopg", "postgres")
    assert PostgresStore.dialect.name == "postgres"


def test_create_table_sql():
    columns = {"b": "bool", "i": "int", "f": "float", "s": "string", "d": "date", "j": "json", "n": None}
    assert create_table_sql('"cache"."demo__t__staging"', columns) == (
        f'CREATE TABLE "cache"."demo__t__staging" ("{ROW_ORDINAL}" bigint NOT NULL, "b" boolean, "i" bigint, '
        '"f" double precision, "s" text, "d" date, "j" json, "n" text)'
    )


def test_create_table_sql_escapes_percent_signs_for_bound_statements():
    assert create_table_sql('"cache"."t"', {"100%": "int"}) == (
        f'CREATE TABLE "cache"."t" ("{ROW_ORDINAL}" bigint NOT NULL, "100%%" bigint)'
    )


def test_alter_type_sql_converts_each_widening():
    table = '"cache"."t"'
    assert alter_type_sql(table, "x", "int", "float") == (
        'ALTER TABLE "cache"."t" ALTER COLUMN "x" TYPE double precision USING "x"::double precision'
    )
    assert alter_type_sql(table, "x", "date", "string") == (
        'ALTER TABLE "cache"."t" ALTER COLUMN "x" TYPE text USING to_char("x", \'YYYY-MM-DD\')'
    )
    assert alter_type_sql(table, "x", None, "int") == (
        'ALTER TABLE "cache"."t" ALTER COLUMN "x" TYPE bigint USING NULL::bigint'
    )
    assert alter_type_sql(table, "x", "string", "json") == (
        'ALTER TABLE "cache"."t" ALTER COLUMN "x" TYPE json USING to_json("x")'
    )
    assert alter_type_sql(table, "x", "float", "json") == (
        'ALTER TABLE "cache"."t" ALTER COLUMN "x" TYPE json USING CASE WHEN "x" IN '
        "('NaN'::double precision, 'Infinity'::double precision, '-Infinity'::double precision) "
        'THEN NULL ELSE to_json("x") END'
    )


def test_long_names_fit_postgres_identifiers():
    first = table_name("a" * 63, "b" * 63)
    second = table_name("a" * 63, "c" * 63)
    assert len(first.encode()) <= 63 and len((first + "__staging").encode()) <= 63
    assert first != second


def test_from_config_needs_schema_and_a_server(tmp_path):
    with pytest.raises(StoreConfigError, match="store 'pg': option 'schema' is required"):
        PostgresStore.from_config("pg", {"dsn": "postgresql://x@db/app"}, root=tmp_path, cache_dir=tmp_path)
    with pytest.raises(StoreConfigError, match="store 'pg': option 'host' is required"):
        PostgresStore.from_config("pg", {"dbname": "app", "schema": "cache"}, root=tmp_path, cache_dir=tmp_path)
    with pytest.raises(StoreConfigError, match="store 'pg': option 'statement_timeout' is not a valid int"):
        PostgresStore.from_config(
            "pg",
            {"dsn": "postgresql://x@db/app", "schema": "c", "statement_timeout": "soon"},
            root=tmp_path,
            cache_dir=tmp_path,
        )


def test_unreachable_server_is_a_store_error(tmp_path):
    with pytest.raises(StoreError, match="store 'pg' could not be opened"):
        PostgresStore.from_config(
            "pg", {"host": "127.0.0.1", "port": 1, "dbname": "app", "schema": "c"}, root=tmp_path, cache_dir=tmp_path
        )


# Integration: a Postgres server at DASHSMITH_TEST_POSTGRES_DSN, e.g. postgresql://postgres:test@localhost:5432/postgres.


@pytest.fixture
def pg_store(tmp_path):
    dsn = os.environ.get("DASHSMITH_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("DASHSMITH_TEST_POSTGRES_DSN is not set")
    import psycopg

    schema = f"dashsmith_test_{secrets.token_hex(4)}"
    admin = psycopg.connect(dsn, autocommit=True)

    def run(sql: str) -> list[tuple]:
        with admin.cursor() as cur:
            cur.execute(f"SET search_path TO {schema}")
            cur.execute(sql)
            return cur.fetchall() if cur.description else []

    admin.execute(f"CREATE SCHEMA {schema}")
    options = {"dsn": dsn, "schema": schema}
    # A name of its own, so the test can find this store's connections by application_name.
    store = PostgresStore.from_config(f"pg-{schema[-8:]}", options, root=tmp_path, cache_dir=tmp_path)
    store.run_admin = run
    store.test_options = options
    try:
        yield store
    finally:
        store.close()
        admin.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        admin.close()


def tables(store) -> list[str]:
    rows = store.run_admin("SELECT tablename FROM pg_tables WHERE schemaname = current_schema() ORDER BY tablename")
    return [name for (name,) in rows]


def test_postgres_store_round_trips_values(pg_store):
    meta = replace(pg_store, [ROWS[:1], ROWS[1:]])
    assert json.dumps(pg_store.rows("demo", "t")) == json.dumps(ROWS)
    assert list(pg_store.rows("demo", "t")[0]["obj"]) == ["z", "a"]
    types = {c.name: c.type for c in meta.columns}
    assert types == {
        "i": "int",
        "big": "int",
        "huge": "json",
        "f": "float",
        "s": "string",
        "e": "string",
        "b": "bool",
        "n": "string",
        "d": "date",
        "ts": "string",
        "nested": "json",
        "obj": "json",
    }
    assert pg_store.meta("demo", "t") == meta and meta.version == 1 and meta.row_count == 2
    entry = pg_store.read("demo", "t")
    assert entry["rows"] == ROWS and entry["refreshed_at"] == "t1"
    column_types = dict(
        pg_store.run_admin(
            "SELECT column_name, data_type FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = 'demo__t'"
        )
    )
    assert (column_types["obj"], column_types["d"], column_types[ROW_ORDINAL]) == ("json", "date", "bigint")


def test_postgres_store_widens_columns_across_batches(pg_store):
    meta = replace(
        pg_store,
        [
            [{"a": 1, "b": "x", "c": "2026-01-01", "g": 0.5, "z": None}],
            [{"a": 0.5, "b": 1, "c": "x", "g": True, "z": 3}, {}],
        ],
    )
    assert {c.name: c.type for c in meta.columns} == {"a": "float", "b": "json", "c": "string", "g": "json", "z": "int"}
    assert pg_store.rows("demo", "t") == [
        {"a": 1.0, "b": "x", "c": "2026-01-01", "g": 0.5, "z": None},
        {"a": 0.5, "b": 1, "c": "x", "g": True, "z": 3},
        {"a": None, "b": None, "c": None, "g": None, "z": None},
    ]
    assert isinstance(pg_store.rows("demo", "t")[0]["a"], float)


def test_postgres_rows_without_keys_before_the_first_key(pg_store):
    meta = replace(pg_store, [[{}, {}], [{"x": 1}]])
    assert (meta.row_count, [c.name for c in meta.columns]) == (3, ["x"])
    assert pg_store.rows("demo", "t") == [{"x": None}, {"x": None}, {"x": 1}]


def test_postgres_reader_sees_previous_rows_until_swap(pg_store):
    replace(pg_store, [[{"x": 1}]])
    seen = []

    def batches():
        yield [{"x": 2}]
        seen.append((pg_store.rows("demo", "t"), pg_store.meta("demo", "t").version))
        yield [{"x": 3}]
        seen.append((pg_store.rows("demo", "t"), pg_store.meta("demo", "t").version))

    meta = replace(pg_store, batches())
    assert seen == [([{"x": 1}], 1), ([{"x": 1}], 1)]
    assert pg_store.rows("demo", "t") == [{"x": 2}, {"x": 3}] and meta.version == 2


def test_postgres_failed_replace_keeps_previous_rows(pg_store):
    replace(pg_store, [[{"x": 1}]])

    def batches():
        yield [{"x": 2}]
        raise QueryError("canceling statement due to statement timeout")

    with pytest.raises(QueryError):
        replace(pg_store, batches())
    assert pg_store.rows("demo", "t") == [{"x": 1}] and pg_store.meta("demo", "t").version == 1
    assert tables(pg_store) == ["_dashsmith_datasets", "demo__t"]

    pg_store.record_failure("demo", "t", attempted_at="t2", error="boom")
    meta = pg_store.meta("demo", "t")
    assert (meta.error, meta.attempted_at, meta.refreshed_at, meta.version) == ("boom", "t2", "t1", 1)
    assert pg_store.rows("demo", "t") == [{"x": 1}]

    second = replace(pg_store, [[{"x": 3}, {"x": 4}]])
    assert second.version == 2 and second.error is None
    assert pg_store.rows("demo", "t") == [{"x": 3}, {"x": 4}]
    assert tables(pg_store) == ["_dashsmith_datasets", "demo__t"]


def test_postgres_write_error_is_a_store_error_and_keeps_previous_rows(pg_store):
    replace(pg_store, [[{"s": "a"}]])
    with pytest.raises(StoreError, match="dataset 'demo/t' could not be stored: .*0x00"):
        replace(pg_store, [[{"s": "nul \x00 byte"}]])
    assert pg_store.rows("demo", "t") == [{"s": "a"}] and pg_store.meta("demo", "t").version == 1
    assert tables(pg_store) == ["_dashsmith_datasets", "demo__t"]
    assert replace(pg_store, [[{"s": "b"}]]).version == 2


def test_postgres_replace_checks_row_filter_columns(pg_store):
    with pytest.raises(StoreError, match="has no column 'state'"):
        replace(pg_store, [[{"x": 1}]], required_columns=frozenset({"state"}))
    with pytest.raises(StoreError, match="stores column 'state' as json"):
        replace(pg_store, [[{"state": [1]}]], required_columns=frozenset({"state"}))
    assert pg_store.meta("demo", "t") is None and tables(pg_store) == ["_dashsmith_datasets"]


def test_postgres_dates_from_1900_to_2299_read_back_as_written(pg_store):
    rows = [{"d": "1900-01-01"}, {"d": "1950-01-01"}, {"d": "2200-06-01"}, {"d": "2299-12-31"}]
    meta = replace(pg_store, [rows])
    assert {c.name: c.type for c in meta.columns} == {"d": "date"}
    assert pg_store.rows("demo", "t") == rows


def test_postgres_empty_result_drops_the_table(pg_store):
    replace(pg_store, [[{"x": 1}]])
    meta = replace(pg_store, [[]])
    assert (meta.row_count, meta.columns, meta.version) == (0, (), 2)
    assert pg_store.rows("demo", "t") == []
    assert tables(pg_store) == ["_dashsmith_datasets"]


def test_postgres_restore_writes_meta_and_rows(pg_store):
    pg_store.write("demo", "t", {"attempted_at": "a", "refreshed_at": "a", "source_hash": "h", "rows": [{"k": "v"}]})
    assert pg_store.read("demo", "t") == {
        "refreshed_at": "a",
        "attempted_at": "a",
        "duration_ms": None,
        "source_hash": "h",
        "error": None,
        "rows": [{"k": "v"}],
    }
    assert pg_store.meta("demo", "t").version == 1


def test_postgres_names_with_percent_signs_and_quotes(pg_store):
    rows = [{'100% "sure"': 1, "it's": "a%b"}]
    replace(pg_store, [rows], slug="de%mo", dataset='q"t')
    assert pg_store.rows("de%mo", 'q"t') == rows
    pg_store.drop("de%mo", 'q"t')
    assert pg_store.meta("de%mo", 'q"t') is None


def test_postgres_drop_removes_table_and_meta(pg_store):
    replace(pg_store, [[{"x": 1}]])
    replace(pg_store, [[{"x": 1}]], dataset="other")
    pg_store.drop("demo", "t")
    assert pg_store.meta("demo", "t") is None
    assert tables(pg_store) == ["_dashsmith_datasets", "demo__other"]


def test_postgres_view_with_filters(pg_store):
    rows = [
        {"state": "N", "year": 2026, "amount": 10},
        {"state": "N", "year": 2026, "amount": 20},
        {"state": "N", "year": 2025, "amount": 5},
        {"state": "S", "year": 2026, "amount": 7},
        {"state": "C", "year": 2026, "amount": 1},
    ]
    meta = replace(pg_store, [rows], slug="explorer", dataset="big")
    dialect = pg_store.dialect
    types = {"state": ("string", True), "year": ("int", False), "__row_state": ("string", True)}
    shadow = Shadow(
        name="big",
        table=dialect.quote(pg_store.stored_table("explorer", "big")),
        columns=tuple(c.name for c in meta.columns),
        predicates=(("state", "__row_state"),),
    )

    def run(sql, values, max_rows=100):
        translated = translate(sql, types, dialect)
        composed = compose(translated.sql, [shadow], dialect, types)
        used = {name: values.get(name) for name in translated.names}
        params = dialect.bind({**used, "__row_state": values["__row_state"]}, types)
        return pg_store.run_view(composed, params, max_rows=max_rows, timeout_s=10, label="explorer/view:v")

    by_state = (
        "SELECT state, sum(amount)::bigint AS total FROM big\n"
        "WHERE state IN :state AND year = :year GROUP BY state ORDER BY state"
    )
    result = run(by_state, {"state": ["N", "S"], "year": 2026, "__row_state": ["N", "S", "C"]})
    assert result.rows == [{"state": "N", "total": 30}, {"state": "S", "total": 7}]
    assert result.types == ("string", "int") and result.truncated is False
    assert run(by_state, {"state": [], "year": 2026, "__row_state": ["C"]}).rows == [{"state": "C", "total": 1}]
    assert run(by_state, {"state": [], "year": 2026, "__row_state": []}).rows == []

    everything = run("SELECT * FROM big ORDER BY amount", {"__row_state": ["N", "S", "C"]}, max_rows=2)
    assert everything.rows == [{"state": "C", "year": 2026, "amount": 1}, {"state": "N", "year": 2025, "amount": 5}]
    assert everything.truncated is True


def test_postgres_view_filters_by_dates(pg_store):
    rows = [{"d": "1950-01-01", "n": 1}, {"d": "1970-01-01", "n": 2}, {"d": "2200-06-01", "n": 3}]
    meta = replace(pg_store, [rows], slug="explorer", dataset="days")
    dialect = pg_store.dialect
    types = {"d": ("date", False), "ds": ("date", True)}
    shadow = Shadow("days", dialect.quote(table_name("explorer", "days")), tuple(c.name for c in meta.columns), ())

    def run(sql, values):
        translated = translate(sql, types, dialect)
        composed = compose(translated.sql, [shadow], dialect, types)
        params = dialect.bind({name: values.get(name) for name in translated.names}, types)
        return pg_store.run_view(composed, params, max_rows=10, timeout_s=10, label="explorer/view:v")

    assert run("SELECT n FROM days WHERE d = :d", {"d": "2200-06-01"}).rows == [{"n": 3}]
    result = run("SELECT d, n FROM days WHERE d IN :ds ORDER BY n", {"ds": ["1950-01-01", "2200-06-01"]})
    assert [row["n"] for row in result.rows] == [1, 3]
    assert result.types == ("date", "int")


def test_postgres_view_cannot_write(pg_store):
    pg_store.run_admin("CREATE TABLE deliveries (id int)")
    pg_store.run_admin("INSERT INTO deliveries VALUES (1)")
    with pytest.raises(StoreError, match="read-only transaction"):
        pg_store.run_view("DELETE FROM deliveries", {}, max_rows=1, timeout_s=5, label="v")
    with pytest.raises(StoreError, match="multiple commands"):
        pg_store.run_view("SELECT 1; COMMIT; DELETE FROM deliveries", {}, max_rows=1, timeout_s=5, label="v")
    assert pg_store.run_admin("SELECT count(*) FROM deliveries") == [(1,)]


def test_postgres_view_times_out(pg_store):
    with pytest.raises(ViewTimeoutError, match="view timed out after 1 s"):
        pg_store.run_view("SELECT pg_sleep(5)", {}, max_rows=1, timeout_s=1, label="v")


def test_validate_run_writes_under_a_validate_slug_and_drops_it(pg_store, tmp_path, monkeypatch, capsys):
    from dashsmith import validate as validate_module
    from tests.conftest import FakeSource
    from tests.test_validate import views_project
    from tests.test_views import ROWS as VIEW_ROWS

    replace(pg_store, [[{"state": "live", "year": 1, "amount": 1}]], slug="explorer", dataset="big")
    fake = FakeSource({"SELECT big": VIEW_ROWS, "SELECT small": [{"x": 1}]})
    monkeypatch.setattr(validate_module, "build_sources", lambda config, strict: {"warehouse": fake})
    written = []
    original = PostgresStore.replace

    def spy(self, slug, dataset, batches, **kwargs):
        written.append((slug, dataset))
        return original(self, slug, dataset, batches, **kwargs)

    monkeypatch.setattr(PostgresStore, "replace", spy)
    settings = views_project(tmp_path, stores={"pg": {"type": "postgres", **pg_store.test_options}}, default_store="pg")
    assert validate_module.validate(settings, [], run=True) == 0, capsys.readouterr()
    assert "  ok   view by_state: 3 rows in " in capsys.readouterr().out
    assert sorted(written) == [("dashsmith_validate__explorer", "big"), ("dashsmith_validate__explorer", "small")]
    assert tables(pg_store) == ["_dashsmith_datasets", "explorer__big"]
    assert pg_store.run_admin("SELECT DISTINCT slug FROM _dashsmith_datasets") == [("explorer",)]
    assert pg_store.rows("explorer", "big") == [{"state": "live", "year": 1, "amount": 1}]


def test_postgres_non_finite_floats_in_json_are_null_whichever_batch_widens(pg_store):
    nan, inf = float("nan"), float("inf")
    replace(pg_store, [[{"name": "a"}, {"name": nan}]], dataset="one")
    replace(pg_store, [[{"name": "a"}], [{"name": nan}]], dataset="two")
    replace(pg_store, [[{"name": nan}], [{"name": "a"}]], dataset="three")
    for dataset in ("one", "two"):
        assert pg_store.rows("demo", dataset) == [{"name": "a"}, {"name": None}]
    assert pg_store.rows("demo", "three") == [{"name": None}, {"name": "a"}]
    replace(pg_store, [[{"j": [1, inf, {"k": -inf, "m": nan}]}]], dataset="nested")
    assert pg_store.rows("demo", "nested") == [{"j": [1, None, {"k": None, "m": None}]}]


def terminate_store_connections(store) -> None:
    """Close the store's own connections from the server side, as a restart or a pooler timeout does. They are
    found by the application_name every connection of the store carries, which names the store."""
    mine = f"FROM pg_stat_activity WHERE application_name = 'dashsmith:store/{store.name}'"
    assert store.run_admin(f"SELECT pg_terminate_backend(pid) {mine}")
    for _ in range(100):
        if not store.run_admin(f"SELECT 1 {mine}"):
            return
        time.sleep(0.02)
    raise AssertionError("the store's connections are still open")


def test_postgres_store_connections_carry_its_name(pg_store):
    pg_store.meta("demo", "t")
    name = f"dashsmith:store/{pg_store.name}"
    assert pg_store.run_admin(f"SELECT count(*) FROM pg_stat_activity WHERE application_name = '{name}'")[0][0] >= 2


def test_postgres_read_reconnects_when_every_idle_reader_is_closed(pg_store):
    replace(pg_store, [[{"x": 1}]])
    with pg_store._reader(), pg_store._reader(), pg_store._reader():
        pass
    assert len(pg_store._idle) == 3
    terminate_store_connections(pg_store)
    assert pg_store.rows("demo", "t") == [{"x": 1}]


def test_postgres_write_is_not_retried_once_commit_was_sent(pg_store):
    import psycopg

    replace(pg_store, [[{"x": 1}]])
    conn = pg_store._writer
    commit = conn.commit

    def commit_then_lose_the_connection():
        commit()
        conn.pgconn.finish()
        raise psycopg.OperationalError("server closed the connection unexpectedly")

    conn.commit = commit_then_lose_the_connection
    meta = pg_store.meta("demo", "t")
    with pytest.raises(StoreError, match="server closed the connection unexpectedly"):
        pg_store.restore("demo", "t", meta, None)
    assert pg_store.meta("demo", "t").version == 2
    assert pg_store.rows("demo", "t") == [{"x": 1}]


def test_postgres_reads_and_writes_reconnect_after_the_server_closed_the_connection(pg_store):
    replace(pg_store, [[{"x": 1}]])
    assert pg_store.rows("demo", "t") == [{"x": 1}]
    terminate_store_connections(pg_store)
    assert pg_store.rows("demo", "t") == [{"x": 1}]
    assert pg_store.meta("demo", "t").version == 1
    terminate_store_connections(pg_store)
    assert replace(pg_store, [[{"x": 2}]]).version == 2
    terminate_store_connections(pg_store)
    pg_store.record_failure("demo", "t", attempted_at="t2", error="boom")
    terminate_store_connections(pg_store)
    pg_store.drop("demo", "t")
    assert pg_store.meta("demo", "t") is None


def test_postgres_write_does_not_retry_once_the_source_has_been_read(pg_store):
    replace(pg_store, [[{"x": 1}]])
    calls = []

    def batches():
        calls.append(1)
        yield [{"x": 2}]
        terminate_store_connections(pg_store)
        yield [{"x": 3}]

    with pytest.raises(StoreError, match="could not be stored"):
        replace(pg_store, batches())
    assert calls == [1]
    assert pg_store.rows("demo", "t") == [{"x": 1}] and pg_store.meta("demo", "t").version == 1


def test_postgres_write_outlasts_idle_in_transaction_session_timeout(pg_store, tmp_path):
    from psycopg.conninfo import make_conninfo

    dsn = make_conninfo(pg_store.test_options["dsn"], options="-c idle_in_transaction_session_timeout=300")
    store = PostgresStore.from_config("slow", {**pg_store.test_options, "dsn": dsn}, root=tmp_path, cache_dir=tmp_path)

    def batches():
        yield [{"x": 1}]
        time.sleep(1)
        yield [{"x": 2}]

    try:
        assert replace(store, batches()).row_count == 2
        assert store.rows("demo", "t") == [{"x": 1}, {"x": 2}]
    finally:
        store.close()
