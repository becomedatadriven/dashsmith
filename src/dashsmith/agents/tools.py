"""The platform tools: how an agent reads a dashboard the way its page does.

Every row an agent sees comes through the dashboard's ViewRunner, as a view, so row filters, the read-only store
settings, the row cap and the refusal of stored-table names hold for it as they do for the page. Names the model
sends are checked against the dashboard's datasets before any SQL is built, and SQL the model writes is checked in
the dialect of the store it would run on and in every lexer of LEXERS. A handler never raises: a failure is a
ToolResult with `is_error`. A person no row filter covers also gets the engine's error text, without URLs and cut to
DETAIL_MAX characters; anyone else gets the view's opaque error, as the page does.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import re
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from dashsmith.agents.base import Tool, ToolResult
from dashsmith.registry import View
from dashsmith.sql.checks import view_sql_problem
from dashsmith.sql.compose import LEXERS
from dashsmith.views import ViewError, view_store

if TYPE_CHECKING:
    from dashsmith.filters import FilterValues
    from dashsmith.registry import Dashboard
    from dashsmith.stores import Stores
    from dashsmith.views import ViewResult, ViewRunner

log = logging.getLogger("dashsmith.agents.tools")

SAMPLE_MAX = 50
SAMPLE_DEFAULT = 20
TRY_MAX = 1000
TRY_DEFAULT = 200
#: The store dialects on which a person a row filter covers may run SQL they write: views there run with external
#: access off and no function that runs SQL from a string, so the row-filter CTEs hold.
CUSTOM_SQL_DIALECTS = frozenset({"duckdb"})
ROW_FILTERED_SQL = "custom SQL is not available to people with row filters on this store; use the dashboard's views"
#: The most characters of an engine error an uncovered person's error result carries.
DETAIL_MAX = 300
_URL = re.compile(r"https?://\S+")


@dataclass(frozen=True)
class ToolContext:
    dashboard: Dashboard
    identity: str | None  # the asking person; row filters and access follow it
    values: FilterValues  # the filter values the person is looking at
    runner: ViewRunner
    stores: Stores


class _Refused(Exception):
    """A request the tool turns down; its text is the error result."""


def _json(value: Any) -> str:
    return json.dumps(value, default=str, ensure_ascii=False)


def _count(args: dict[str, Any], key: str, default: int, most: int) -> int:
    """args[key] as an integer from 1 to `most`, `default` when absent. Raises _Refused when it is not an integer."""
    value = args.get(key, default)
    if value is None:
        return default
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int):
        raise _Refused(f"{key} must be an integer from 1 to {most}")
    return max(1, min(value, most))


def _guarded(name: str, run: Callable[[dict[str, Any]], Awaitable[ToolResult]]):
    """The handler that runs `run` and turns any exception into an error result. An unexpected one goes to the log
    under a short id, since its text can carry connection details."""

    async def handler(args: dict[str, Any]) -> ToolResult:
        try:
            return await run(args if isinstance(args, dict) else {})
        except _Refused as exc:
            return ToolResult(str(exc), is_error=True)
        except Exception:
            error_id = secrets.token_hex(4)
            log.exception("agent tool %s failed (error %s)", name, error_id)
            return ToolResult(f"{name} failed (error {error_id})", is_error=True)

    return handler


def _rows_text(result: ViewResult, cap: int, detail: bool) -> ToolResult:
    """The view's rows, at most `cap` of them, as JSON with `truncated` and the error when there is one. With
    `detail`, the error carries the engine's own text behind it, URLs replaced and cut to DETAIL_MAX characters."""
    rows = result.rows[:cap]
    truncated = result.truncated or len(result.rows) > cap
    error = result.error
    if error is not None and detail and result.detail:
        error = f"{error}: {_URL.sub('<url>', result.detail)[:DETAIL_MAX]}"
    body = {"rows": rows, "truncated": truncated, "error": error}
    if result.pending:
        body["pending"] = True
    return ToolResult(_json(body), is_error=result.error is not None)


async def _run_sql(ctx: ToolContext, name: str, sql: str, max_rows: int, cap: int) -> ToolResult:
    """`sql` run through the runner as the view `name` of a copy of the dashboard, bound to the context's values, as
    the rows text of at most `cap` rows."""
    view = View(name=name, sql=sql, max_rows=max_rows)
    dashboard = dataclasses.replace(ctx.dashboard, views={**ctx.dashboard.views, name: view})
    result = await ctx.runner.run(dashboard, name, ctx.values, ctx.identity)
    return _rows_text(result, cap, detail=not ctx.runner.access.row_restricted(ctx.identity))


def _sql_problem(ctx: ToolContext, sql: str) -> str | None:
    """Why the model's `sql` may not run as a view of the dashboard: checked in the dialect of the store it would run
    on, then in every lexer of LEXERS, so a quote or comment one engine reads differently hides no table. A person a
    row filter covers runs SQL they write only on a store of CUSTOM_SQL_DIALECTS."""
    datasets = set(ctx.dashboard.datasets)
    try:
        store, _ = view_store(ctx.stores, ctx.dashboard, View(name="_try", sql=sql))
    except ViewError as exc:
        return str(exc)
    if store.dialect.name not in CUSTOM_SQL_DIALECTS and ctx.runner.access.row_restricted(ctx.identity):
        return ROW_FILTERED_SQL
    for dialect in (store.dialect, *LEXERS):
        problem = view_sql_problem(sql, datasets, dialect)
        if problem is not None:
            return problem
    return None


def _describe(ctx: ToolContext) -> dict[str, Any]:
    dashboard = ctx.dashboard
    access = ctx.runner.access
    datasets = []
    for name, dataset in dashboard.datasets.items():
        entry: dict[str, Any] = {"name": name, "description": dataset.description, "serve": dataset.serve}
        if dataset.kind == "python":
            entry["inputs"] = list(dataset.inputs)
        try:
            meta = ctx.stores.meta(dashboard.slug, name)
        except Exception:
            log.warning("%s/%s: the store could not be read", dashboard.slug, name, exc_info=True)
            entry.update(columns=[], rows=None, refreshed_at=None, error="the store could not be read")
            datasets.append(entry)
            continue
        row_filtered = access.row_filtered_for(ctx.identity, dashboard.slug, name)
        error = meta.error if meta else None
        entry.update(
            columns=[{"name": c.name, "type": c.type} for c in (meta.columns if meta else ())],
            rows=None if row_filtered or meta is None else meta.row_count,
            refreshed_at=meta.refreshed_at if meta else None,
            error="the last refresh failed" if row_filtered and error else error,
        )
        if row_filtered:
            entry["row_filtered"] = True
        datasets.append(entry)
    restricted = access.row_restricted(ctx.identity)
    views = []
    for view in dashboard.views.values():
        entry = {"name": view.name, "description": view.description, "sql": view.sql}
        if view.source:
            entry["source"] = view.source
            if restricted:
                entry["available"] = False
        views.append(entry)
    filters = [
        {"name": f.name, "type": f.type, "multiple": f.multiple, "default": f.default}
        for f in dashboard.filters.values()
    ]
    return {
        "title": dashboard.title,
        "description": dashboard.description,
        "timezone": dashboard.timezone,
        "datasets": datasets,
        "views": views,
        "filters": filters,
    }


def platform_tools(ctx: ToolContext) -> tuple[Tool, ...]:
    """describe_dashboard, sample_rows, try_view, filter_values."""

    async def describe_dashboard(args: dict[str, Any]) -> ToolResult:
        return ToolResult(_json(_describe(ctx)))

    async def sample_rows(args: dict[str, Any]) -> ToolResult:
        dataset = args.get("dataset")
        if not isinstance(dataset, str) or dataset not in ctx.dashboard.datasets:
            raise _Refused("that name is not a dataset of this dashboard; describe_dashboard lists them")
        limit = _count(args, "limit", SAMPLE_DEFAULT, SAMPLE_MAX)
        quoted = ctx.stores.of(ctx.dashboard.slug, dataset).dialect.quote(dataset)
        sql = f"SELECT * FROM {quoted} LIMIT {limit}"
        name = f"_sample_{hashlib.sha256(sql.encode()).hexdigest()[:12]}"
        return await _run_sql(ctx, name, sql, limit, limit)

    async def try_view(args: dict[str, Any]) -> ToolResult:
        sql = args.get("sql")
        if not isinstance(sql, str) or not sql.strip():
            raise _Refused("sql must be the text of one SELECT statement")
        max_rows = _count(args, "max_rows", TRY_DEFAULT, TRY_MAX)
        problem = _sql_problem(ctx, sql)
        if problem is not None:
            raise _Refused(problem)
        name = f"_try_{hashlib.sha256(sql.encode()).hexdigest()[:12]}"
        # The view always runs with the largest cap, so a cached result serves every max_rows.
        return await _run_sql(ctx, name, sql, TRY_MAX, max_rows)

    async def filter_values(args: dict[str, Any]) -> ToolResult:
        values = ctx.values
        body = {
            "values": values.values,
            "binds": values.binds,
            "types": {name: {"type": t, "multiple": multiple} for name, (t, multiple) in values.types.items()},
        }
        return ToolResult(_json(body))

    def closed(properties: dict[str, Any], required: tuple[str, ...] = ()) -> dict[str, Any]:
        schema: dict[str, Any] = {"type": "object", "properties": properties, "additionalProperties": False}
        if required:
            schema["required"] = list(required)
        return schema

    return (
        Tool(
            "describe_dashboard",
            "The dashboard's title and description; each dataset with its serve mode, inputs when it is a "
            "transform, stored columns and types, row count and last refresh; each view with its description and "
            "SQL; and the filters with their type, multiplicity and default.",
            closed({}),
            _guarded("describe_dashboard", describe_dashboard),
        ),
        Tool(
            "sample_rows",
            f"Up to `limit` rows (at most {SAMPLE_MAX}, default {SAMPLE_DEFAULT}) of one dataset, as the asking "
            "person may read them: row filters apply.",
            closed(
                {
                    "dataset": {"type": "string", "description": "A dataset name from describe_dashboard."},
                    "limit": {"type": "integer", "minimum": 1, "maximum": SAMPLE_MAX, "default": SAMPLE_DEFAULT},
                },
                ("dataset",),
            ),
            _guarded("sample_rows", sample_rows),
        ),
        Tool(
            "try_view",
            "Run one read-only SELECT over the dashboard's datasets as a view, with the current filter values bound "
            "to their :name parameters and row filters applied. Returns the rows as JSON, whether they were "
            f"truncated at max_rows (at most {TRY_MAX}, default {TRY_DEFAULT}), and the error when there is one.",
            closed(
                {
                    "sql": {"type": "string", "description": "One SELECT reading datasets by name."},
                    "max_rows": {"type": "integer", "minimum": 1, "maximum": TRY_MAX, "default": TRY_DEFAULT},
                },
                ("sql",),
            ),
            _guarded("try_view", try_view),
        ),
        Tool(
            "filter_values",
            "The filter values the person is looking at, the parameters they bind (a date range binds <name>_from "
            "and <name>_to) and each parameter's type.",
            closed({}),
            _guarded("filter_values", filter_values),
        ),
    )
