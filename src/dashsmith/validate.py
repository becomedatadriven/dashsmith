"""Checks a project's dashboards; with run=True also runs their queries and transforms."""

from __future__ import annotations

import re
import sys
import time

from dashsmith.access import AccessError, load_access
from dashsmith.config import Settings
from dashsmith.registry import Dashboard, DashboardError, dashboard_spaces, load_all, load_spaces
from dashsmith.sources import QueryError, build_sources

DATA_REF = re.compile(r"""dash\.data\(\s*['"]([A-Za-z0-9_]+)['"]""")
CALC_DEF = re.compile(r"""dash\.calc\(\s*['"]([A-Za-z0-9_]+)['"]""")


def page_problems(dashboard: Dashboard) -> list[str]:
    known = set(dashboard.datasets) | set(CALC_DEF.findall(dashboard.page))
    unknown = sorted(set(DATA_REF.findall(dashboard.page)) - known)
    return [f"{dashboard.slug}: index.html reads dash.data('{n}'), which is no dataset or dash.calc" for n in unknown]


def run_dashboard(dashboard: Dashboard, sources) -> bool:
    """Every query on its source and every transform on those results, in run order; prints one line each."""
    results: dict[str, list[dict]] = {}
    ok = True
    for name, dataset in dashboard.datasets.items():
        started = time.monotonic()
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
        except Exception as exc:
            print(f"  FAIL {name}: {type(exc).__name__}: {exc}")
            ok = False
            continue
        results[name] = rows
        cols = ", ".join(rows[0]) if rows else "-"
        where = "py" if dataset.kind == "python" else dataset.source_name
        print(f"  ok   {name} [{where}]: {len(rows)} rows in {time.monotonic() - started:.1f}s  ({cols})")
    return ok


def validate(settings: Settings, slugs: list[str], run: bool = False) -> int:
    """0 when every dashboard (or the named ones) loads, its page reads only known datasets, access.yml is valid
    and, with run, every dataset computes. Prints who sees each space when the project has spaces or an access.yml."""
    try:
        dashboards = load_all(
            settings.dashboards_dir, set(slugs) or None, set(settings.sources), settings.default_source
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
        access = load_access(access_path, set(spaces))
    except (DashboardError, AccessError) as exc:
        print(exc, file=sys.stderr)
        return 1

    problems = [p for d in dashboards.values() for p in page_problems(d)]
    for p in problems:
        print(p, file=sys.stderr)
    ok = not problems
    sources = build_sources(settings.sources, strict=False) if run else {}
    try:
        for d in dashboards.values():
            print(f"{d.slug}: {len(d.datasets)} datasets, refresh '{d.refresh}' {d.timezone}")
            if run:
                ok = run_dashboard(d, sources) and ok
    finally:
        for source in sources.values():
            source.close()
    if len(spaces) > 1 or access_path.exists():
        print("\n".join(access.describe(spaces, space_of)))
    return 0 if ok else 1
