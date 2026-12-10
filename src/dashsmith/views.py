"""Views: named SQL over a dashboard's stored datasets, run per request with the filter values bound.

Each view runs on the store of the datasets it reads, in the runner's own thread pool. A dataset a row filter
covers for the person is read through a CTE of its own name that keeps only their rows, so no view, options views
included, sees more. Results are cached by (dashboard, view, filter values, row scope, data versions), and identical
requests in flight share one execution.

A raw-row view (`views.<name>.source`) runs on a ClickHouse or Postgres source instead, with the same bound
parameters, cap and timeout. It is refused to anyone a row filter covers, its results are cached for
RAW_CACHE_TTL_S seconds, and it runs at most `max_per_minute` times a minute, counted across everyone; a cached or
shared result does not count.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import re
import secrets
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable
from concurrent.futures import Future, InvalidStateError, ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from dashsmith.filters import FilterValues, Option, OptionList, SoFar, resolve, value_type
from dashsmith.sql.compose import Shadow, compose, dataset_refs, direct_tables, qualified_tables
from dashsmith.sql.params import ParamError, ValueType, lex, translate
from dashsmith.stores import Store, Stores, ViewTimeoutError, table_name
from dashsmith.stores.base import META_TABLE, STAGING_PREFIX, STAGING_SUFFIX
from dashsmith.stores.values import to_json

if TYPE_CHECKING:
    from dashsmith.access import Access
    from dashsmith.registry import Dashboard, View
    from dashsmith.sources import Source

log = logging.getLogger("dashsmith.views")

Types = dict[str, tuple[ValueType, bool]]

#: How long a raw-row view's result is served from the cache: the warehouse data behind it carries no version.
RAW_CACHE_TTL_S = 60.0
ROW_RESTRICTED = "this view is not available to accounts with row access rules"
#: A per-write staging table (see STAGING_PREFIX), in any case, anywhere in the SQL text, literals included.
STAGING_TABLE = re.compile(rf"(?<![\w$]){re.escape(STAGING_PREFIX)}[\w$]*", re.IGNORECASE)


@dataclass
class ViewResult:
    rows: list[dict]
    truncated: bool
    # What the browser is told: a failure hidden behind an error id names no table or value.
    error: str | None
    max_rows: int
    # The full error text behind a hidden failure, for the log and `validate --run`; never sent to the browser.
    detail: str | None = field(default=None, repr=False)
    # A dataset the view reads has not finished its first load: `error` says which, and the view answers once it has.
    pending: bool = False


@dataclass
class _Outcome:
    result: ViewResult
    # The type of each result column, as the store reports it.
    types: tuple[ValueType | None, ...] = ()


@dataclass
class _Job:
    """A view ready to run: its composed SQL and driver params on one store, or on a source for a raw-row view,
    and its cache key."""

    key: tuple
    view: View
    store: Store | Source
    sql: str
    params: Any
    max_rows: int
    timeout_s: float
    label: str
    build_params: dict = field(default_factory=dict)
    # Set for a raw-row view: its runs a minute, and how long its result stays cached.
    per_minute: int | None = None
    ttl_s: float | None = None


@dataclass
class _Bucket:
    """A token bucket holding up to `capacity` runs, refilled at `capacity` a minute."""

    capacity: int
    tokens: float
    at: float

    def take(self, now: float) -> bool:
        self.tokens = min(self.capacity, self.tokens + (now - self.at) * self.capacity / 60)
        self.at = now
        if self.tokens < 1:
            return False
        self.tokens -= 1
        return True


class ViewError(Exception):
    """A view that cannot run; the message is the error the response carries."""


class ViewPending(ViewError):
    """A view that reads a dataset whose first load has not finished, and has not failed."""


def statement_count(sql: str, dialect=None) -> int:
    """The statements in `sql`: one plus each `;` outside literals and comments that has code after it."""
    code = [t for t in lex(sql, dialect) if t.kind not in ("ws", "comment")]
    count = 1
    for i, token in enumerate(code):
        if token.kind == "punct" and token.text == ";" and i + 1 < len(code):
            count += 1
    return count


def join_names(names: Iterable[str]) -> str:
    """`a`, `a and b`, `a, b and c`, in the order given."""
    items = list(names)
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def stores_read(dashboard: Dashboard, refs: set[str], store_of: Callable[[str], str]) -> list[str]:
    """The stores holding the datasets `refs`, each once, in the order of the dashboard's datasets."""
    placed: dict[str, None] = {}
    for name in dashboard.datasets:
        if name in refs:
            placed[store_of(name)] = None
    return list(placed)


def stored_tables(datasets: Iterable[tuple[str, str]], *stored_table: Callable[[str, str], str]) -> dict[str, str]:
    """The table names no view may name, each with the dataset whose rows it holds: the stored table of each
    (slug, dataset) by table_name and by each of `stored_table`, the staging table beside each, and the metadata
    table, which maps to ""."""
    tables = {META_TABLE: ""}
    for slug, dataset in datasets:
        for name_of in (table_name, *stored_table):
            name = name_of(slug, dataset)
            tables[name] = tables[name + STAGING_SUFFIX] = dataset
    return tables


def named_stored_table(dashboard: Dashboard, view: View, tables: dict[str, str]) -> str | None:
    """Why the view may not run when its SQL names one of `tables` (see stored_tables) or a per-write staging table
    (STAGING_TABLE): no CTE hides a stored table, so a row filter would not hold. A name that is also one of the
    dashboard's datasets is read as that dataset where it is written unqualified, the form its CTE hides; after a
    schema or in a string it names the table. None when it names none."""
    staging = STAGING_TABLE.search(view.sql)
    if staging is not None:
        return f"view {view.name} names a staging table ({staging.group()}); views read datasets by their names"
    own = {name.lower() for name in dashboard.datasets}
    named = direct_tables(view.sql, frozenset(t for t in tables if t.lower() not in own))
    named += qualified_tables(view.sql, frozenset(t for t in tables if t.lower() in own))
    if not named:
        return None
    table = named[0]
    if table == META_TABLE:
        return f"view {view.name} names the metadata table {table}; views read datasets by their names"
    return f"view {view.name} names the stored table {table}; use the dataset name {tables[table]}"


def view_store(stores: Stores, dashboard: Dashboard, view: View) -> tuple[Store, set[str]]:
    """The store a view runs on and the datasets it reads: the store of those datasets, or the default store when
    it reads none. Raises ViewError when they sit in different stores."""
    names = set(dashboard.datasets)
    refs = dataset_refs(view.sql, names)
    for _ in range(2):
        placed = stores_read(dashboard, refs, lambda name: stores.of(dashboard.slug, name).name)
        if len(placed) > 1:
            raise ViewError(f"view {view.name} reads datasets in stores {join_names(placed)}")
        store = stores.of(dashboard.slug, next(iter(refs))) if refs else stores.stores[stores.default]
        if store.dialect.lexer == "standard":
            return store, refs
        dialect_refs = dataset_refs(view.sql, names, store.dialect)
        if dialect_refs == refs:
            return store, refs
        refs = dialect_refs
    raise ViewError(f"view {view.name} reads datasets in stores that lex its SQL differently")


def _canonical(binds: dict[str, Any]) -> str:
    flat = {name: sorted(value) if isinstance(value, list) else value for name, value in binds.items()}
    return json.dumps(flat, sort_keys=True, default=str, separators=(",", ":"))


def _guess_type(value: Any) -> ValueType:
    if isinstance(value, list):
        return _guess_type(value[0]) if value else "string"
    if isinstance(value, date):
        return "date"
    if isinstance(value, bool) or not isinstance(value, int | float):
        return "string"
    return "int" if isinstance(value, int) else "float"


_INT_TEXT = re.compile(r"^-?[0-9]+$")


def row_value(value: Any, column_type: str) -> Any:
    """A row-filter value as the stored column's type; raises ValueError when it is not one."""
    if isinstance(value, bool):
        raise ValueError(value)
    if column_type == "string":
        if isinstance(value, date):
            return value.isoformat()
        return value if isinstance(value, str) else str(value)
    if column_type == "int":
        if isinstance(value, int):
            return value
        if isinstance(value, float) and value.is_integer():
            return int(value)
        if isinstance(value, str) and _INT_TEXT.match(value.strip()):
            return int(value.strip())
    elif column_type == "float":
        if isinstance(value, int | float) or (isinstance(value, str) and value.strip()):
            number = float(value)
            if math.isfinite(number):
                return number
    elif column_type == "date":
        if isinstance(value, datetime):
            raise ValueError(value)
        if isinstance(value, date):
            return value
        if isinstance(value, str):
            return date.fromisoformat(value)
    raise ValueError(value)


def _done(outcome: _Outcome) -> Future:
    future: Future = Future()
    future.set_result(outcome)
    return future


def _settle(future: Future, outcome: _Outcome) -> None:
    """Give the future its outcome unless it has one already."""
    with contextlib.suppress(InvalidStateError):
        future.set_result(outcome)


def _failed(error: str, max_rows: int) -> _Outcome:
    return _Outcome(ViewResult([], False, error, max_rows))


class ViewRunner:
    """Runs a dashboard's views on its stores, in a pool of `workers` threads separate from the refresher, keeping
    the most recently used results: at most `cache_entries` of them, holding at most `cache_rows` rows in all. A
    result of more rows than that is not kept. A view returns at most `max_rows` rows and runs at most `timeout_s`
    seconds unless its own settings say otherwise."""

    def __init__(
        self,
        stores: Stores,
        sources: dict[str, Source],
        access: Access,
        *,
        workers: int,
        cache_entries: int,
        cache_rows: int = 500_000,
        max_rows: int,
        timeout_s: float,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.stores = stores
        self.sources = sources
        self.access = access
        self.cache_entries = cache_entries
        self.cache_rows = cache_rows
        self.max_rows = max_rows
        self.timeout_s = timeout_s
        self.clock = clock
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="dashsmith-view")
        self._lock = threading.Lock()
        # Each result with the clock time it expires at, None for never, least recently used first.
        self._cache: OrderedDict[tuple, tuple[_Outcome, float | None]] = OrderedDict()
        # The rows the cached results hold in all.
        self._cached_rows = 0
        # The run budget of each raw-row view, by (dashboard, view, max_per_minute).
        self._buckets: dict[tuple[str, str, int], _Bucket] = {}
        self._inflight: dict[tuple, Future] = {}
        # The keys whose view is running now.
        self._running: set[tuple] = set()
        # Row-filter values already reported as not fitting their column, so each is logged once.
        self._unfit: set[tuple] = set()

    # Filter values

    def today(self, dashboard: Dashboard) -> date:
        """Today in the dashboard's time zone: the day date-range presets count from."""
        return datetime.now(ZoneInfo(dashboard.timezone)).date()

    def resolve(
        self, dashboard: Dashboard, query: Iterable[tuple[str, str]], identity: str | None, today: date | None = None
    ) -> FilterValues:
        """The dashboard's filter values from a URL query, with each select's options from its options view."""
        return resolve(
            dashboard.filters,
            list(query),
            lambda name, so_far: self.options(dashboard, name, so_far, identity),
            today or self.today(dashboard),
        )

    # Running views

    async def run(self, dashboard: Dashboard, view_name: str, values: FilterValues, identity: str | None) -> ViewResult:
        """The view's rows for these values, run on the runner's pool."""
        future = await asyncio.to_thread(self._start_view, dashboard, view_name, values, identity, False)
        outcome = await asyncio.shield(asyncio.wrap_future(future))
        return outcome.result

    def run_sync(self, dashboard: Dashboard, view_name: str, values: FilterValues, identity: str | None) -> ViewResult:
        """As run, on the calling thread."""
        return self._start_view(dashboard, view_name, values, identity, True).result().result

    def options(
        self, dashboard: Dashboard, filter_name: str, so_far: dict, identity: str | None
    ) -> list[Option] | None:
        """The options of a select from its options view, run on the runner's pool, given the values of the filters
        before it; None when the view fails."""
        return self.run_options(dashboard, filter_name, so_far, identity)[1]

    def run_options(
        self, dashboard: Dashboard, filter_name: str, so_far: dict, identity: str | None, *, inline: bool = False
    ) -> tuple[ViewResult, OptionList | None]:
        """The options view's result and the options it lists (None when it failed). The first column is the value,
        an optional second one the label; the first column's type types the list."""
        view = dashboard.views[dashboard.filters[filter_name].options_view]
        binds = dict(so_far)
        types = so_far.types if isinstance(so_far, SoFar) else self._types_of(dashboard, binds)
        outcome = self._start(dashboard, view, binds, types, None, identity, binds, inline).result()
        result = outcome.result
        if result.error is not None:
            log.warning("%s: options view %s failed: %s", dashboard.slug, view.name, result.error)
            return result, None
        options = OptionList(value_type=outcome.types[0] if outcome.types else None)
        for row in result.rows:
            cells = list(row.values())
            if not cells or cells[0] is None:
                continue
            label = cells[1] if len(cells) > 1 and cells[1] is not None else cells[0]
            options.append(Option(cells[0], str(label)))
        return result, options

    def close(self) -> None:
        """Take no more views and drop the queued ones, whose waiters get an error, then wait for the ones running,
        which each end within their timeout."""
        self._pool.shutdown(wait=False, cancel_futures=True)
        with self._lock:
            queued = [future for key, future in self._inflight.items() if key not in self._running]
        for future in queued:
            _settle(future, _failed("the app is stopping", self.max_rows))
        self._pool.shutdown(wait=True)

    # Internals

    def _types_of(self, dashboard: Dashboard, binds: dict[str, Any]) -> Types:
        """The types of filter binds given without them: the filter's declared type, else the value's own."""
        types: Types = {}
        for name, decl in dashboard.filters.items():
            if decl.type == "date-range":
                types[f"{name}_from"] = types[f"{name}_to"] = ("date", False)
            elif name in binds:
                declared = decl.type != "select" or decl.value is not None
                vtype = value_type(decl) if declared else _guess_type(binds[name])
                types[name] = (vtype, decl.multiple)
        return types

    def _start_view(
        self, dashboard: Dashboard, view_name: str, values: FilterValues, identity: str | None, inline: bool
    ) -> Future:
        view = dashboard.views.get(view_name)
        if view is None:
            return _done(_failed(f"no view named {view_name}", self.max_rows))
        return self._start(dashboard, view, values.binds, values.types, values.key(), identity, values.values, inline)

    def _start(
        self,
        dashboard: Dashboard,
        view: View,
        binds: dict[str, Any],
        types: Types,
        values_key: str | None,
        identity: str | None,
        build_params: dict,
        inline: bool,
    ) -> Future:
        """A future of the view's outcome: a cached one, the one in flight for the same key, or a new run, on the
        calling thread when `inline`, else on the pool."""
        max_rows = view.max_rows or self.max_rows
        try:
            job = self._prepare(dashboard, view, binds, types, values_key, identity, build_params)
        except ViewPending as exc:
            outcome = _failed(str(exc), max_rows)
            outcome.result.pending = True
            return _done(outcome)
        except ViewError as exc:
            return _done(_failed(str(exc), max_rows))
        except Exception:
            error_id = secrets.token_hex(4)
            log.exception("%s/view:%s could not be prepared (error %s)", dashboard.slug, view.name, error_id)
            return _done(_failed(f"view {view.name} failed (error {error_id})", max_rows))
        if isinstance(job, _Outcome):
            return _done(job)
        with self._lock:
            self._purge_expired()
            cached = self._cache.get(job.key)
            if cached is not None:
                self._cache.move_to_end(job.key)
                return _done(cached[0])
            future = self._inflight.get(job.key)
            if future is not None:
                return future
            if job.per_minute is not None and not self._take(dashboard.slug, view.name, job.per_minute):
                error = f"view {view.name} runs at most {job.per_minute} times a minute; try again shortly"
                return _done(_failed(error, job.max_rows))
            future = Future()
            # Running from the start, so no waiter can cancel what other requests share.
            future.set_running_or_notify_cancel()
            self._inflight[job.key] = future
        if inline:
            self._execute(job, future)
        else:
            try:
                self._pool.submit(self._execute, job, future)
            except RuntimeError:
                self._finish(job, future, _failed("the app is stopping", job.max_rows))
        return future

    def _take(self, slug: str, view_name: str, per_minute: int) -> bool:
        """Whether the raw-row view may run now, using one of its runs; called under the lock."""
        now = self.clock()
        bucket = self._buckets.setdefault((slug, view_name, per_minute), _Bucket(per_minute, per_minute, now))
        return bucket.take(now)

    def _prepare_raw(
        self,
        dashboard: Dashboard,
        view: View,
        binds: dict[str, Any],
        types: Types,
        values_key: str | None,
        identity: str | None,
        build_params: dict,
    ) -> _Job:
        """The job that runs a raw-row view on its source. Raises ViewError when the person is covered by a row
        filter or the source runs no views."""
        if self.access.row_restricted(identity):
            raise ViewError(ROW_RESTRICTED)
        source = self.sources.get(view.source)
        dialect = source.dialect if source is not None else None
        if source is None or dialect is None:
            raise ViewError(f"view {view.name}: source {view.source} does not run views")
        if statement_count(view.sql, dialect) > 1:
            raise ViewError(f"view {view.name} holds more than one statement")
        try:
            translated = translate(view.sql, types, dialect)
        except ParamError as exc:
            raise ViewError(f"view {view.name}: {exc}") from exc
        used = {name: binds.get(name) for name in translated.names}
        return _Job(
            # Served only to people no row filter covers, who all see the same rows.
            key=(dashboard.slug, view.name, values_key or _canonical(used), "null", ()),
            view=view,
            store=source,
            sql=translated.sql,
            params=dialect.bind(used, types),
            max_rows=view.max_rows or self.max_rows,
            timeout_s=view.timeout_s or self.timeout_s,
            label=f"{dashboard.slug}/view:{view.name}",
            build_params=build_params,
            per_minute=view.max_per_minute,
            ttl_s=RAW_CACHE_TTL_S,
        )

    def _prepare(
        self,
        dashboard: Dashboard,
        view: View,
        binds: dict[str, Any],
        types: Types,
        values_key: str | None,
        identity: str | None,
        build_params: dict,
    ) -> _Job | _Outcome:
        """The job that runs the view, or its outcome when it needs no run (it reads a dataset stored with no
        columns). Raises ViewError when the view cannot run."""
        placed = [*self.stores.placement, *((dashboard.slug, name) for name in dashboard.datasets)]
        tables = stored_tables(placed, lambda slug, name: self.stores.of(slug, name).stored_table(slug, name))
        refused = named_stored_table(dashboard, view, tables)
        if refused is not None:
            raise ViewError(refused)
        if view.source:
            return self._prepare_raw(dashboard, view, binds, types, values_key, identity, build_params)
        max_rows = view.max_rows or self.max_rows
        store, refs = view_store(self.stores, dashboard, view)
        dialect = store.dialect
        if statement_count(view.sql, dialect) > 1:
            raise ViewError(f"view {view.name} holds more than one statement")
        metas = {}
        for ref in sorted(refs):
            meta = store.meta(dashboard.slug, ref)
            if meta is None or not meta.loaded:
                # Pending until the first load ends; a first load that failed is an error.
                failed = meta is not None and meta.error is not None
                raise (ViewError if failed else ViewPending)(f"dataset {ref} has not loaded yet")
            metas[ref] = meta
        if any(not meta.columns for meta in metas.values()):
            return _Outcome(ViewResult([], False, None, max_rows))
        try:
            translated = translate(view.sql, types, dialect)
        except ParamError as exc:
            raise ViewError(f"view {view.name}: {exc}") from exc
        scopes = {ref: self.access.row_scope(identity, dashboard.slug, ref) for ref in metas}
        # A store whose CTEs may not hide its tables would give a covered person every row: such a view fails.
        scoped = [ref for ref, scope in scopes.items() if scope is not None]
        if scoped and not store.supports_row_filters:
            raise ViewError(f"dataset {scoped[0]} is row-filtered, and store {store.name} cannot filter rows")
        row_types: Types = {}
        row_binds: dict[str, list] = {}
        shadows = []
        for ref, meta in metas.items():
            predicates = []
            for column, allowed in sorted((scopes[ref] or {}).items()):
                param = f"__row_{column}"
                column_type = self._row_column_type(ref, meta, column)
                if param in row_types and row_types[param][0] != column_type:
                    raise ViewError(f"view {view.name}: row filter {column} has different types in its datasets")
                row_types[param] = (column_type, True)
                row_binds[param] = self._row_values(dashboard, ref, column, column_type, allowed)
                predicates.append((column, param))
            shadows.append(
                Shadow(
                    name=ref,
                    table=dialect.quote(store.stored_table(dashboard.slug, ref)),
                    columns=tuple(c.name for c in meta.columns),
                    predicates=tuple(predicates),
                )
            )
        all_types = {**types, **row_types}
        sql = compose(translated.sql, shadows, dialect, all_types)
        used = {name: binds.get(name) for name in translated.names}
        params = dialect.bind({**used, **row_binds}, all_types)
        if values_key is None:
            values_key = _canonical(used)
        row_scope_key = json.dumps(scopes, sort_keys=True, default=str)
        versions = tuple((ref, meta.version) for ref, meta in metas.items())
        return _Job(
            key=(dashboard.slug, view.name, values_key, row_scope_key, versions),
            view=view,
            store=store,
            sql=sql,
            params=params,
            max_rows=max_rows,
            timeout_s=view.timeout_s or self.timeout_s,
            label=f"{dashboard.slug}/view:{view.name}",
            build_params=build_params,
        )

    @staticmethod
    def _row_column_type(ref: str, meta, column: str) -> ValueType:
        """The stored type of a row-filtered column. A dataset stored without it, or with a type no filter binds as,
        cannot run views for a person the filter covers."""
        stored = {c.name: c.type for c in meta.columns}
        column_type = stored.get(column)
        if column_type not in ("int", "float", "string", "date"):
            raise ViewError(f"dataset {ref} has no column {column} to filter rows by")
        return column_type

    def _row_values(
        self, dashboard: Dashboard, ref: str, column: str, column_type: ValueType, allowed: tuple
    ) -> list[Any]:
        """The allowed values as the column's type; a value that is not one is left out, with a warning."""
        out = []
        for value in allowed:
            try:
                out.append(row_value(value, column_type))
            except (ValueError, TypeError):
                key = (dashboard.slug, ref, column, column_type, repr(value))
                if key not in self._unfit:
                    self._unfit.add(key)
                    log.warning(
                        "%s: row filter %s on dataset %s: %r is not a %s value; it matches no row",
                        dashboard.slug,
                        column,
                        ref,
                        value,
                        column_type,
                    )
        return out

    def _execute(self, job: _Job, future: Future) -> None:
        with self._lock:
            self._running.add(job.key)
        try:
            outcome = self._compute(job)
        except BaseException as exc:
            self._finish(job, future, self._hidden_failure(job, exc))
            raise
        self._finish(job, future, outcome)

    def _purge_expired(self) -> None:
        """Drop the cached results whose time is up; called under the lock."""
        now = self.clock()
        for key in [key for key, (_, expires) in self._cache.items() if expires is not None and now >= expires]:
            self._drop(key)

    def _drop(self, key: tuple) -> None:
        """Drop one cached result; called under the lock."""
        outcome, _ = self._cache.pop(key)
        self._cached_rows -= len(outcome.result.rows)

    def _finish(self, job: _Job, future: Future, outcome: _Outcome) -> None:
        """Hand the outcome to every waiter; a result without an error is cached, unless it alone holds more than
        `cache_rows` rows. The least recently used results leave to keep within `cache_entries` and `cache_rows`."""
        with self._lock:
            self._purge_expired()
            rows = len(outcome.result.rows)
            if outcome.result.error is None and rows <= self.cache_rows:
                if job.key in self._cache:
                    self._drop(job.key)
                expires = None if job.ttl_s is None else self.clock() + job.ttl_s
                self._cache[job.key] = (outcome, expires)
                self._cached_rows += rows
                while len(self._cache) > self.cache_entries or self._cached_rows > self.cache_rows:
                    self._drop(next(iter(self._cache)))
            self._inflight.pop(job.key, None)
            self._running.discard(job.key)
        _settle(future, outcome)

    def _compute(self, job: _Job) -> _Outcome:
        started = self.clock()
        try:
            rows = job.store.run_view(
                job.sql, job.params, max_rows=job.max_rows, timeout_s=job.timeout_s, label=job.label
            )
        except ViewTimeoutError as exc:
            log.warning("%s failed: %s", job.label, exc)
            return _failed(str(exc), job.max_rows)
        except Exception as exc:
            return self._hidden_failure(job, exc)
        out = [{str(k): to_json(v) for k, v in row.items()} for row in rows.rows]
        if job.view.build is not None:
            try:
                built = job.view.build(out, job.build_params)
                if not isinstance(built, list) or not all(isinstance(r, dict) for r in built):
                    raise TypeError(f"view transform returned {type(built).__name__}, not a list of dicts")
            except Exception as exc:
                return self._hidden_failure(job, exc)
            out = [{str(k): to_json(v) for k, v in row.items()} for row in built]
        log.info("%s: %d rows in %d ms", job.label, len(out), int((self.clock() - started) * 1000))
        return _Outcome(ViewResult(out, rows.truncated, None, job.max_rows), rows.types)

    def _hidden_failure(self, job: _Job, exc: BaseException) -> _Outcome:
        """The engine's or the transform's error goes to the log under a short id; the browser gets only the id,
        since the error text can name tables and quote values."""
        error_id = secrets.token_hex(4)
        log.error("%s failed (error %s): %s: %s", job.label, error_id, type(exc).__name__, exc, exc_info=exc)
        outcome = _failed(f"view {job.view.name} failed (error {error_id})", job.max_rows)
        outcome.result.detail = f"{type(exc).__name__}: {exc}"
        return outcome
