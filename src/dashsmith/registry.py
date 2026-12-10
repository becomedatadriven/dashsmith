"""Dashboards on disk: one folder per dashboard under dashboards/, read once at startup."""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import inspect
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import timedelta
from pathlib import Path
from types import ModuleType
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from croniter import croniter

from dashsmith.alerting.lifecycle import parse_interval
from dashsmith.filters import check_declaration
from dashsmith.sql.compose import LEXERS
from dashsmith.sql.params import ParamError, scan

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
DATASET_RE = re.compile(r"^[a-z][a-z0-9_]{0,62}$")
ALERT_RE = DATASET_RE
ALLOWED_KEYS = {"title", "description", "owner", "refresh", "timezone", "datasets", "alerts", "filters", "views"}
DATASET_KEYS = {"description", "stale_after_hours", "refresh", "sources", "store", "serve"}
SERVE_MODES = ("browser", "query")
VIEW_KEYS = {"description", "max_rows", "timeout", "source", "max_per_minute"}
FILTER_KEYS = {"type", "multiple", "value", "values", "options", "default", "label"}
FILTER_TYPES = ("select", "date-range", "date", "number", "text")
FILTER_VALUE_TYPES = ("int", "float", "string", "date")
DEFAULT_MAX_PER_MINUTE = 10
# The views a page names: dash.view('<name>').
VIEW_REF = re.compile(r"""dash\.view\(\s*['"]([A-Za-z0-9_]+)['"]""")
# Staging tables are named <stored table>__staging, so no dataset name may end in it.
STAGING_SUFFIX = "__staging"
ALERT_KEYS = {"notify", "owners", "remind_every", "description", "fire_after", "resolve_after"}
# The largest fire_after and resolve_after.
MAX_ALERT_COUNT = 100
DEFAULT_REMIND_EVERY = "24h"
SPACE_KEYS = {"title", "description", "order"}
DEFAULT_STALE_AFTER_HOURS = 30
# The space of dashboards that sit directly under dashboards/.
DEFAULT_SPACE = "default"
DEFAULT_SPACE_ORDER = 100


class DashboardError(ValueError):
    pass


@dataclass(frozen=True)
class Dataset:
    """A query run on one of the project's data sources, or a Python transform of other datasets."""

    name: str
    # "query" (queries/<name>.sql or queries/<name>.<source>.sql) or "python" (transforms/<name>.py)
    kind: str
    # The query text, or the transform's source code.
    source: str
    description: str
    stale_after_hours: float
    # Cron: the dataset's own, or the dashboard's, read in `timezone`.
    refresh: str
    inputs: tuple[str, ...] = ()
    build: Callable[..., list[dict]] | None = None
    # For a query: the name of the source in dashsmith.yml it runs on.
    source_name: str = ""
    # The IANA time zone the cron is read in.
    timezone: str = "UTC"
    # The name of the store in dashsmith.yml that holds the dataset's rows.
    store: str = "local"
    # "browser": the page downloads the rows. "query": the rows stay on the server and views read them.
    serve: str = "browser"

    @property
    def sql(self) -> str:
        return self.source if self.kind == "query" else ""

    @property
    def source_hash(self) -> str:
        return hashlib.sha256(self.source.encode()).hexdigest()[:16]


@dataclass(frozen=True)
class Alert:
    """A Python check over some of a dashboard's datasets (alerts/<name>.py) and where its messages go."""

    name: str
    title: str
    inputs: tuple[str, ...]
    # Returns what is firing now: one dict per instance, with `key` and `summary`.
    check: Callable[..., list[dict]]
    # True when `check` declares a keyword-only `now`.
    takes_now: bool
    # Notifier names from dashsmith.yml.
    notify: tuple[str, ...]
    # Emails mentioned in FIRING and reminder messages.
    owners: tuple[str, ...] = ()
    # The STILL FIRING cadence; None sends no reminders.
    remind_every: timedelta | None = timedelta(hours=24)
    # The file that defines `check` and the line of its definition; None when `check` has no source lines
    # (a functools.partial, a callable object), and the file is then alerts/<name>.py.
    source_file: Path | None = None
    source_line: int | None = None
    # What the alert checks and when it fires, for people who don't read the code: `description` in
    # dashboard.yml, else the docstring of alerts/<name>.py; "" with neither. Blank lines separate paragraphs.
    description: str = ""
    # Consecutive scheduled evaluations an instance must breach before [FIRING], and be clear before [RESOLVED].
    fire_after: int = 1
    resolve_after: int = 1
    # True when `check` declares a keyword-only `firing`: the keys of the instances firing or recovering.
    takes_firing: bool = False


@dataclass(frozen=True)
class View:
    """views/<name>.sql: a query over the dashboard's `serve: query` datasets, run per request with the page's
    filter values bound; views/<name>.py may reshape its rows."""

    name: str
    sql: str
    max_rows: int | None = None
    timeout_s: float | None = None
    # A raw-row view runs its SQL on this source; empty for a view over the stored datasets.
    source: str = ""
    max_per_minute: int = DEFAULT_MAX_PER_MINUTE
    # build(rows, params) -> rows
    build: Callable[[list[dict], dict], list[dict]] | None = None
    description: str = ""
    # The filter this view lists the options of; empty for any other view.
    options_for: str = ""


@dataclass(frozen=True)
class FilterDecl:
    """One filter of the standard filter bar, declared under `filters:` in dashboard.yml."""

    name: str
    type: str
    multiple: bool = False
    # The bound type: int, float, string or date; None takes it from the options view, else string.
    value: str | None = None
    values: tuple | None = None
    options_view: str = ""
    default: Any = None
    label: str = ""


@dataclass(frozen=True)
class Space:
    """A group of dashboards: a folder under dashboards/ whose subfolders are dashboards."""

    name: str
    title: str
    description: str = ""
    order: int = DEFAULT_SPACE_ORDER


@dataclass(frozen=True)
class Dashboard:
    slug: str
    title: str
    description: str
    owner: str
    refresh: str
    page: str
    # The IANA time zone every cron of the dashboard is read in.
    timezone: str = "UTC"
    # In run order: every dataset comes after the ones it reads.
    datasets: dict[str, Dataset] = field(default_factory=dict)
    space: str = DEFAULT_SPACE
    alerts: dict[str, Alert] = field(default_factory=dict)
    # In declaration order: dashboard.yml's `views:` first, then the remaining views/*.sql by name.
    views: dict[str, View] = field(default_factory=dict)
    # In display order.
    filters: dict[str, FilterDecl] = field(default_factory=dict)

    def downstream(self, names: set[str]) -> set[str]:
        """names plus every transform that reads them, directly or through other transforms."""
        out = set(names)
        for name, dataset in self.datasets.items():
            if out.intersection(dataset.inputs):
                out.add(name)
        return out


def _import(slug: str, path: Path, package: str) -> ModuleType:
    """Import a .py file as a submodule of `package`, one package per dashboard and folder, so relative imports
    of the folder's `_*.py` helpers work."""
    if package not in sys.modules:
        spec = importlib.util.spec_from_file_location(
            package, path.parent / "__init__.py", submodule_search_locations=[str(path.parent)]
        )
        module = importlib.util.module_from_spec(spec)
        sys.modules[package] = module
        if (path.parent / "__init__.py").is_file():
            spec.loader.exec_module(module)
    name = f"{package}.{path.stem}"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except Exception as exc:
        where = f"{path.parent.name}/{path.name}"
        raise DashboardError(f"{slug}: {where} fails to import: {type(exc).__name__}: {exc}") from exc
    return module


def _inputs(module: ModuleType) -> tuple[str, ...] | None:
    inputs = getattr(module, "INPUTS", None)
    if not isinstance(inputs, list | tuple) or not inputs or not all(isinstance(i, str) for i in inputs):
        return None
    return tuple(inputs)


def load_transform(slug: str, path: Path) -> tuple[tuple[str, ...], Callable[..., list[dict]]]:
    """Import transforms/<name>.py as part of a package per dashboard, so `from ._common import x` works."""
    module = _import(slug, path, "dashsmith_transforms_" + slug.replace("-", "_"))
    inputs = _inputs(module)
    build = getattr(module, "build", None)
    if inputs is None:
        raise DashboardError(f"{slug}: transforms/{path.name} needs INPUTS, a non-empty list of dataset names")
    if not callable(build):
        raise DashboardError(f"{slug}: transforms/{path.name} needs a build(**inputs) function")
    return inputs, build


def load_alert(slug: str, path: Path, entry: object, datasets: dict[str, Dataset]) -> Alert:
    """alerts/<name>.py, imported like a transform, with its routing from dashboard.yml's `alerts:` entry."""
    name = path.stem
    where = f"alerts/{path.name}"
    if not isinstance(entry, dict):
        raise DashboardError(f"{slug}: alerts.{name} in dashboard.yml must be a mapping with 'notify'")
    unknown = set(entry) - ALERT_KEYS
    if unknown:
        raise DashboardError(
            f"{slug}: unknown keys for alert {name}: {sorted(unknown)} (allowed: {sorted(ALERT_KEYS)})"
        )
    notify = entry.get("notify")
    if not isinstance(notify, list) or not notify or not all(isinstance(n, str) and n.strip() for n in notify):
        raise DashboardError(f"{slug}: alert {name} needs 'notify', a non-empty list of notifier names")
    owners = entry.get("owners") or []
    if not isinstance(owners, list) or not all(isinstance(o, str) and o.strip() for o in owners):
        raise DashboardError(f"{slug}: 'owners' of alert {name} must be a list of emails")
    remind = entry.get("remind_every", DEFAULT_REMIND_EVERY)
    if not isinstance(remind, str):
        raise DashboardError(f"{slug}: remind_every of alert {name} must be like 30m, 4h, 1d or never")
    try:
        remind_every = parse_interval(remind)
    except ValueError as exc:
        raise DashboardError(f"{slug}: remind_every of alert {name}: {exc}") from exc
    description = entry.get("description")
    if description is not None and (not isinstance(description, str) or not description.strip()):
        raise DashboardError(f"{slug}: description of alert {name} must be a non-empty string")
    fire_after = _alert_count(slug, name, entry, "fire_after")
    resolve_after = _alert_count(slug, name, entry, "resolve_after")

    module = _import(slug, path, "dashsmith_alerts_" + slug.replace("-", "_"))
    inputs = _inputs(module)
    check = getattr(module, "check", None)
    if inputs is None:
        raise DashboardError(f"{slug}: {where} needs INPUTS, a non-empty list of dataset names")
    if not callable(check):
        raise DashboardError(f"{slug}: {where} needs a check(**inputs) function")
    unknown_inputs = [i for i in inputs if i not in datasets]
    if unknown_inputs:
        raise DashboardError(f"{slug}: alert {name} reads unknown datasets: {unknown_inputs}")
    for i in inputs:
        if datasets[i].serve == "query":
            raise DashboardError(f"{slug}: alert {name} reads serve: query dataset {i}; alerts read browser datasets")
    title = getattr(module, "TITLE", None)
    if title is None:
        title = name.replace("_", " ").capitalize()
    elif not isinstance(title, str) or not title.strip():
        raise DashboardError(f"{slug}: TITLE in {where} must be a non-empty string")
    try:
        parameters = inspect.signature(check).parameters
    except (TypeError, ValueError):
        parameters = {}
    source_file, source_line = _source(check, path)
    if description is None:
        # The module's docstring, never check's: that one is for whoever maintains the code.
        description = module.__doc__ if isinstance(module.__doc__, str) else ""
    return Alert(
        name=name,
        title=title.strip(),
        inputs=inputs,
        check=check,
        takes_now=_keyword_only(parameters, "now"),
        notify=tuple(n.strip() for n in notify),
        owners=tuple(o.strip() for o in owners),
        remind_every=remind_every,
        source_file=source_file,
        source_line=source_line,
        description=inspect.cleandoc(description).strip(),
        fire_after=fire_after,
        resolve_after=resolve_after,
        takes_firing=_keyword_only(parameters, "firing"),
    )


def _keyword_only(parameters, name: str) -> bool:
    parameter = parameters.get(name)
    return parameter is not None and parameter.kind is inspect.Parameter.KEYWORD_ONLY


def _alert_count(slug: str, name: str, entry: dict, key: str) -> int:
    """`fire_after` or `resolve_after` of an alert entry: a count of evaluations, 1 when absent."""
    if key not in entry:
        return 1
    value = entry[key]
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_ALERT_COUNT:
        raise DashboardError(
            f"{slug}: {key} of alert {name} counts scheduled refreshes of its inputs: a whole number from 1 to "
            f"{MAX_ALERT_COUNT}, not {value!r} (a duration such as 30m is not accepted)"
        )
    return value


def _source(func: Callable, fallback: Path) -> tuple[Path, int | None]:
    """The file that defines func and the line its definition starts on, or (fallback, None) when inspect finds
    no source for it."""
    try:
        file = inspect.getsourcefile(func)
        _, line = inspect.getsourcelines(func)
    except (OSError, TypeError):
        return fallback.resolve(), None
    if not file:
        return fallback.resolve(), None
    return Path(file).resolve(), line


def load_alerts(slug: str, folder: Path, entries: object, datasets: dict[str, Dataset]) -> dict[str, Alert]:
    """Every alerts/<name>.py with its `alerts:` entry; a file without an entry, or an entry without a file, is an
    error. Files starting with "_" are helpers the alerts import."""
    entries = entries or {}
    if not isinstance(entries, dict):
        raise DashboardError(f"{slug}: 'alerts' must map alert names to their routing")
    alert_dir = folder / "alerts"
    files = sorted(p for p in alert_dir.glob("*.py") if not p.name.startswith("_")) if alert_dir.is_dir() else []
    alerts: dict[str, Alert] = {}
    for path in files:
        name = path.stem
        if not ALERT_RE.match(name):
            raise DashboardError(f"{slug}: alerts/{path.name} must be named like snake_case.py")
        if name not in entries:
            raise DashboardError(
                f"{slug}: alerts/{path.name} has no entry under 'alerts' in dashboard.yml, so it would tell no one; "
                f"add alerts: {{{name}: {{notify: [<notifier>]}}}}"
            )
        alerts[name] = load_alert(slug, path, entries[name], datasets)
    missing = sorted(set(entries) - set(alerts))
    if missing:
        raise DashboardError(
            f"{slug}: dashboard.yml routes alerts with no alerts/<name>.py: "
            + ", ".join(f"no alerts/{n}.py" for n in missing)
        )
    return alerts


def _view_settings(slug: str, name: str, entry: object) -> dict:
    if entry is None:
        return {}
    if not isinstance(entry, dict):
        raise DashboardError(f"{slug}: views.{name} in dashboard.yml must be a mapping")
    unknown = set(entry) - VIEW_KEYS
    if unknown:
        raise DashboardError(f"{slug}: unknown keys for view {name}: {sorted(unknown)} (allowed: {sorted(VIEW_KEYS)})")
    out: dict = {}
    for key in ("max_rows", "max_per_minute"):
        if key in entry:
            if isinstance(entry[key], bool) or not isinstance(entry[key], int) or entry[key] < 1:
                raise DashboardError(f"{slug}: {key} of view {name} must be a positive integer")
            out[key] = entry[key]
    if "timeout" in entry:
        t = entry["timeout"]
        if isinstance(t, bool) or not isinstance(t, int | float) or t <= 0:
            raise DashboardError(f"{slug}: timeout of view {name} must be a positive number of seconds")
        out["timeout_s"] = float(t)
    for key in ("description", "source"):
        if key in entry:
            if not isinstance(entry[key], str):
                raise DashboardError(f"{slug}: {key} of view {name} must be a string")
            out[key] = entry[key].strip()
    return out


def load_views(slug: str, folder: Path, entries: object) -> dict[str, View]:
    """views/<name>.sql with its optional views/<name>.py and its `views:` settings in dashboard.yml. Files starting
    with "_" are helpers the views import."""
    entries = entries or {}
    if not isinstance(entries, dict):
        raise DashboardError(f"{slug}: 'views' must map view names to their settings")
    view_dir = folder / "views"
    sql_files = {p.stem: p for p in view_dir.glob("*.sql")} if view_dir.is_dir() else {}
    py_files = {p.stem: p for p in view_dir.glob("*.py") if not p.name.startswith("_")} if view_dir.is_dir() else {}
    for name in sorted(py_files):
        if name not in sql_files:
            raise DashboardError(f"{slug}: views/{name}.py has no views/{name}.sql")
    for name in entries:
        if name not in sql_files:
            raise DashboardError(f"{slug}: views.{name} in dashboard.yml has no views/{name}.sql")
    views: dict[str, View] = {}
    for name in [*entries, *sorted(set(sql_files) - set(entries))]:
        path = sql_files[name]
        if not DATASET_RE.match(name):
            raise DashboardError(f"{slug}: views/{path.name} must be named like snake_case.sql")
        sql = path.read_text().strip().rstrip(";").strip()
        if not sql:
            raise DashboardError(f"{slug}: views/{path.name} is empty")
        build = None
        if name in py_files:
            module = _import(slug, py_files[name], "dashsmith_views_" + slug.replace("-", "_"))
            build = getattr(module, "build", None)
            if not callable(build):
                raise DashboardError(f"{slug}: views/{name}.py needs a build(rows, params) function")
        views[name] = View(name=name, sql=sql, build=build, **_view_settings(slug, name, entries.get(name)))
    return views


def load_filters(slug: str, entries: object, views: dict[str, View]) -> dict[str, FilterDecl]:
    """The `filters:` of dashboard.yml, in display order."""
    entries = entries or {}
    if not isinstance(entries, dict):
        raise DashboardError(f"{slug}: 'filters' must map filter names to their declarations")
    filters: dict[str, FilterDecl] = {}
    for name, entry in entries.items():
        if isinstance(name, str) and name.startswith("__"):
            raise DashboardError(f"{slug}: filter name {name} starts with '__', which is kept for internal bind names")
        if not isinstance(name, str) or not DATASET_RE.match(name):
            raise DashboardError(f"{slug}: filter name {name!r} must be snake_case")
        if not isinstance(entry, dict):
            raise DashboardError(f"{slug}: filter {name} in dashboard.yml must be a mapping with 'type'")
        unknown = set(entry) - FILTER_KEYS
        if unknown:
            raise DashboardError(
                f"{slug}: unknown keys for filter {name}: {sorted(unknown)} (allowed: {sorted(FILTER_KEYS)})"
            )
        kind = entry.get("type")
        if kind not in FILTER_TYPES:
            raise DashboardError(f"{slug}: type of filter {name} must be one of {list(FILTER_TYPES)}")
        multiple = entry.get("multiple", False)
        if not isinstance(multiple, bool):
            raise DashboardError(f"{slug}: multiple of filter {name} must be true or false")
        value = entry.get("value")
        if value is not None and value not in FILTER_VALUE_TYPES:
            raise DashboardError(f"{slug}: value of filter {name} must be one of {list(FILTER_VALUE_TYPES)}")
        values = entry.get("values")
        if values is not None and (not isinstance(values, list) or not values):
            raise DashboardError(f"{slug}: values of filter {name} must be a non-empty list")
        options = entry.get("options")
        options_view = ""
        if options is not None:
            if not isinstance(options, dict) or set(options) != {"view"} or not isinstance(options["view"], str):
                raise DashboardError(f"{slug}: options of filter {name} must be {{view: <view name>}}")
            options_view = options["view"]
            if options_view not in views:
                raise DashboardError(
                    f"{slug}: filter {name}: options view {options_view} has no views/{options_view}.sql"
                )
        if options_view and kind != "select":
            raise DashboardError(f"{slug}: filter {name} is not a select and cannot have options")
        if kind == "select" and values is None and not options_view:
            raise DashboardError(f"{slug}: filter {name} is a select and needs 'values' or 'options'")
        label = entry.get("label", "")
        if not isinstance(label, str):
            raise DashboardError(f"{slug}: label of filter {name} must be a string")
        decl = FilterDecl(
            name=name,
            type=kind,
            multiple=multiple,
            value=value,
            values=tuple(values) if values is not None else None,
            options_view=options_view,
            default=entry.get("default"),
            label=label.strip(),
        )
        problem = check_declaration(decl)
        if problem:
            raise DashboardError(f"{slug}: {problem}")
        filters[name] = decl
    _check_options_views(slug, filters, views)
    ranges = {n for n, f in filters.items() if f.type == "date-range"}
    for name in filters:
        for r in sorted(ranges):
            if name in (f"{r}_from", f"{r}_to"):
                raise DashboardError(
                    f"{slug}: filter {name} collides with the bind names of date-range '{r}' "
                    f"({r}_from, {r}_to); rename it"
                )
    return filters


def _check_options_views(slug: str, filters: dict[str, FilterDecl], views: dict[str, View]) -> None:
    """Each options view belongs to one filter and may use only the filters declared before it. Its parameters are
    those any lexer in LEXERS finds, since the store that runs it is not known here."""
    owner: dict[str, str] = {}
    position = {name: i for i, name in enumerate(filters)}
    bind_owner = {name: name for name in filters}
    for name, decl in filters.items():
        if decl.type == "date-range":
            bind_owner[f"{name}_from"] = bind_owner[f"{name}_to"] = name
    for name, decl in filters.items():
        if not decl.options_view:
            continue
        if decl.options_view in owner:
            raise DashboardError(
                f"{slug}: filters {owner[decl.options_view]} and {name} both use options view {decl.options_view}"
            )
        owner[decl.options_view] = name
        uses = []
        for dialect in LEXERS:
            with contextlib.suppress(ParamError):
                uses += scan(views[decl.options_view].sql, dialect)
        for use in uses:
            used = bind_owner.get(use.name)
            if used is None or position[used] < position[name]:
                continue
            reason = "its own value" if used == name else "declared after it"
            raise DashboardError(f"{slug}: options view of {name} uses :{use.name}, {reason}")


def run_order(slug: str, datasets: dict[str, Dataset]) -> dict[str, Dataset]:
    """The datasets sorted so each comes after its inputs; unknown inputs and cycles are errors."""
    for dataset in datasets.values():
        unknown = [i for i in dataset.inputs if i not in datasets]
        if unknown:
            raise DashboardError(f"{slug}: transform {dataset.name} reads unknown datasets: {unknown}")
    ordered: dict[str, Dataset] = {}
    visiting: set[str] = set()

    def visit(name: str, chain: tuple[str, ...]) -> None:
        if name in ordered:
            return
        if name in visiting:
            raise DashboardError(f"{slug}: transforms read each other in a loop: {' -> '.join(chain + (name,))}")
        visiting.add(name)
        for i in datasets[name].inputs:
            visit(i, chain + (name,))
        visiting.discard(name)
        ordered[name] = datasets[name]

    for name in datasets:
        visit(name, ())
    return ordered


def load_dashboard(
    folder: Path,
    sources: set[str] | None = None,
    default_source: str = "",
    space: str = DEFAULT_SPACE,
    stores: set[str] | None = None,
    default_store: str = "local",
) -> Dashboard:
    """One dashboard folder. A query file names its source as queries/<name>.<source>.sql; a plain
    queries/<name>.sql runs on default_source. With `sources` given, a query naming another source is an error.
    A dataset is stored on its `store`, else on default_store; with `stores` given, naming another is an error."""
    slug = folder.name
    if not SLUG_RE.match(slug):
        raise DashboardError(f"{slug}: folder name must be lowercase letters, digits and dashes")

    meta_path = folder / "dashboard.yml"
    if not meta_path.is_file():
        raise DashboardError(f"{slug}: dashboard.yml is missing")
    meta = yaml.safe_load(meta_path.read_text()) or {}
    if not isinstance(meta, dict):
        raise DashboardError(f"{slug}: dashboard.yml must be a mapping")
    unknown = set(meta) - ALLOWED_KEYS
    if unknown:
        raise DashboardError(f"{slug}: unknown keys in dashboard.yml: {sorted(unknown)}")
    for key in ("title", "owner", "refresh"):
        if not isinstance(meta.get(key), str) or not meta[key].strip():
            raise DashboardError(f"{slug}: dashboard.yml needs a non-empty '{key}'")
    if not croniter.is_valid(meta["refresh"]):
        raise DashboardError(f"{slug}: refresh '{meta['refresh']}' is not a 5-field cron expression")
    timezone = str(meta.get("timezone") or "UTC").strip()
    try:
        ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise DashboardError(
            f"{slug}: timezone '{timezone}' is not an IANA time zone, e.g. America/Los_Angeles"
        ) from exc

    page_path = folder / "index.html"
    if not page_path.is_file():
        raise DashboardError(f"{slug}: index.html is missing")

    query_dir = folder / "queries"
    sql_files = sorted(query_dir.glob("*.sql")) if query_dir.is_dir() else []
    if not sql_files:
        raise DashboardError(f"{slug}: queries/ needs at least one .sql file")

    overrides = meta.get("datasets") or {}
    if not isinstance(overrides, dict):
        raise DashboardError(f"{slug}: 'datasets' must map dataset names to settings")

    transform_dir = folder / "transforms"
    # Files starting with "_" are helpers the transforms import, not datasets.
    transform_files = (
        sorted(p for p in transform_dir.glob("*.py") if not p.name.startswith("_")) if transform_dir.is_dir() else []
    )

    datasets: dict[str, Dataset] = {}
    described: set[str] = set()
    for path in sql_files + transform_files:
        name = path.stem
        extra = overrides.get(name.partition(".")[0]) or {}
        if not isinstance(extra, dict):
            raise DashboardError(f"{slug}: the settings of dataset {name} must be a mapping")
        fan_out = extra.get("sources")
        # (dataset name, source) pairs this file makes: one, or one per source listed under `sources`.
        targets: list[tuple[str, str]]
        if path.suffix == ".py":
            kind = "python"
            if fan_out is not None:
                raise DashboardError(f"{slug}: transform {name} runs on no source; 'sources' is for queries")
            targets = [(name, "")]
        else:
            kind = "query"
            name, _, named_source = name.partition(".")
            if fan_out is not None:
                if named_source:
                    raise DashboardError(
                        f"{slug}: {path.name} names its source and dashboard.yml lists sources for it; "
                        f"keep one: queries/{name}.sql with 'sources', or one file per source"
                    )
                if not isinstance(fan_out, list) or not fan_out or not all(isinstance(s, str) for s in fan_out):
                    raise DashboardError(f"{slug}: 'sources' of dataset {name} must be a list of source names")
                targets = [(f"{name}_{s}", s) for s in fan_out]
            else:
                source_name = named_source or default_source
                if not source_name:
                    raise DashboardError(
                        f"{slug}: {path.name} names no source and dashsmith.yml sets no default_source; "
                        f"name it {name}.<source>.sql"
                    )
                targets = [(name, source_name)]
            for _, source_name in targets:
                if sources is not None and source_name not in sources:
                    raise DashboardError(
                        f"{slug}: {path.name} runs on source '{source_name}', which dashsmith.yml does not define "
                        f"(sources: {sorted(sources)})"
                    )
        if not DATASET_RE.match(name):
            raise DashboardError(f"{slug}: {path.parent.name}/{path.name} must be named like snake_case{path.suffix}")
        described.add(name)
        serve = extra.get("serve", "browser")
        if serve not in SERVE_MODES:
            raise DashboardError(f"{slug}: serve of dataset {name} must be browser or query, not {serve!r}")
        if serve == "query" and kind == "python":
            raise DashboardError(f"{slug}: transform {name} cannot be serve: query; transforms run in the browser path")
        for target, _ in targets:
            if not DATASET_RE.match(target):
                raise DashboardError(f"{slug}: dataset {target} of {path.name} is not snake_case: rename the source")
            if target.endswith(STAGING_SUFFIX):
                raise DashboardError(f"{slug}: dataset {target} must not end in {STAGING_SUFFIX}; the name is reserved")
            if target in datasets:
                raise DashboardError(f"{slug}: two files make dataset {target}")
        inputs: tuple[str, ...] = ()
        build = None
        if kind == "query":
            source = path.read_text().strip().rstrip(";").strip()
            if not source:
                raise DashboardError(f"{slug}: {path.name} is empty")
            if re.search(r"\bFORMAT\s+\w+\s*$", source, re.IGNORECASE):
                raise DashboardError(f"{slug}: {path.name} must not set FORMAT; the app reads JSON")
        else:
            source = path.read_text()
            inputs, build = load_transform(slug, path)
        unknown = set(extra) - DATASET_KEYS
        if unknown:
            raise DashboardError(f"{slug}: unknown keys for dataset {name}: {sorted(unknown)}")
        store = extra.get("store", default_store)
        if not isinstance(store, str) or not store:
            raise DashboardError(f"{slug}: 'store' of dataset {name} must be the name of a store")
        if stores is not None and store not in stores:
            raise DashboardError(
                f"{slug}: dataset {name} is on store '{store}', which dashsmith.yml does not define "
                f"(stores: {sorted(stores)})"
            )
        refresh = str(extra.get("refresh", meta["refresh"])).strip()
        if not croniter.is_valid(refresh):
            raise DashboardError(f"{slug}: refresh '{refresh}' of dataset {name} is not a 5-field cron expression")
        for target, source_name in targets:
            datasets[target] = Dataset(
                name=target,
                kind=kind,
                source=source,
                description=str(extra.get("description", "")),
                stale_after_hours=float(extra.get("stale_after_hours", DEFAULT_STALE_AFTER_HOURS)),
                refresh=refresh,
                inputs=inputs,
                build=build,
                source_name=source_name,
                timezone=timezone,
                store=store,
                serve=serve,
            )
    missing = set(overrides) - described
    if missing:
        raise DashboardError(f"{slug}: dashboard.yml describes datasets with no query or transform: {sorted(missing)}")
    datasets = run_order(slug, datasets)
    for dataset in datasets.values():
        for i in dataset.inputs:
            if datasets[i].serve == "query":
                raise DashboardError(f"{slug}: transform {dataset.name} reads serve: query dataset {i}")
    views = load_views(slug, folder, meta.get("views"))
    filters = load_filters(slug, meta.get("filters"), views)
    for f in filters.values():
        if f.options_view:
            views[f.options_view] = replace(views[f.options_view], options_for=f.name)
    alerts = load_alerts(slug, folder, meta.get("alerts"), datasets)

    return Dashboard(
        slug=slug,
        title=meta["title"].strip(),
        description=str(meta.get("description", "")).strip(),
        owner=meta["owner"].strip(),
        refresh=meta["refresh"].strip(),
        page=page_path.read_text(),
        datasets=datasets,
        timezone=timezone,
        space=space,
        alerts=alerts,
        views=views,
        filters=filters,
    )


def _visible_dirs(folder: Path) -> list[Path]:
    """Subfolders other than hidden (".") and draft ("_") ones, sorted by name."""
    return sorted(p for p in folder.iterdir() if p.is_dir() and not p.name.startswith((".", "_")))


def _discover(root: Path) -> tuple[list[tuple[Path, str]], list[Path], list[str]]:
    """The (folder, space) of every dashboard under root, the space folders, and every layout problem.

    A top-level folder holding dashboard.yml is a dashboard in the default space; one holding index.html or
    queries/ but no dashboard.yml is a dashboard missing its dashboard.yml; any other top-level folder is a space
    whose subfolders are dashboards."""
    if not root.is_dir():
        raise DashboardError(f"{root}: the dashboards folder does not exist")
    found: list[tuple[Path, str]] = []
    space_folders: list[Path] = []
    errors: list[str] = []
    for folder in _visible_dirs(root):
        is_dashboard = (folder / "dashboard.yml").is_file()
        if folder.name == DEFAULT_SPACE:
            errors.append(f"{folder}: the name '{DEFAULT_SPACE}' is reserved for dashboards outside any space")
        elif is_dashboard:
            found.append((folder, DEFAULT_SPACE))
        elif (folder / "index.html").is_file() or (folder / "queries").is_dir():
            # A dashboard's files without its dashboard.yml: a dashboard, not a space.
            errors.append(f"{folder.name}: dashboard.yml is missing")
        elif not SLUG_RE.match(folder.name):
            errors.append(f"{folder.name}: space folder name must be lowercase letters, digits and dashes")
        else:
            space_folders.append(folder)
            children = _visible_dirs(folder)
            if not children:
                errors.append(f"{folder.name}: space has no dashboard folders")
            for child in children:
                if (child / "dashboard.yml").is_file():
                    found.append((child, folder.name))
                else:
                    errors.append(
                        f"{child}: dashboard.yml is missing (folders in space '{folder.name}' are dashboards)"
                    )
    seen: dict[str, Path] = {}
    for folder, _ in found:
        if folder.name in seen:
            errors.append(f"{folder.name}: two dashboards share this slug: {seen[folder.name]} and {folder}")
        seen.setdefault(folder.name, folder)
    return found, space_folders, errors


def _load_space(folder: Path) -> Space:
    name = folder.name
    title = name.replace("-", " ").capitalize()
    description = ""
    order = DEFAULT_SPACE_ORDER
    meta_path = folder / "space.yml"
    if meta_path.is_file():
        meta = yaml.safe_load(meta_path.read_text()) or {}
        if not isinstance(meta, dict):
            raise DashboardError(f"{name}: space.yml must be a mapping")
        unknown = set(meta) - SPACE_KEYS
        if unknown:
            raise DashboardError(f"{name}: unknown keys in space.yml: {sorted(unknown)}")
        if "title" in meta:
            if not isinstance(meta["title"], str) or not meta["title"].strip():
                raise DashboardError(f"{name}: space.yml 'title' must be a non-empty string")
            title = meta["title"].strip()
        description = str(meta.get("description") or "").strip()
        if "order" in meta:
            if isinstance(meta["order"], bool) or not isinstance(meta["order"], int):
                raise DashboardError(f"{name}: space.yml 'order' must be an integer")
            order = meta["order"]
    return Space(name, title, description, order)


def load_spaces(root: Path) -> dict[str, Space]:
    """The default space plus one per space folder, ordered by (order, title); every problem is reported."""
    _, space_folders, errors = _discover(root)
    spaces = [Space(DEFAULT_SPACE, "Default", "", 0)]
    for folder in space_folders:
        try:
            spaces.append(_load_space(folder))
        except DashboardError as exc:
            errors.append(str(exc))
    if errors:
        raise DashboardError("\n".join(errors))
    return {s.name: s for s in sorted(spaces, key=lambda s: (s.order, s.title.lower()))}


def dashboard_spaces(root: Path) -> dict[str, str]:
    """The space of every dashboard under root, by slug, from the folder layout alone: no dashboard is read."""
    found, _, errors = _discover(root)
    if errors:
        raise DashboardError("\n".join(errors))
    return {folder.name: space for folder, space in found}


def load_all(
    root: Path,
    only: set[str] | None = None,
    sources: set[str] | None = None,
    default_source: str = "",
    stores: set[str] | None = None,
    default_store: str = "local",
) -> dict[str, Dashboard]:
    """Every dashboard under root (in its space), or the named slugs; any invalid folder fails the whole load."""
    found, _, errors = _discover(root)
    dashboards: dict[str, Dashboard] = {}
    for folder, space in found:
        if only and folder.name not in only:
            continue
        try:
            dashboards[folder.name] = load_dashboard(folder, sources, default_source, space, stores, default_store)
        except DashboardError as exc:
            errors.append(str(exc))
    if errors:
        raise DashboardError("\n".join(errors))
    return dashboards
