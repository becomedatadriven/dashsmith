"""Checks a project's dashboards and their alerts; with run=True also runs their queries and transforms and
evaluates their alerts, printing the messages a first evaluation would send. Nothing is sent or written."""

from __future__ import annotations

import re
import sys
import time
from datetime import UTC, datetime

from dashsmith.access import AccessError, load_access
from dashsmith.alerting.engine import AlertEngine
from dashsmith.alerting.files import MemoryStateStore
from dashsmith.alerting.lifecycle import FIRING
from dashsmith.config import Settings
from dashsmith.notifiers import Message, Notifier, NotifierConfigError, available
from dashsmith.registry import VIEW_REF, Dashboard, DashboardError, dashboard_spaces, load_all, load_spaces
from dashsmith.sources import QueryError, build_sources
from dashsmith.stores import effective_stores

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


class RowsStore:
    """The `read` of a store over rows computed in memory; a dataset that failed reads as in error."""

    def __init__(self, results: dict[str, list[dict]], at: datetime):
        self.results = results
        self.at = at.isoformat()

    def read(self, slug: str, dataset: str) -> dict | None:
        if dataset not in self.results:
            return {"error": "the dataset failed in this run"}
        return {"rows": self.results[dataset], "refreshed_at": self.at, "error": None}


def run_alerts(dashboard: Dashboard, results: dict[str, list[dict]], public_url: str) -> bool:
    """Evaluate each alert on the rows of this run, with in-memory state and capturing notifiers; prints how many
    instances fire and the text of each message a first evaluation sends. False when an alert is in error."""
    ok = True
    for alert in dashboard.alerts.values():
        sent: list[tuple[str, Message]] = []
        notifiers = {name: CapturingNotifier(name, sent) for name in alert.notify}
        states = MemoryStateStore()
        engine = AlertEngine(
            {dashboard.slug: dashboard}, RowsStore(results, datetime.now(UTC)), states, notifiers, public_url
        )
        engine.evaluate(dashboard, alert)
        error = states.read_meta(dashboard.slug, alert.name)["error"]
        if error:
            print(f"  alert {alert.name}: error: {error}")
            ok = False
        else:
            firing = [s for s in states.load_all(dashboard.slug, alert.name).values() if s.state == FIRING]
            print(f"  alert {alert.name}: {len(firing)} firing")
        first = alert.notify[0]
        for name, message in sent:
            if name == first:
                print("\n".join("    " + line for line in message.text().splitlines()))
    return ok


def run_dashboard(dashboard: Dashboard, sources, results: dict[str, list[dict]] | None = None) -> bool:
    """Every query on its source and every transform on those results, in run order; prints one line each.
    The rows of each dataset that computed are put in `results`."""
    results = {} if results is None else results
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
    and, with run, every dataset computes and every alert evaluates. Prints who sees each space when the project
    has spaces or an access.yml."""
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
        access = load_access(access_path, set(spaces))
    except (DashboardError, AccessError) as exc:
        print(exc, file=sys.stderr)
        return 1

    problems = [p for d in dashboards.values() for p in page_problems(d)]
    problems += alert_problems(settings, dashboards)
    for p in problems:
        print(p, file=sys.stderr)
    ok = not problems
    sources = build_sources(settings.sources, strict=False) if run else {}
    try:
        for d in dashboards.values():
            alerts = f", {len(d.alerts)} alerts" if d.alerts else ""
            print(f"{d.slug}: {len(d.datasets)} datasets{alerts}, refresh '{d.refresh}' {d.timezone}")
            if run:
                results: dict[str, list[dict]] = {}
                ok = run_dashboard(d, sources, results) and ok
                ok = run_alerts(d, results, settings.public_url) and ok
    finally:
        for source in sources.values():
            source.close()
    if len(spaces) > 1 or access_path.exists():
        print("\n".join(access.describe(spaces, space_of)))
    return 0 if ok else 1
