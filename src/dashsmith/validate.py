"""Checks a project's dashboards, their views and their alerts; with run=True also runs their queries and
transforms, runs their views with the default filter values and evaluates their alerts, printing the messages a
first evaluation would send. Nothing is sent. Datasets go into an in-memory DuckDB, except on a warehouse store
that can drop datasets: there they are written under the slug `dashsmith_validate__<slug>` and dropped at the end,
so the store's own tables stay untouched."""

from __future__ import annotations

import re
import sys
import time
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from dashsmith.access import Access, AccessError, load_access
from dashsmith.agents import AgentConfigError, agent_type
from dashsmith.alerting.engine import AlertEngine
from dashsmith.alerting.files import MemoryStateStore
from dashsmith.alerting.lifecycle import FIRING, PENDING
from dashsmith.config import Settings
from dashsmith.filters import resolve, value_type
from dashsmith.notifiers import Message, Notifier, NotifierConfigError, available
from dashsmith.refresher import alert_cadence
from dashsmith.registry import (
    VIEW_REF,
    Alert,
    Dashboard,
    DashboardError,
    View,
    dashboard_spaces,
    load_all,
    load_spaces,
)
from dashsmith.sources import QueryError, Source, SourceConfigError, build_sources
from dashsmith.sources import available as source_classes
from dashsmith.sql.compose import dataset_refs
from dashsmith.sql.dialects import Dialect, DuckDBDialect
from dashsmith.sql.params import ParamError, ValueType, scan, translate
from dashsmith.stores import DatasetMeta, Store, StoreConfigError, StoreError, Stores, build_stores, effective_stores
from dashsmith.stores import available as store_classes
from dashsmith.stores.base import VALIDATE_PREFIX, ViewRows
from dashsmith.stores.duckdb import DuckDBStore
from dashsmith.stores.values import normalise_rows
from dashsmith.views import ViewRunner, join_names, named_stored_table, statement_count, stored_tables, stores_read

DATA_REF = re.compile(r"""dash\.data\(\s*['"]([A-Za-z0-9_]+)['"]""")
CALC_DEF = re.compile(r"""dash\.calc\(\s*['"]([A-Za-z0-9_]+)['"]""")


def page_problems(dashboard: Dashboard) -> list[str]:
    known = set(dashboard.datasets) | set(CALC_DEF.findall(dashboard.page))
    refs = set(DATA_REF.findall(dashboard.page))
    problems = [
        f"{dashboard.slug}: index.html reads dash.data('{n}'), which is no dataset or dash.calc"
        for n in sorted(refs - known)
    ]
    problems += [
        f"{dashboard.slug}: index.html reads dash.data('{n}'), which is serve: query; read it through a view"
        for n in sorted(refs)
        if n in dashboard.datasets and dashboard.datasets[n].serve == "query"
    ]
    problems += [
        f"{dashboard.slug}: index.html reads dash.view('{n}'), which is no view"
        for n in sorted(set(VIEW_REF.findall(dashboard.page)) - set(dashboard.views))
    ]
    return problems


def alert_problems(settings: Settings, dashboards: dict[str, Dashboard]) -> list[str]:
    """Alerts that notify an undefined notifier, alerts without a public_url, and notifiers of an unknown type or
    whose extra is not installed. Notifier options (tokens and the like) are not checked: they are secrets, and a
    notifier missing one is logged and left out when the app starts."""
    problems = []
    alerts = [(d, a) for d in dashboards.values() for a in d.alerts.values()]
    for d, alert in alerts:
        for name in alert.notify:
            if name not in settings.notifiers:
                problems.append(
                    f"{d.slug}: alert {alert.name} notifies '{name}', which dashsmith.yml does not define "
                    f"(notifiers: {sorted(settings.notifiers)})"
                )
    if alerts and not settings.public_url:
        problems.append("dashsmith.yml needs public_url: alert messages link to the dashboards with it")
    try:
        types = available()
    except NotifierConfigError as exc:
        return [*problems, str(exc)]
    for name, options in settings.notifiers.items():
        kind = options["type"]
        if kind not in types:
            problems.append(f"notifier '{name}': unknown type '{kind}'; installed types are {sorted(types)}")
            continue
        extra = types[kind].missing_extra()
        if extra:
            problems.append(f"notifier '{name}' needs the {extra} extra: pip install \"dashsmith[{extra}]\"")
    return problems


def agent_problems(settings: Settings) -> list[str]:
    """An `agent:` block of an unknown type, whose harness package is not installed, or, for `claude`, with a bad
    option or agent folder."""
    if settings.agent is None:
        return []
    from dashsmith.agents.claude import ClaudeAgent

    try:
        cls = agent_type(settings.agent)
        if issubclass(cls, ClaudeAgent):
            options = {k: v for k, v in settings.agent.items() if k != "type"}
            cls.check_options(options, root=settings.root, cache_dir=settings.cache_dir)
    except AgentConfigError as exc:
        return [str(exc)]
    return []


def _filter_types(dashboard: Dashboard) -> dict[str, tuple[ValueType, bool]]:
    """The type of every name a view may bind, as far as the declarations tell it."""
    types: dict[str, tuple[ValueType, bool]] = {}
    for name, decl in dashboard.filters.items():
        if decl.type == "date-range":
            types[f"{name}_from"] = types[f"{name}_to"] = ("date", False)
        else:
            types[name] = (value_type(decl), decl.multiple)
    return types


def raw_view_dialect(
    dashboard: Dashboard, view: View, source_config: dict[str, dict], source_types: dict[str, type[Source]]
) -> tuple[Dialect | None, list[str]]:
    """The dialect a raw-row view is written in, from its source's type, or the problems that stop it: a source
    dashsmith.yml does not define, one that runs no views, and a dataset name in its SQL. The dialect is None,
    with no problem, when the source's type is not installed (building the sources reports that)."""
    slug = dashboard.slug
    if view.source not in source_config:
        return None, [
            f"{slug}: view {view.name} runs on source '{view.source}', which dashsmith.yml does not define "
            f"(sources: {sorted(source_config)})"
        ]
    kind = source_config[view.source].get("type")
    cls = source_types.get(kind)
    if cls is None:
        return None, []
    if cls.dialect is None:
        return None, [f"{slug}: view {view.name}: source {view.source} ({kind}) does not run views"]
    refs = dataset_refs(view.sql, set(dashboard.datasets), cls.dialect)
    if refs:
        return None, [
            f"{slug}: view {view.name} runs on source {view.source} and reads dataset {join_names(sorted(refs))}; "
            "a view with a source reads the source's tables, not the dashboard's datasets"
        ]
    return cls.dialect, []


def view_store_dialect(
    dashboard: Dashboard,
    view: View,
    store_config: dict[str, dict],
    default_store: str,
    store_types: dict[str, type[Store]],
) -> Dialect | str:
    """The dialect of the store a view runs on, as ViewRunner picks it (see view_store): the datasets it reads are
    found with standard lexing, then again with the lexing of their store's dialect. A problem text instead when
    they sit in different stores, or when the two readings place the view on different stores."""

    def dialect_of(store: str) -> Dialect:
        kind = store_config.get(store, {}).get("type")
        return getattr(store_types.get(kind), "dialect", None) or DuckDBDialect()

    names = set(dashboard.datasets)
    refs = dataset_refs(view.sql, names)
    for _ in range(2):
        placed = stores_read(dashboard, refs, lambda n: dashboard.datasets[n].store)
        if len(placed) > 1:
            return f"view {view.name} reads datasets in stores {join_names(placed)}"
        dialect = dialect_of(placed[0] if placed else default_store)
        if dialect.lexer == "standard":
            return dialect
        dialect_refs = dataset_refs(view.sql, names, dialect)
        if dialect_refs == refs:
            return dialect
        refs = dialect_refs
    return f"view {view.name} reads datasets in stores that lex its SQL differently"


def view_problems(
    dashboard: Dashboard,
    store_config: dict[str, dict],
    default_store: str,
    source_config: dict[str, dict] | None = None,
    tables: dict[str, str] | None = None,
) -> list[str]:
    """Views whose SQL cannot run: one that names a stored table or the metadata table (`tables`, see
    stored_tables; by default those of the dashboard's own datasets), more than one statement, datasets in different
    stores, a parameter that is no declared filter or is written in a form its filter does not allow (a multi-select
    outside `IN`, a single value after `IN`, a date range used whole), and a single select or date range used with no
    default. A raw-row view must also run on a source that runs views and read none of the dashboard's datasets."""
    try:
        store_types = store_classes()
    except StoreConfigError:
        store_types = {}
    try:
        source_types = source_classes()
    except SourceConfigError:
        source_types = {}
    slug = dashboard.slug
    types = _filter_types(dashboard)
    bind_owner = {name: name for name in dashboard.filters}
    for name, decl in dashboard.filters.items():
        if decl.type == "date-range":
            bind_owner[f"{name}_from"] = bind_owner[f"{name}_to"] = name
    if tables is None:
        tables = stored_tables((slug, name) for name in dashboard.datasets)
    problems = []
    for view in dashboard.views.values():
        refused = named_stored_table(dashboard, view, tables)
        if refused is not None:
            problems.append(f"{slug}: {refused}")
            continue
        dialect: Dialect
        if view.source:
            raw_dialect, raw_problems = raw_view_dialect(dashboard, view, source_config or {}, source_types)
            problems += raw_problems
            if raw_dialect is None:
                continue
            dialect = raw_dialect
        else:
            store_dialect = view_store_dialect(dashboard, view, store_config, default_store, store_types)
            if isinstance(store_dialect, str):
                problems.append(f"{slug}: {store_dialect}")
                continue
            dialect = store_dialect
        if statement_count(view.sql, dialect) > 1:
            problems.append(f"{slug}: view {view.name} holds more than one statement")
            continue
        try:
            uses = scan(view.sql, dialect)
            whole = [u.name for u in uses if dashboard.filters.get(u.name) and u.name not in types]
            if whole:
                n = whole[0]
                raise ParamError(f":{n} is a date range; use :{n}_from and :{n}_to")
            translated = translate(view.sql, types, dialect)
        except ParamError as exc:
            problems.append(f"{slug}: view {view.name}: {exc}")
            continue
        reported = set()
        for bound in translated.names:
            owner = bind_owner.get(bound)
            if owner is None:
                continue
            decl = dashboard.filters[owner]
            single = decl.type == "date-range" or (decl.type == "select" and not decl.multiple)
            if single and decl.default is None and owner not in reported:
                reported.add(owner)
                problems.append(f"{slug}: view {view.name} uses :{bound}, but filter {owner} has no default")
    return problems


def row_filtered(access: Access, dashboards: dict[str, Dashboard]) -> list[tuple[Dashboard, str]]:
    """Each (dashboard, dataset) a row filter lists, in the order access.yml lists them."""
    out = []
    for row_filter in access.row_filters:
        for listed in row_filter.datasets:
            out += [
                (d, name) for d in dashboards.values() for name in d.datasets if listed in (name, f"{d.slug}/{name}")
            ]
    return out


def shadowing_problems(
    access: Access, dashboards: dict[str, Dashboard], stores: Stores, settings: Settings, store_config: dict[str, dict]
) -> list[str]:
    """Each store backing a row-filtered dataset on which a CTE does not hide the table it is named after (see
    Store.check_shadowing): row filters are unsupported there. The configured store itself answers: a warehouse
    store `validate --run` opened is asked directly, a DuckDB store through the in-memory stand-in (DuckDB probes in
    memory either way, so its file stays closed), and any other store is opened for the check and closed after."""
    names = {d.datasets[name].store: None for d, name in row_filtered(access, dashboards)}
    problems = []
    for name in names:
        store = stores.stores.get(name)
        if store is None:
            continue
        try:
            if isinstance(store, ValidationStore):
                reason = store.store.check_shadowing()
            elif store_config.get(name, {}).get("type") == "duckdb":
                reason = store.check_shadowing()
            else:
                opened = build_stores({name: store_config[name]}, root=settings.root, cache_dir=settings.cache_dir)
                try:
                    reason = opened[name].check_shadowing()
                finally:
                    opened[name].close()
        except (StoreError, StoreConfigError) as exc:
            reason = str(exc)
        except Exception as exc:
            reason = f"{type(exc).__name__}: {exc}"
        if reason is not None:
            problems.append(f"row_filters are unsupported on store {name}: {reason}")
    return problems


def row_filter_problems(
    access: Access, dashboards: dict[str, Dashboard], store_config: dict[str, dict], every_dashboard: bool
) -> list[str]:
    """Row filters that cannot hold: a listed name that is no dataset (see Access.unknown_row_datasets), a listed
    dataset served to the browser whole, and one on a store that cannot filter rows."""
    try:
        store_types = store_classes()
    except StoreConfigError:
        store_types = {}
    problems = access.unknown_row_datasets(dashboards, every_dashboard) + access.whole_row_datasets(dashboards)
    for row_filter in access.row_filters:
        where = f"row_filters.{row_filter.column}"
        for d, name in row_filtered(Access(row_filters=(row_filter,)), dashboards):
            dataset = d.datasets[name]
            if dataset.serve == "browser":
                continue
            kind = store_config.get(dataset.store, {}).get("type")
            cls = store_types.get(kind)
            if cls is not None and not cls.supports_row_filters:
                problems.append(
                    f"{d.slug}: {where} lists {name}, which is in store {dataset.store}, which cannot filter rows"
                )
    return problems


class CapturingNotifier(Notifier):
    """Keeps every message it is given, as (notifier name, message); sends nothing."""

    type = "capture"

    def __init__(self, name: str, sent: list[tuple[str, Message]]):
        super().__init__(name)
        self.sent = sent

    @classmethod
    def from_config(cls, name, options):
        return cls(name, [])

    def send(self, message: Message) -> dict:
        self.sent.append((self.name, message))
        return {"id": str(len(self.sent))}


def run_alerts(dashboard: Dashboard, stores: Stores, public_url: str) -> bool:
    """Evaluate each alert on the rows this run stored, with in-memory state and capturing notifiers; prints how many
    instances fire and the text of each message a first evaluation sends. For an alert with fire_after above 1, a
    first evaluation leaves the breaching instances pending: it prints them, then evaluates the same rows until
    they fire and prints the messages that sends. False when an alert is in error."""
    ok = True
    for alert in dashboard.alerts.values():
        sent: list[tuple[str, Message]] = []
        notifiers = {name: CapturingNotifier(name, sent) for name in alert.notify}
        states = MemoryStateStore()
        engine = AlertEngine({dashboard.slug: dashboard}, stores, states, notifiers, public_url)
        engine.evaluate(dashboard, alert)
        error = states.read_meta(dashboard.slug, alert.name)["error"]
        if error:
            print(f"  alert {alert.name}: error: {error}")
            ok = False
        else:
            instances = states.load_all(dashboard.slug, alert.name)
            firing = [s for s in instances.values() if s.state == FIRING]
            pending = {key: s for (_, _, key), s in instances.items() if s.state == PENDING}
            line = f"  alert {alert.name}: {len(firing)} firing"
            print(line + (f", {len(pending)} pending" if pending else ""))
            for key, state in sorted(pending.items()):
                print(f"    {key}: pending ({state.streak} of {alert.fire_after})")
            for _ in range(alert.fire_after - 1 if pending else 0):
                engine.evaluate(dashboard, alert)
        first = alert.notify[0]
        for name, message in sent:
            if name == first:
                print("\n".join("    " + line for line in message.text().splitlines()))
    return ok


def duration_text(delta: timedelta) -> str:
    """About how long `delta` is, in the largest whole unit: days, hours or minutes."""
    if delta >= timedelta(days=1):
        unit, size = "day", timedelta(days=1)
    elif delta >= timedelta(hours=1):
        unit, size = "hour", timedelta(hours=1)
    else:
        unit, size = "minute", timedelta(minutes=1)
    amount = max(1, round(delta / size))
    return f"{amount} {unit}" + ("s" if amount != 1 else "")


def alert_counts_text(dashboard: Dashboard, alert: Alert, at: datetime) -> str | None:
    """What an alert's fire_after and resolve_after above 1 mean in time, from the crons that lead to its
    evaluation; None when both are 1."""
    if alert.fire_after == 1 and alert.resolve_after == 1:
        return None
    cadence = alert_cadence(dashboard, alert, at)

    def about(count: int, what: str) -> str:
        return f" (about {duration_text(cadence * (count - 1))} {what})" if cadence else ""

    parts = []
    if alert.fire_after > 1:
        parts.append(
            f"fires after {alert.fire_after} scheduled refreshes in a row{about(alert.fire_after, 'of breaching')}"
        )
    if alert.resolve_after > 1:
        unit = "" if parts else " scheduled refreshes in a row"
        parts.append(f"resolves after {alert.resolve_after}{unit}{about(alert.resolve_after, 'clear')}")
    return f"  alert {alert.name}: " + "; ".join(parts)


class ValidationStore(Store):
    """A warehouse store as `validate --run` uses it: each dataset under the slug `dashsmith_validate__<slug>`, and
    drop_all removes every dataset written."""

    def __init__(self, store: Store):
        super().__init__(store.name)
        self.store = store
        self.type = store.type
        self.dialect = store.dialect
        self.supports_row_filters = store.supports_row_filters
        self.written: dict[tuple[str, str], None] = {}

    @classmethod
    def from_config(cls, name: str, options: dict[str, Any], *, root: Path, cache_dir: Path) -> Store:
        raise NotImplementedError("a ValidationStore wraps an open store")

    def _slug(self, slug: str) -> str:
        return VALIDATE_PREFIX + slug

    def stored_table(self, slug: str, dataset: str) -> str:
        return self.store.stored_table(self._slug(slug), dataset)

    def meta(self, slug: str, dataset: str) -> DatasetMeta | None:
        return self.store.meta(self._slug(slug), dataset)

    def rows(self, slug: str, dataset: str) -> list[dict] | None:
        return self.store.rows(self._slug(slug), dataset)

    def read(self, slug: str, dataset: str) -> dict[str, Any] | None:
        return self.store.read(self._slug(slug), dataset)

    def replace(self, slug: str, dataset: str, batches: Iterable[list[dict]], **kwargs: Any) -> DatasetMeta:
        self.written[(slug, dataset)] = None
        return self.store.replace(self._slug(slug), dataset, batches, **kwargs)

    def record_failure(self, slug: str, dataset: str, *, attempted_at: str, error: str) -> None:
        self.written[(slug, dataset)] = None
        self.store.record_failure(self._slug(slug), dataset, attempted_at=attempted_at, error=error)

    def restore(self, slug: str, dataset: str, meta: DatasetMeta, rows: list[dict] | None) -> None:
        self.written[(slug, dataset)] = None
        self.store.restore(self._slug(slug), dataset, meta, rows)

    def run_view(self, sql: str, params: Any, *, max_rows: int, timeout_s: float, label: str) -> ViewRows:
        return self.store.run_view(sql, params, max_rows=max_rows, timeout_s=timeout_s, label=label)

    def drop_all(self) -> bool:
        """Drop every dataset written; False, with a line on stderr for each, when some could not be dropped."""
        ok = True
        for slug, dataset in self.written:
            try:
                self.store.drop(self._slug(slug), dataset)
            except StoreError as exc:
                print(f"store '{self.name}': {self._slug(slug)}/{dataset} could not be dropped: {exc}", file=sys.stderr)
                ok = False
        self.written.clear()
        return ok

    def close(self) -> None:
        self.store.close()


def validation_stores(settings: Settings, store_config: dict[str, dict]) -> dict[str, Store]:
    """The stores `validate --run` writes into, by name: each warehouse store that can drop datasets, opened and
    wrapped in a ValidationStore, and one in-memory DuckDB for every other store."""
    types = store_classes()
    warehouse = {
        name: options
        for name, options in store_config.items()
        if options.get("type") != "duckdb"
        and options.get("type") in types
        and types[options["type"]].drop is not Store.drop
    }
    opened = build_stores(warehouse, root=settings.root, cache_dir=settings.cache_dir)
    try:
        memory = DuckDBStore.open(None, name="validate")
    except BaseException:
        for store in opened.values():
            store.close()
        raise
    return {name: ValidationStore(opened[name]) if name in opened else memory for name in store_config}


def run_dashboard(
    dashboard: Dashboard,
    sources,
    stores: Stores,
    results: dict[str, list[dict]] | None = None,
    required_columns: dict[tuple[str, str], frozenset[str]] | None = None,
) -> bool:
    """Every query on its source and every transform on those results, in run order, each stored in `stores`;
    prints one line each. The rows of each dataset that computed are put in `results`. A dataset whose rows lack
    one of its `required_columns` (the columns row filters read) fails."""
    required_columns = required_columns or {}
    results = {} if results is None else results
    ok = True
    for name, dataset in dashboard.datasets.items():
        started = time.monotonic()
        attempted_at = datetime.now(UTC).isoformat()
        try:
            if dataset.kind == "query":
                source = sources.get(dataset.source_name)
                if source is None:
                    raise QueryError(f"source '{dataset.source_name}' is not configured")
                rows = source.query(dataset.sql, f"validate/{dashboard.slug}/{name}")
            else:
                missing = [i for i in dataset.inputs if i not in results]
                if missing:
                    raise QueryError(f"inputs failed: {', '.join(missing)}")
                rows = dataset.build(**{i: results[i] for i in dataset.inputs})
                if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
                    raise QueryError(f"transform returned {type(rows).__name__}, not a list of dicts")
            stores.replace(
                dashboard.slug,
                name,
                [normalise_rows(rows)],
                attempted_at=attempted_at,
                source_hash=dataset.source_hash,
                started=started,
                required_columns=required_columns.get((dashboard.slug, name), frozenset()),
            )
        except Exception as exc:
            print(f"  FAIL {name}: {type(exc).__name__}: {exc}")
            stores.record_failure(dashboard.slug, name, attempted_at=attempted_at, error=str(exc))
            ok = False
            continue
        results[name] = rows
        cols = ", ".join(rows[0]) if rows else "-"
        where = "py" if dataset.kind == "python" else dataset.source_name
        print(f"  ok   {name} [{where}]: {len(rows)} rows in {time.monotonic() - started:.1f}s  ({cols})")
    return ok


def _view_line(name: str, error: str | None, rows: int, started: float) -> str:
    if error is not None:
        return f"  FAIL view {name}: {error}"
    return f"  ok   view {name}: {rows} rows in {time.monotonic() - started:.1f}s"


def run_views(dashboard: Dashboard, runner: ViewRunner) -> bool:
    """Every options view, as the filter values resolve to their defaults, then every other view with those values;
    prints one line each, with the full error text of a view that fails. An options view whose first column has
    another type than its filter's `value:` fails."""
    ok = True

    def options(name: str, so_far: dict):
        nonlocal ok
        decl = dashboard.filters[name]
        started = time.monotonic()
        result, listed = runner.run_options(dashboard, name, so_far, None, inline=True)
        error = result.detail or result.error
        found = listed.value_type if listed is not None else None
        if error is None and decl.value and found and found != decl.value:
            error = f"lists {found} values, but filter {name} declares value: {decl.value}"
        ok = ok and error is None
        print(_view_line(decl.options_view, error, len(result.rows), started))
        return listed

    values = resolve(dashboard.filters, [], options, runner.today(dashboard))
    for view in dashboard.views.values():
        if view.options_for or view.source:
            continue
        started = time.monotonic()
        result = runner.run_sync(dashboard, view.name, values, None)
        ok = ok and result.error is None
        print(_view_line(view.name, result.detail or result.error, len(result.rows), started))
    return ok


def validate(settings: Settings, slugs: list[str], run: bool = False) -> int:
    """0 when every dashboard (or the named ones) loads, its page reads only known datasets and views, its views
    can run, access.yml is valid and, with run, every dataset computes, every view runs and every alert evaluates.
    Prints who sees each space when the project has spaces or an access.yml."""
    store_config, default_store = effective_stores(settings)
    try:
        dashboards = load_all(
            settings.dashboards_dir,
            set(slugs) or None,
            set(settings.sources),
            settings.default_source,
            set(store_config),
            default_store,
        )
    except DashboardError as exc:
        print(exc, file=sys.stderr)
        return 1
    missing = set(slugs) - set(dashboards)
    if missing:
        print(f"no such dashboards: {sorted(missing)}", file=sys.stderr)
        return 1
    access_path = settings.root / "access.yml"
    try:
        spaces = load_spaces(settings.dashboards_dir)
        space_of = dashboard_spaces(settings.dashboards_dir)
        access = load_access(access_path, set(spaces), settings.auth.mode)
    except (DashboardError, AccessError) as exc:
        print(exc, file=sys.stderr)
        return 1

    problems = [p for d in dashboards.values() for p in page_problems(d)]
    tables = stored_tables((d.slug, name) for d in dashboards.values() for name in d.datasets)
    problems += [
        p for d in dashboards.values() for p in view_problems(d, store_config, default_store, settings.sources, tables)
    ]
    problems += row_filter_problems(access, dashboards, store_config, not slugs)
    problems += alert_problems(settings, dashboards)
    problems += agent_problems(settings)
    for p in problems:
        print(p, file=sys.stderr)
    ok = not problems
    sources = build_sources(settings.sources, strict=False) if run else {}
    stores = runner = None
    try:
        if run:
            stores = Stores.for_dashboards(validation_stores(settings, store_config), dashboards, default_store)
            runner = ViewRunner(
                stores,
                sources,
                access,
                workers=1,
                cache_entries=settings.view_cache_entries,
                cache_rows=settings.view_cache_rows,
                max_rows=settings.view_max_rows,
                timeout_s=settings.view_timeout_s,
            )
            for problem in shadowing_problems(access, dashboards, stores, settings, store_config):
                print(problem, file=sys.stderr)
                ok = False
        for d in dashboards.values():
            alerts = f", {len(d.alerts)} alerts" if d.alerts else ""
            print(f"{d.slug}: {len(d.datasets)} datasets{alerts}, refresh '{d.refresh}' {d.timezone}")
            for alert in d.alerts.values():
                counts = alert_counts_text(d, alert, datetime.now(UTC))
                if counts:
                    print(counts)
            if stores is not None and runner is not None:
                results: dict[str, list[dict]] = {}
                ok = run_dashboard(d, sources, stores, results, access.required_columns(dashboards)) and ok
                ok = run_views(d, runner) and ok
                ok = run_alerts(d, stores, settings.public_url) and ok
    except (StoreError, StoreConfigError) as exc:
        print(exc, file=sys.stderr)
        ok = False
    finally:
        if runner is not None:
            runner.close()
        if stores is not None:
            for store in {id(s): s for s in stores.stores.values()}.values():
                if isinstance(store, ValidationStore):
                    ok = store.drop_all() and ok
                store.close()
        for source in sources.values():
            source.close()
    if len(spaces) > 1 or access_path.exists():
        print("\n".join(access.describe(spaces, space_of)))
    return 0 if ok else 1
