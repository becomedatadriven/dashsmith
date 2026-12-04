"""Dashboards on disk: one folder per dashboard under dashboards/, read once at startup."""

from __future__ import annotations

import hashlib
import importlib.util
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from croniter import croniter

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
DATASET_RE = re.compile(r"^[a-z][a-z0-9_]{0,62}$")
ALLOWED_KEYS = {"title", "description", "owner", "refresh", "timezone", "datasets"}
DATASET_KEYS = {"description", "stale_after_hours", "refresh", "sources"}
DEFAULT_STALE_AFTER_HOURS = 30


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

    @property
    def sql(self) -> str:
        return self.source if self.kind == "query" else ""

    @property
    def source_hash(self) -> str:
        return hashlib.sha256(self.source.encode()).hexdigest()[:16]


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

    def downstream(self, names: set[str]) -> set[str]:
        """names plus every transform that reads them, directly or through other transforms."""
        out = set(names)
        for name, dataset in self.datasets.items():
            if out.intersection(dataset.inputs):
                out.add(name)
        return out


def load_transform(slug: str, path: Path) -> tuple[tuple[str, ...], Callable[..., list[dict]]]:
    """Import transforms/<name>.py as part of a package per dashboard, so `from ._common import x` works."""
    package = "dashsmith_transforms_" + slug.replace("-", "_")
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
        raise DashboardError(f"{slug}: transforms/{path.name} fails to import: {type(exc).__name__}: {exc}") from exc
    inputs = getattr(module, "INPUTS", None)
    build = getattr(module, "build", None)
    if not isinstance(inputs, list | tuple) or not inputs or not all(isinstance(i, str) for i in inputs):
        raise DashboardError(f"{slug}: transforms/{path.name} needs INPUTS, a non-empty list of dataset names")
    if not callable(build):
        raise DashboardError(f"{slug}: transforms/{path.name} needs a build(**inputs) function")
    return tuple(inputs), build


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


def load_dashboard(folder: Path, sources: set[str] | None = None, default_source: str = "") -> Dashboard:
    """One dashboard folder. A query file names its source as queries/<name>.<source>.sql; a plain
    queries/<name>.sql runs on default_source. With `sources` given, a query naming another source is an error."""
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
            )
    missing = set(overrides) - described
    if missing:
        raise DashboardError(f"{slug}: dashboard.yml describes datasets with no query or transform: {sorted(missing)}")
    datasets = run_order(slug, datasets)

    return Dashboard(
        slug=slug,
        title=meta["title"].strip(),
        description=str(meta.get("description", "")).strip(),
        owner=meta["owner"].strip(),
        refresh=meta["refresh"].strip(),
        page=page_path.read_text(),
        datasets=datasets,
        timezone=timezone,
    )


def load_all(
    root: Path, only: set[str] | None = None, sources: set[str] | None = None, default_source: str = ""
) -> dict[str, Dashboard]:
    """Every dashboard under root, or the named ones; any invalid folder fails the whole load."""
    dashboards: dict[str, Dashboard] = {}
    errors: list[str] = []
    if not root.is_dir():
        raise DashboardError(f"{root}: the dashboards folder does not exist")
    for folder in sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith((".", "_"))):
        if only and folder.name not in only:
            continue
        try:
            dashboards[folder.name] = load_dashboard(folder, sources, default_source)
        except DashboardError as exc:
            errors.append(str(exc))
    if errors:
        raise DashboardError("\n".join(errors))
    return dashboards
