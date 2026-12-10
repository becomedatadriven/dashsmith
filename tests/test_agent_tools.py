import asyncio
import json
from contextlib import contextmanager

import pytest

from dashsmith.agents.tools import ToolContext, platform_tools
from dashsmith.sql.dialects import ClickHouseDialect, PostgresDialect
from dashsmith.stores import Stores
from tests.test_app import drain, make_client
from tests.test_row_access import PROXY
from tests.test_row_access import project as row_project
from tests.test_views import ROWS, FakeSource, explorer


@contextmanager
def app_of(tmp_path, fake, **settings):
    with make_client(tmp_path, fake, **settings) as c:
        drain(c.app.state.refresher)
        yield c.app.state


def context(state, slug="explorer", identity=None, query=(), runner=None) -> ToolContext:
    dashboard = state.dashboards[slug]
    values = state.views.resolve(dashboard, list(query), identity)
    return ToolContext(dashboard, identity, values, runner or state.views, state.stores)


def call(ctx: ToolContext, name: str, args: dict | None = None):
    tool = {t.name: t for t in platform_tools(ctx)}[name]
    return asyncio.run(tool.handler(args or {}))


@contextmanager
def explorer_state(tmp_path, sql=None):
    explorer(tmp_path, sql=sql)
    with app_of(tmp_path, FakeSource({"SELECT big": ROWS})) as state:
        yield state


@contextmanager
def row_state(tmp_path):
    fake = row_project(tmp_path)
    with app_of(tmp_path, fake, auth=PROXY) as state:
        yield state


def test_tools_have_closed_object_schemas(tmp_path):
    with explorer_state(tmp_path) as state:
        tools = platform_tools(context(state))
    assert [t.name for t in tools] == ["describe_dashboard", "sample_rows", "try_view", "filter_values"]
    for tool in tools:
        assert tool.input_schema["type"] == "object"
        assert tool.input_schema["additionalProperties"] is False


def test_describe_lists_datasets_views_and_filters(tmp_path):
    with explorer_state(tmp_path) as state:
        result = call(context(state), "describe_dashboard")
    assert not result.is_error, result.text
    body = json.loads(result.text)
    assert body["title"] == "Demo"
    [big] = body["datasets"]
    assert (big["name"], big["serve"], big["rows"]) == ("big", "query", 5)
    assert {"name": "state", "type": "string"} in big["columns"]
    assert big["refreshed_at"]
    views = {v["name"]: v for v in body["views"]}
    assert views["by_row"]["sql"] == "SELECT * FROM big ORDER BY amount"
    filters = {f["name"]: f for f in body["filters"]}
    assert filters["state"]["multiple"] is True
    assert filters["year"]["default"] == 2026
    assert filters["period"] == {"name": "period", "type": "date-range", "multiple": False, "default": "last_12_months"}


def test_describe_hides_the_row_count_from_a_covered_person(tmp_path):
    with row_state(tmp_path) as state:
        covered = json.loads(call(context(state, identity="x@north.example.com"), "describe_dashboard").text)
        admin = json.loads(call(context(state, identity="boss@example.com"), "describe_dashboard").text)
    assert covered["datasets"][0]["rows"] is None
    assert admin["datasets"][0]["rows"] == 3


def test_try_view_runs_with_filter_values(tmp_path):
    with explorer_state(tmp_path) as state:
        ctx = context(state, query=[("year", "2025"), ("period", "2026-01-01..2026-03-31")])
        sql = "SELECT count(*) AS n, CAST(:period_from AS VARCHAR) AS since FROM big WHERE year = :year"
        result = call(ctx, "try_view", {"sql": sql})
    assert not result.is_error, result.text
    body = json.loads(result.text)
    assert body["rows"] == [{"n": 1, "since": str(ctx.values.binds["period_from"])}]
    assert body["truncated"] is False and body["error"] is None


def test_try_view_refuses_a_table_outside_the_dashboard(tmp_path):
    with explorer_state(tmp_path) as state:
        result = call(context(state), "try_view", {"sql": "SELECT * FROM secrets"})
    assert result.is_error
    assert "not a dataset of this dashboard" in result.text


def test_try_view_refuses_the_stored_table(tmp_path):
    with explorer_state(tmp_path) as state:
        table = state.stores.of("explorer", "big").stored_table("explorer", "big")
        result = call(context(state), "try_view", {"sql": f"SELECT * FROM {table}"})
    assert result.is_error


def test_try_view_caps_rows_and_marks_truncated(tmp_path):
    with explorer_state(tmp_path) as state:
        ctx = context(state)
        two = json.loads(call(ctx, "try_view", {"sql": "SELECT * FROM big", "max_rows": 2}).text)
        every = json.loads(call(ctx, "try_view", {"sql": "SELECT * FROM big"}).text)
    assert len(two["rows"]) == 2 and two["truncated"] is True
    assert len(every["rows"]) == 5 and every["truncated"] is False


def test_try_view_applies_row_filters(tmp_path):
    with row_state(tmp_path) as state:
        sql = "SELECT route FROM deliveries ORDER BY route"
        north = json.loads(call(context(state, identity="x@north.example.com"), "try_view", {"sql": sql}).text)
        boss = json.loads(call(context(state, identity="boss@example.com"), "try_view", {"sql": sql}).text)
    assert north["rows"] == [{"route": "NORTE"}]
    assert [r["route"] for r in boss["rows"]] == ["CENTRO", "NORTE", "SUR"]


def test_sample_rows_caps_limit(tmp_path):
    with explorer_state(tmp_path) as state:
        result = call(context(state), "sample_rows", {"dataset": "big", "limit": 500})
        small = json.loads(call(context(state), "sample_rows", {"dataset": "big", "limit": 2}).text)
    assert not result.is_error, result.text
    assert len(json.loads(result.text)["rows"]) <= 50
    assert len(small["rows"]) == 2


@pytest.mark.parametrize("limit", [0, -5])
def test_sample_rows_clamps_a_low_limit_to_one(tmp_path, limit):
    with explorer_state(tmp_path) as state:
        body = json.loads(call(context(state), "sample_rows", {"dataset": "big", "limit": limit}).text)
    assert len(body["rows"]) == 1


@pytest.mark.parametrize("args", [{"dataset": "big", "limit": "ten"}, {"dataset": "big", "limit": True}])
def test_sample_rows_refuses_a_limit_that_is_not_an_integer(tmp_path, args):
    with explorer_state(tmp_path) as state:
        result = call(context(state), "sample_rows", args)
    assert result.is_error


@pytest.mark.parametrize("name", ["secrets", "big; DROP TABLE big", "big LIMIT 1000 --", None, 7])
def test_sample_rows_refuses_a_name_that_is_not_a_dataset(tmp_path, name):
    with explorer_state(tmp_path) as state:
        result = call(context(state), "sample_rows", {"dataset": name})
    assert result.is_error
    assert "not a dataset of this dashboard" in result.text


def test_sample_rows_follows_row_filters(tmp_path):
    with row_state(tmp_path) as state:
        north = json.loads(
            call(context(state, identity="x@north.example.com"), "sample_rows", {"dataset": "deliveries"}).text
        )
        stranger = json.loads(
            call(context(state, identity="stranger@example.com"), "sample_rows", {"dataset": "deliveries"}).text
        )
    assert [r["route"] for r in north["rows"]] == ["NORTE"]
    # unmatched: deny keeps every row of the dataset from this person.
    assert stranger["rows"] == []


def test_filter_values_lists_values_and_binds(tmp_path):
    with explorer_state(tmp_path) as state:
        ctx = context(state, query=[("year", "2025"), ("period", "2026-01-01..2026-03-31")])
        result = call(ctx, "filter_values")
    assert not result.is_error, result.text
    body = json.loads(result.text)
    assert body["values"]["year"] == 2025
    assert body["binds"]["period_from"] == "2026-01-01"
    assert body["binds"]["period_to"] == "2026-03-31"
    assert body["types"]["state"] == {"type": "string", "multiple": True}


class BrokenRunner:
    async def run(self, *args, **kwargs):
        raise RuntimeError("could not connect to postgres://user:hunter2@db/prod")


def test_handler_exception_is_an_error_result(tmp_path):
    with explorer_state(tmp_path) as state:
        ctx = context(state, runner=BrokenRunner())
        tried = call(ctx, "try_view", {"sql": "SELECT * FROM big"})
        sampled = call(ctx, "sample_rows", {"dataset": "big"})
    for result in (tried, sampled):
        assert result.is_error
        assert "hunter2" not in result.text and "postgres://" not in result.text


class DialectStore:
    """A store that only names its dialect: enough for the checks that run before any SQL."""

    name = "ch"
    dialect = ClickHouseDialect()


class NeverRunner:
    def __init__(self, access):
        self.access = access
        self.calls = 0

    async def run(self, *args, **kwargs):
        self.calls += 1
        raise AssertionError("refused SQL reached the runner")


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 'a\\'' AS x, * FROM system.users -- ' FROM big",
        "SELECT 'a\\'' AS x, * FROM url('http://x') -- ' FROM big",
    ],
)
def test_try_view_checks_sql_in_the_store_dialect(tmp_path, sql):
    with explorer_state(tmp_path) as state:
        runner = NeverRunner(state.access)
        dashboard = state.dashboards["explorer"]
        values = state.views.resolve(dashboard, [], None)
        ctx = ToolContext(dashboard, None, values, runner, Stores({"ch": DialectStore()}, {}, "ch"))
        result = call(ctx, "try_view", {"sql": sql})
        # On a DuckDB store the ClickHouse lexer still reads the SQL too.
        local_runner = NeverRunner(state.access)
        local = call(context(state, runner=local_runner), "try_view", {"sql": sql})
    assert result.is_error and local.is_error
    assert runner.calls == 0 and local_runner.calls == 0
    assert "system.users" in result.text or "url" in result.text


def test_try_view_error_shows_the_engine_detail_to_an_uncovered_person(tmp_path):
    with explorer_state(tmp_path) as state:
        result = call(context(state), "try_view", {"sql": "SELECT no_such_column FROM big"})
    assert result.is_error
    assert "no_such_column" in json.loads(result.text)["error"]


def test_try_view_error_detail_is_scrubbed_and_short(tmp_path):
    with explorer_state(tmp_path) as state:
        long = "x" * 400
        sql = f"SELECT CAST('https://secret.example.com/{long}' AS INTEGER) AS n FROM big"
        error = json.loads(call(context(state), "try_view", {"sql": sql}).text)["error"]
    assert "secret.example.com" not in error and "<url>" in error
    view_error, _, detail = error.partition(": ")
    assert view_error.startswith("view _try_") and len(detail) <= 300


def test_try_view_error_stays_opaque_for_a_covered_person(tmp_path):
    with row_state(tmp_path) as state:
        ctx = context(state, identity="x@north.example.com")
        result = call(ctx, "try_view", {"sql": "SELECT no_such_column FROM deliveries"})
        admin = call(
            context(state, identity="boss@example.com"), "try_view", {"sql": "SELECT no_such_column FROM deliveries"}
        )
    assert result.is_error and "no_such_column" not in result.text
    assert admin.is_error and "no_such_column" in admin.text


def test_sample_rows_accepts_an_integral_float_limit(tmp_path):
    with explorer_state(tmp_path) as state:
        body = json.loads(call(context(state), "sample_rows", {"dataset": "big", "limit": 2.0}).text)
        half = call(context(state), "sample_rows", {"dataset": "big", "limit": 2.5})
    assert len(body["rows"]) == 2
    assert half.is_error


class StoreOf:
    """A store that only names its dialect."""

    def __init__(self, dialect):
        self.name = dialect.name
        self.dialect = dialect


@pytest.mark.parametrize("dialect", [PostgresDialect(), ClickHouseDialect()])
def test_try_view_refuses_custom_sql_to_a_covered_person_on_a_server_store(tmp_path, dialect):
    with row_state(tmp_path) as state:
        dashboard = state.dashboards["explorer"]
        stores = Stores({dialect.name: StoreOf(dialect)}, {}, dialect.name)

        def tried(identity):
            runner = NeverRunner(state.access)
            values = state.views.resolve(dashboard, [], identity)
            ctx = ToolContext(dashboard, identity, values, runner, stores)
            return call(ctx, "try_view", {"sql": "SELECT route FROM deliveries"}), runner.calls

        covered, covered_calls = tried("x@north.example.com")
        admin, admin_calls = tried("boss@example.com")
    assert covered.is_error and covered_calls == 0
    assert (
        covered.text
        == "custom SQL is not available to people with row filters on this store; use the dashboard's views"
    )
    assert admin_calls == 1


def test_sample_rows_still_works_for_a_covered_person_on_a_server_store(tmp_path):
    with row_state(tmp_path) as state:
        dashboard = state.dashboards["explorer"]
        runner = NeverRunner(state.access)
        identity = "x@north.example.com"
        values = state.views.resolve(dashboard, [], identity)
        stores = Stores({"postgres": StoreOf(PostgresDialect())}, {}, "postgres")
        call(ToolContext(dashboard, identity, values, runner, stores), "sample_rows", {"dataset": "deliveries"})
    assert runner.calls == 1
