"""Dashboards on disk: one folder per dashboard under dashboards/, read once at startup."""

from __future__ import annotations

import hashlib
import importlib.util
import inspect
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from types import ModuleType
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from croniter import croniter

from dashsmith.alerting.lifecycle import parse_interval

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
DATASET_RE = re.compile(r"^[a-z][a-z0-9_]{0,62}$")
ALERT_RE = DATASET_RE
ALLOWED_KEYS = {"title", "description", "owner", "refresh", "timezone", "datasets", "alerts"}
DATASET_KEYS = {"description", "stale_after_hours", "refresh", "sources", "store"}
ALERT_KEYS = {"notify", "owners", "remind_every"}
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
    title = getattr(module, "TITLE", None)
    if title is None:
        title = name.replace("_", " ").capitalize()
    elif not isinstance(title, str) or not title.strip():
        raise DashboardError(f"{slug}: TITLE in {where} must be a non-empty string")
    try:
        now = inspect.signature(check).parameters.get("now")
    except (TypeError, ValueError):
        now = None
    return Alert(
        name=name,
        title=title.strip(),
        inputs=inputs,
        check=check,
        takes_now=now is not None and now.kind is inspect.Parameter.KEYWORD_ONLY,
        notify=tuple(n.strip() for n in notify),
        owners=tuple(o.strip() for o in owners),
        remind_every=remind_every,
    )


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
        for target, _ in targets:
            if not DATASET_RE.match(target):
                raise DashboardError(f"{slug}: dataset {target} of {path.name} is not snake_case: rename the source")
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
            )
    missing = set(overrides) - described
    if missing:
        raise DashboardError(f"{slug}: dashboard.yml describes datasets with no query or transform: {sorted(missing)}")
    datasets = run_order(slug, datasets)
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
