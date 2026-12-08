import os
import sys
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import UUID

import httpx
import pytest

from dashsmith.sources import QueryError, SourceConfigError, Unavailable, available, build_sources
from dashsmith.sources.bigquery import BigQuery, job_label, to_rows
from dashsmith.sources.clickhouse import ClickHouse, error_text
from dashsmith.sources.postgres import Postgres, to_json


def test_builtin_types():
    assert {"clickhouse", "bigquery"} <= set(available())


def test_unknown_type_names_the_installed_ones():
    with pytest.raises(SourceConfigError, match="unknown type 'snowflake'"):
        build_sources({"wh": {"type": "snowflake"}})


def test_clickhouse_options():
    ch = ClickHouse.from_config("wh", {"host": "ch.example.com", "secure": "true", "user": "dash"})
    assert ch.url == "https://ch.example.com:8443/"
    with pytest.raises(SourceConfigError, match="host"):
        ClickHouse.from_config("wh", {})


def clickhouse(handler) -> ClickHouse:
    ch = ClickHouse("wh", "http://ch:8123/", "u", "p", 60, {})
    ch._client = httpx.Client(transport=httpx.MockTransport(handler))
    return ch


def test_clickhouse_query_rows_and_label():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, text='{"x":1}\n{"x":2}\n')

    assert clickhouse(handler).query("SELECT 1", "demo/rows") == [{"x": 1}, {"x": 2}]
    assert seen[0].url.params["readonly"] == "1"
    assert seen[0].url.params["log_comment"] == "dashsmith:demo/rows"
    assert seen[0].content.decode().startswith("/* dashsmith:demo/rows */")


def test_clickhouse_readonly_user_retries_without_settings():
    seen = []

    def handler(request):
        seen.append(request)
        if "log_comment" in request.url.params:
            return httpx.Response(500, text="Code: 164. DB::Exception: Cannot modify 'log_comment'. (READONLY)")
        return httpx.Response(200, text='{"x":1}\n')

    ch = clickhouse(handler)
    assert ch.query("SELECT 1", "demo/rows") == [{"x": 1}]
    assert ch.readonly_user is True
    assert "max_execution_time" not in seen[-1].url.params


def test_clickhouse_error_after_first_rows():
    body = '{"x":1}\n{"exception": "Code: 241. MEMORY_LIMIT_EXCEEDED"}\n'
    with pytest.raises(Exception, match="MEMORY_LIMIT_EXCEEDED"):
        clickhouse(lambda r: httpx.Response(200, text=body)).query("SELECT 1", "demo/rows")


def test_error_text():
    assert error_text('{"exception": "Code: 395. smoke"}\n') == "Code: 395. smoke"
    assert error_text("Code: 516. Authentication failed\n") == "Code: 516. Authentication failed"


def test_bigquery_needs_credentials():
    with pytest.raises(SourceConfigError, match="credentials_json"):
        BigQuery.from_config("bq", {})


def test_bigquery_rows_take_their_types_from_the_schema():
    schema = {
        "fields": [
            {"name": "month", "type": "STRING"},
            {"name": "usd", "type": "FLOAT"},
            {"name": "n", "type": "INTEGER"},
            {"name": "ok", "type": "BOOLEAN"},
            {"name": "at", "type": "TIMESTAMP"},
            {"name": "tags", "type": "STRING", "mode": "REPEATED"},
            {"name": "sku", "type": "RECORD", "fields": [{"name": "id", "type": "STRING"}]},
            {"name": "gone", "type": "FLOAT"},
        ]
    }
    cells = ["2026-11", "12.5", "3", "true", "1.7963136E9", [{"v": "a"}, {"v": "b"}], {"f": [{"v": "X1"}]}, None]
    assert to_rows(schema, [{"f": [{"v": c} for c in cells]}]) == [
        {
            "month": "2026-11",
            "usd": 12.5,
            "n": 3,
            "ok": True,
            "at": "2026-12-03T16:00:00+00:00",
            "tags": ["a", "b"],
            "sku": {"id": "X1"},
            "gone": None,
        }
    ]


def test_bigquery_job_label():
    assert job_label("dashsmith:Infra-Costs/gcp_monthly") == "dashsmith_infra-costs_gcp_monthly"
    assert len(job_label("x" * 100)) == 63


def test_a_source_that_fails_to_build_is_unavailable_when_not_strict():
    config = {"wh": {"type": "clickhouse", "host": "ch"}, "bq": {"type": "bigquery", "credentials_json": ""}}
    with pytest.raises(SourceConfigError):
        build_sources(config)
    sources = build_sources(config, strict=False)
    assert isinstance(sources["wh"], ClickHouse)
    assert isinstance(sources["bq"], Unavailable)
    with pytest.raises(QueryError, match="source 'bq' is not available: .*credentials_json"):
        sources["bq"].query("SELECT 1", "demo/x")


def test_clickhouse_without_its_extra_fails_the_source_with_the_install_line(monkeypatch):
    monkeypatch.setitem(sys.modules, "httpx", None)  # `import httpx` raises ImportError
    config = {"wh": {"type": "clickhouse", "host": "ch"}}
    with pytest.raises(SourceConfigError, match=r'pip install "dashsmith\[clickhouse\]"'):
        build_sources(config)
    sources = build_sources(config, strict=False)
    assert isinstance(sources["wh"], Unavailable)
    with pytest.raises(QueryError, match=r"source 'wh' is not available: ClickHouse needs the clickhouse extra"):
        sources["wh"].query("SELECT 1", "demo/x")


def test_postgres_is_built_in():
    assert "postgres" in available()


def test_postgres_options():
    pg = Postgres.from_config("db", {"host": "db.example.com", "dbname": "app", "user": "dash", "password": "s"})
    assert pg.conninfo == ""
    assert pg.params == {
        "host": "db.example.com",
        "port": 5432,
        "dbname": "app",
        "user": "dash",
        "password": "s",
        "sslmode": "prefer",
    }
    assert pg.statement_timeout == 900
    with pytest.raises(SourceConfigError, match="'host' is required"):
        Postgres.from_config("db", {"dbname": "app"})


def test_postgres_dsn_needs_no_other_option_and_options_override_it():
    pg = Postgres.from_config("db", {"dsn": "postgresql://dash@db/app", "sslmode": "require"})
    assert pg.conninfo == "postgresql://dash@db/app"
    assert pg.params == {"sslmode": "require"}


def test_postgres_values_as_json():
    when = datetime(2026, 12, 3, 16, 0, tzinfo=UTC)
    assert to_json(Decimal("12.50")) == 12.5
    assert to_json(Decimal("NaN")) is None
    assert to_json(float("inf")) is None
    assert to_json(when) == "2026-12-03T16:00:00+00:00"
    assert to_json(date(2026, 12, 3)) == "2026-12-03"
    assert to_json(timedelta(minutes=2)) == 120.0
    assert to_json([Decimal("1"), None, [date(2026, 1, 1)]]) == [1.0, None, ["2026-01-01"]]
    assert to_json({"a": Decimal("2")}) == {"a": 2.0}
    assert to_json(UUID(int=1)) == "00000000-0000-0000-0000-000000000001"
    assert to_json(b"\x01\xff") == "01ff"


@pytest.fixture
def postgres():
    """A Postgres source on DASHSMITH_TEST_POSTGRES_DSN; the tests that use it are skipped without one."""
    dsn = os.environ.get("DASHSMITH_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("DASHSMITH_TEST_POSTGRES_DSN is not set")
    pg = Postgres.from_config("db", {"dsn": dsn})
    yield pg
    pg.close()


def test_postgres_query_rows_and_types(postgres):
    sql = """
        SELECT 1 AS n, 2.5::numeric AS amount, 'a%b' AS text, DATE '2026-12-03' AS day,
               ARRAY[1, 2] AS ids, '{"k": 1}'::jsonb AS doc, NULL::int AS nothing
        WHERE 'x' LIKE '%'
    """
    assert postgres.query(sql, "demo/rows") == [
        {"n": 1, "amount": 2.5, "text": "a%b", "day": "2026-12-03", "ids": [1, 2], "doc": {"k": 1}, "nothing": None}
    ]


def test_postgres_labels_the_query_and_runs_read_only(postgres):
    rows = postgres.query(
        "SELECT current_setting('application_name') AS app, current_setting('transaction_read_only') AS ro, "
        "current_setting('statement_timeout') AS timeout, query FROM pg_stat_activity WHERE pid = pg_backend_pid()",
        "demo/labels",
    )
    assert rows[0]["app"] == "dashsmith:demo/labels"
    assert rows[0]["ro"] == "on"
    assert rows[0]["timeout"] == "15min"
    assert rows[0]["query"].startswith("/* dashsmith:demo/labels */")
    with pytest.raises(QueryError, match="read-only transaction"):
        postgres.query("CREATE TABLE dashsmith_must_not_exist (x int)", "demo/write")


def test_postgres_takes_a_single_statement(postgres):
    """A COMMIT inside the text would end the read-only transaction: only one statement is accepted."""
    with pytest.raises(QueryError, match="multiple commands"):
        postgres.query("SELECT 1 AS a; COMMIT; CREATE TABLE dashsmith_must_not_exist (x int); SELECT 2", "demo/many")
    assert postgres.query("SELECT to_regclass('dashsmith_must_not_exist') IS NULL AS absent", "demo/check") == [
        {"absent": True}
    ]


def test_postgres_error_keeps_the_connection_usable(postgres):
    with pytest.raises(QueryError, match="does not exist"):
        postgres.query("SELECT * FROM no_such_table", "demo/missing")
    assert postgres.query("SELECT 1 AS x", "demo/after") == [{"x": 1}]


def test_postgres_statement_timeout(postgres):
    postgres.statement_timeout = 1
    with pytest.raises(QueryError, match="statement timeout"):
        postgres.query("SELECT pg_sleep(3)", "demo/slow")


def test_postgres_reconnects_once_when_the_server_closed_the_connection(postgres):
    postgres.query("SELECT 1 AS x", "demo/first")
    other = Postgres(postgres.name, postgres.conninfo, postgres.params, 60, "")
    pid = postgres._conn.info.backend_pid
    other.query(f"SELECT pg_terminate_backend({pid}) AS done", "demo/kill")
    other.close()
    assert postgres.query("SELECT 1 AS x", "demo/again") == [{"x": 1}]
