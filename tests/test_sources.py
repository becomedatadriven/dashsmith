import httpx
import pytest

from dashsmith.sources import QueryError, SourceConfigError, Unavailable, available, build_sources
from dashsmith.sources.bigquery import BigQuery, job_label, to_rows
from dashsmith.sources.clickhouse import ClickHouse, error_text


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
