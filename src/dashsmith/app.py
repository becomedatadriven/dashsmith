"""The web app: dashboard pages, their datasets as JSON, and the refresh scheduler."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import re
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from dashsmith import __version__
from dashsmith.access import Access, AccessError, load_access
from dashsmith.alerting.engine import AlertEngine
from dashsmith.alerting.files import FileStateStore
from dashsmith.alerting.lifecycle import EPISODE_STATES, PENDING, InstanceState, NotFiring
from dashsmith.auth import Auth, gateway_write
from dashsmith.config import Settings
from dashsmith.notifiers import build_notifiers
from dashsmith.refresher import Refresher, alert_due, now_utc
from dashsmith.registry import DEFAULT_SPACE, VIEW_REF, Alert, Dashboard, Space, load_all, load_spaces
from dashsmith.sources import Source, build_sources
from dashsmith.stores import DatasetMeta, StoreError, Stores, effective_stores, open_stores
from dashsmith.views import ViewRunner

PACKAGE_DIR = Path(__file__).resolve().parent
# The alerts page lists instances that are firing, and those whose last message is at most this old.
ALERT_HISTORY = timedelta(days=30)
ALERT_EVENTS = 50
MAX_ACK_REASON = 1000
# The largest acknowledgement form body accepted, in bytes.
MAX_ACK_BODY = 16 * 1024
# /health/alerts: the default grace, in minutes, between a scheduled fire and the evaluation it leads to.
DEFAULT_LATE_AFTER = 30
# The largest grace accepted, in minutes: one year.
MAX_LATE_AFTER = 366 * 24 * 60
# The /health/alerts statuses that answer 200.
HEALTHY = {"ok", "unscheduled"}
log = logging.getLogger("dashsmith")

INLINE_SCRIPT = re.compile(r"<script>(.*?)</script>", re.DOTALL | re.IGNORECASE)


def static_version() -> str:
    """Hash of every static file: a release that changes one changes every static URL, so no browser keeps a stale
    copy."""
    digest = hashlib.sha256(__version__.encode())
    for path in sorted((PACKAGE_DIR / "static").rglob("*")):
        if path.is_file():
            digest.update(path.name.encode())
            digest.update(path.read_bytes())
    return digest.hexdigest()[:12]


def isolate_scripts(page: str) -> str:
    """Wrap each inline <script> of a page in a block, so its const and let stay its own, as in an artifact.

    What a script shares it puts on window; function declarations stay global, as in any non-strict script.
    """
    return INLINE_SCRIPT.sub(lambda m: "<script>{\n" + m.group(1) + "\n}</script>", page)


def script_json(value) -> str:
    """JSON safe inside a <script> block: no "</" can close it early."""
    return json.dumps(value).replace("</", "<\\/")


def interval_text(delta: timedelta | None) -> str:
    """`remind_every` in dashboard.yml's units: whole days from two days up (2d), else hours (24h) or minutes (90m),
    or never."""
    if delta is None:
        return "never"
    minutes = int(delta.total_seconds() // 60)
    if minutes % (24 * 60) == 0 and minutes >= 2 * 24 * 60:
        return f"{minutes // (24 * 60)}d"
    if minutes % 60 == 0:
        return f"{minutes // 60}h"
    return f"{minutes}m"


def paragraphs(text: str) -> list[str]:
    """text split into paragraphs at blank lines, each without its surrounding whitespace."""
    return [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]


def value_text(value) -> str:
    """A value of an alert item as the alerts page shows it: numbers with thousands separators."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return value if isinstance(value, str) else json.dumps(value)
    if isinstance(value, int):
        return f"{value:,}"
    return f"{value:,.2f}" if abs(value) >= 1 else f"{value:.4g}"


def pending_view(pending: dict | None) -> dict | None:
    """A delivery some notifiers have not accepted: its kind, those notifiers and the last error of each."""
    if not pending:
        return None
    errors = pending.get("errors") or {}
    return {"kind": pending.get("kind"), "failing": sorted(errors), "errors": errors}


def instance_view(key: str, state: InstanceState, pending: dict | None = None) -> dict:
    """One alert instance as the alerts page and API show it; `ack` is the ack of its current or last episode, and
    `pending` the delivery not yet accepted by every notifier, if any. `state` is normal, pending (breaching, not
    firing yet), firing or recovering (clear, not resolved yet); `streak` counts the evaluations of a pending or
    recovering run."""
    payload = state.last_payload or {}
    ack = state.ack if state.ack is not None and state.ack.episode == state.firing_since else None
    return {
        "key": key,
        "state": state.state,
        "streak": state.streak,
        "pending_since": state.pending_since.isoformat() if state.pending_since else None,
        "firing_since": state.firing_since.isoformat() if state.firing_since else None,
        "last_notified_at": state.last_notified_at.isoformat() if state.last_notified_at else None,
        "summary": payload.get("summary"),
        "values": payload.get("values"),
        "as_of": payload.get("as_of"),
        "ack": {"by": ack.by, "at": ack.at.isoformat(), "reason": ack.reason} if ack else None,
        "pending": pending_view(pending),
    }


def alert_status(due: datetime | None, last_evaluated_at: str | None, error: str | None, delivery_failing: bool) -> str:
    """An alert's /health/alerts status. `due` is the scheduled fire it should have been evaluated after, None
    when nothing is scheduled. An error comes first, then a failing delivery, then whether it ran after `due`."""
    if error is not None:
        return "error"
    if delivery_failing:
        return "delivery_failing"
    if due is None:
        return "unscheduled"
    if last_evaluated_at is None:
        return "never"
    return "ok" if datetime.fromisoformat(last_evaluated_at) >= due else "late"


def same_origin(request: Request, public_url: str = "") -> bool:
    """True when the host in the request's Origin, or its Referer when there is no Origin, is the host the request
    was sent to (its Host header) or the host of `public_url`, when one is set."""
    source = request.headers.get("origin") or request.headers.get("referer")
    if not source:
        return False
    host = urlsplit(source).netloc.lower()
    allowed = {request.headers.get("host", "").lower()}
    if public_url:
        allowed.add(urlsplit(public_url).netloc.lower())
    return bool(host) and host in allowed


def create_app(
    settings: Settings,
    sources_factory: Callable[[], dict[str, Source]] | None = None,
    *,
    static_base: str | None = None,
) -> FastAPI:
    """The app for one project. sources_factory replaces the sources dashsmith.yml defines (tests use fakes).

    With static_base the app renders pages for a static copy served under that path (`dashsmith export`): every
    link starts with it, pages read their data from `.json` files, and nothing runs, refreshes or notifies.
    """
    templates = Jinja2Templates(directory=PACKAGE_DIR / "templates")
    version = static_version()
    base = static_base or "/"
    templates.env.globals["base"] = base
    templates.env.globals["static_site"] = static_base is not None
    templates.env.globals["static"] = lambda name: f"{base}static/{name}?v={version}"
    templates.env.globals["project"] = {"title": settings.title, "repo_url": settings.repo_url}
    templates.env.globals["auth_mode"] = settings.auth.mode
    templates.env.globals["theme_default"] = settings.theme
    templates.env.filters["value_text"] = value_text

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        spaces = load_spaces(settings.dashboards_dir)
        # An AccessError propagates: a project whose access.yml is wrong does not start. A static copy has no
        # sign-in and leaves row-filtered dashboards out (see dashsmith.export), so it skips the auth-mode check.
        auth_mode = settings.auth.mode if static_base is None else None
        access = load_access(settings.root / "access.yml", set(spaces), auth_mode)
        warn_open_spaces(access)
        app.state.spaces = spaces
        app.state.access = access
        sources = sources_factory() if sources_factory else build_sources(settings.sources, strict=False)
        store = None
        runner = None
        refresher = None
        tasks = []
        try:
            store_config, default_store = effective_stores(settings)
            dashboards = load_all(
                settings.dashboards_dir,
                set(settings.only) or None,
                set(sources),
                settings.default_source,
                set(store_config),
                default_store,
            )
            # A row filter that cannot hold would leave the dataset it meant unfiltered: the app does not start.
            unheld = access.unknown_row_datasets(dashboards, not settings.only) + access.whole_row_datasets(dashboards)
            if unheld:
                raise AccessError("access.yml: " + "\n".join(unheld))
            store = open_stores(settings, dashboards)
            app.state.stores = store
            unheld = unfiltered_stores(access, dashboards, store)
            if unheld:
                raise AccessError("access.yml: " + "\n".join(unheld))
            runner = ViewRunner(
                store,
                sources,
                access,
                workers=settings.view_workers,
                cache_entries=settings.view_cache_entries,
                cache_rows=settings.view_cache_rows,
                max_rows=settings.view_max_rows,
                timeout_s=settings.view_timeout_s,
            )
            app.state.views = runner
            engine = None
            if static_base is None:
                engine = AlertEngine(
                    dashboards, store, FileStateStore(settings.cache_dir), build_alert_notifiers(), settings.public_url
                )
                warn_orphaned_alerts(engine)
                if not settings.public_url and any(d.alerts for d in dashboards.values()):
                    log.error("dashsmith.yml sets no public_url: the links in alert messages do not reach the app")
            refresher = Refresher(
                dashboards, store, sources, engine=engine, required_columns=access.required_columns(dashboards)
            )
            app.state.dashboards = dashboards
            app.state.refresher = refresher
            app.state.engine = engine
            if static_base is None:
                refresher.startup(now_utc())
                tasks.append(asyncio.create_task(refresher.worker()))
                if settings.scheduler:
                    tasks.append(asyncio.create_task(refresher.scheduler()))
                    tasks.append(asyncio.create_task(refresher.first_evaluations()))
            log.info("dashsmith %s serving %d dashboards: %s", __version__, len(dashboards), ", ".join(dashboards))
            yield
        finally:
            for task in tasks:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            if refresher is not None:
                # Waits for a refresh or alert pass running now, so the stores close under no write.
                await asyncio.to_thread(refresher.close)
            if runner is not None:
                # Waits for the views running now, so the stores close under no query.
                await asyncio.to_thread(runner.close)
            for source in sources.values():
                source.close()
            if store is not None:
                store.close()

    def unfiltered_stores(access: Access, dashboards: dict[str, Dashboard], stores: Stores) -> list[str]:
        """The row-filtered datasets on a store that cannot filter rows (Store.supports_row_filters)."""
        problems = []
        for row_filter in access.row_filters:
            for dashboard in dashboards.values():
                for name in dashboard.datasets:
                    on = stores.of(dashboard.slug, name)
                    if row_filter.applies(dashboard.slug, name) and not on.supports_row_filters:
                        problems.append(
                            f"{dashboard.slug}: row_filters.{row_filter.column} lists {name}, which is in store "
                            f"{on.name}, which cannot filter rows"
                        )
        return problems

    def build_alert_notifiers():
        """The notifiers of dashsmith.yml; one that cannot be built is logged and left out, and alerts naming it skip
        it when they deliver."""
        notifiers = build_notifiers(settings.notifiers, strict=False)
        for name in settings.notifiers:
            if name not in notifiers:
                log.error(
                    "notifier %s could not be built (run `dashsmith validate`); deliveries to it are skipped", name
                )
        return notifiers

    def warn_orphaned_alerts(engine: AlertEngine) -> None:
        """Warn about alert state with open episodes whose alert is not configured; nothing is sent for them."""
        for (slug, name), keys in engine.orphaned().items():
            if settings.only and slug not in settings.only:
                continue
            log.warning(
                "alert state %s/%s has open episodes (%s) but no such alert is configured; it is ignored",
                slug,
                name,
                ", ".join(keys),
            )

    def warn_open_spaces(access: Access) -> None:
        """Warn when access.yml restricts spaces or rows the auth mode cannot protect."""
        forgeable = settings.auth.mode == "proxy" and not settings.auth.cloudflare_team_domain
        if access.restricted:
            names = ", ".join(access.restricted)
            if settings.auth.mode == "none":
                log.warning("access.yml restricts %s, but auth.mode is none: every space is open", names)
            elif forgeable:
                log.warning(
                    "access.yml restricts %s, but auth.mode proxy has no Cloudflare JWT check: "
                    "the email header can be forged",
                    names,
                )
        if access.row_filters and forgeable and static_base is None:
            log.warning(
                "access.yml sets row_filters, but auth.mode proxy has no Cloudflare JWT check: "
                "the email header can be forged"
            )

    def message_page(
        request: Request,
        status: int,
        heading: str,
        text: str,
        home: bool,
        user: str,
        back: tuple[str, str] | None = None,
    ) -> Response:
        """A short message in the app chrome: the not-found and forbidden pages, and the answers to an ack that
        was not taken. `back` is a (url, label) link shown in place of the link home."""
        index = dashboard_index(request)[2] if home else script_json([])
        context = {"heading": heading, "text": text, "home": home, "user": user, "index": index, "back": back}
        return templates.TemplateResponse(request, "message.html", context, status_code=status)

    def forbidden_page(request: Request, email: str) -> Response:
        return message_page(request, 403, "No access", f"{email} has no access to these dashboards.", False, email)

    def not_found_page(request: Request) -> Response:
        # Carries nothing from the request URL, so a refused slug and a missing one get the same bytes.
        text = "This dashboard doesn't exist, or your account can't open it."
        return message_page(request, 404, "Dashboard not found", text, True, user_email(request))

    app = FastAPI(title=settings.title, lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=PACKAGE_DIR / "static"), name="static")
    Auth(settings.auth).install(app, forbidden_page)

    def viewer(request: Request) -> str | None:
        """The identity access rules apply to: None in auth mode none, where every space is open."""
        if settings.auth.mode == "none":
            return None
        return request.state.user.email

    def visible(request: Request) -> dict[str, Dashboard]:
        """The dashboards the viewer may open, in registry order."""
        state = request.app.state
        spaces = state.access.visible_spaces(viewer(request), state.spaces)
        return {slug: d for slug, d in state.dashboards.items() if d.space in spaces}

    def dashboard_index(request: Request) -> tuple[list[tuple[Space, list[Dashboard]]], bool, str]:
        """The dashboards the viewer may open grouped by space, whether to show the spaces, and the same as JSON for
        the search palette.

        Spaces follow their order, then title; dashboards inside one go by title. A space with nothing the viewer
        may open is left out. Spaces show, as headings and as the `space` of each index entry, only when the viewer
        may open a space other than Default; otherwise the sidebar, home and index are the flat list of a project
        with no space folders.
        """
        shown = visible(request).values()
        groups = []
        for space in request.app.state.spaces.values():
            members = sorted((d for d in shown if d.space == space.name), key=lambda d: d.title.lower())
            if members:
                groups.append((space, members))
        show_spaces = any(space.name != DEFAULT_SPACE for space, _ in groups)
        index = [
            {"slug": d.slug, "title": d.title, "description": d.description, "owner": d.owner}
            | ({"space": space.title} if show_spaces else {})
            for space, members in groups
            for d in members
        ]
        return groups, show_spaces, script_json(index)

    def get_dashboard(request: Request, slug: str) -> Dashboard:
        """The dashboard, or the same 404 whether the slug is missing or the viewer may not open it."""
        dashboard = request.app.state.dashboards.get(slug)
        if dashboard is None:
            raise HTTPException(404, f"no dashboard named {slug}")
        identity = viewer(request)
        if not request.app.state.access.can_open(identity, dashboard):
            log.info("refused %s/%s for %s", dashboard.space, slug, identity)
            raise HTTPException(404, f"no dashboard named {slug}")
        return dashboard

    def dataset_state(request: Request, dashboard: Dashboard, name: str, meta: DatasetMeta | None = None) -> dict:
        """The dataset's refresh state, as the viewer may see it; `meta` is its metadata when the caller has read it
        already."""
        refresher: Refresher = request.app.state.refresher
        unreadable = False
        if meta is None:
            try:
                meta = refresher.store.meta(dashboard.slug, name) or DatasetMeta(attempted_at="")
            except StoreError as exc:
                # The page stays up while a store is down; the dataset shows as unreadable.
                log.warning("%s/%s: the store could not be read: %s", dashboard.slug, name, exc)
                meta, unreadable = DatasetMeta(attempted_at=""), True
        refreshed_at = meta.refreshed_at
        stale_after = timedelta(hours=dashboard.datasets[name].stale_after_hours)
        stale = refreshed_at is None or now_utc() - datetime.fromisoformat(refreshed_at) > stale_after
        next_run = refresher.next_run(dashboard.slug, name)
        # A person a row filter covers learns neither the dataset's row count nor its error text, which can quote
        # values; the refresher logs the full error.
        row_filtered = request.app.state.access.row_scope(viewer(request), dashboard.slug, name) is not None
        return {
            "name": name,
            "description": dashboard.datasets[name].description,
            "refresh": dashboard.datasets[name].refresh,
            "next_run": next_run.isoformat() if next_run else None,
            "refreshed_at": refreshed_at,
            "duration_ms": meta.duration_ms,
            "rows": None if row_filtered else meta.row_count,
            "error": "the store could not be read"
            if unreadable
            else "the last refresh failed"
            if row_filtered and meta.error
            else meta.error,
            "stale": stale,
        }

    def dashboard_state(request: Request, dashboard: Dashboard) -> dict:
        refresher: Refresher = request.app.state.refresher
        running = refresher.running
        next_run = refresher.next_run(dashboard.slug)
        return {
            "slug": dashboard.slug,
            "title": dashboard.title,
            "description": dashboard.description,
            "owner": dashboard.owner,
            "refresh": dashboard.refresh,
            "timezone": dashboard.timezone,
            "next_run": next_run.isoformat() if next_run else None,
            "queued": dashboard.slug in refresher.queued,
            "running": running[1] if running and running[0] == dashboard.slug else None,
            "datasets": [dataset_state(request, dashboard, n) for n in dashboard.datasets],
        }

    def user_email(request: Request) -> str:
        user = getattr(request.state, "user", None)
        return user.email if user else ""

    @app.get("/health")
    def health() -> dict:
        return {"ok": True, "version": __version__}

    @app.get("/", response_class=HTMLResponse)
    def home(request: Request):
        groups, show_spaces, index = dashboard_index(request)
        home_groups = [(space, [dashboard_state(request, d) for d in members]) for space, members in groups]
        context = {
            "groups": home_groups,
            "show_spaces": show_spaces,
            "index": index,
            "user": user_email(request),
        }
        return templates.TemplateResponse(request, "home.html", context)

    @app.get("/d/{slug}", response_class=HTMLResponse)
    @app.get("/d/{slug}/", response_class=HTMLResponse)
    def page(request: Request, slug: str):
        try:
            dashboard = get_dashboard(request, slug)
        except HTTPException as exc:
            if exc.status_code != 404:
                raise
            return not_found_page(request)
        used_views = set(VIEW_REF.findall(dashboard.page))
        manifest = {
            "slug": slug,
            "title": dashboard.title,
            "datasets": [n for n, d in dashboard.datasets.items() if d.serve != "query"],
            # Only the views the page names: options views and views the page never reads are not fetched.
            "views": [n for n in dashboard.views if n in used_views],
            "filters": [{"name": f.name, "type": f.type, "multiple": f.multiple} for f in dashboard.filters.values()],
        }
        groups, show_spaces, index = dashboard_index(request)
        return templates.TemplateResponse(
            request,
            "dashboard.html",
            {
                "dashboard": dashboard,
                "page": isolate_scripts(dashboard.page),
                "nav_groups": groups,
                "show_spaces": show_spaces,
                "index": index,
                "manifest": script_json(manifest),
                "user": user_email(request),
                "firing": firing_count(request, dashboard) if dashboard.alerts else 0,
                "export_allowed": request.app.state.access.can_export(viewer(request), dashboard),
            },
        )

    @app.get("/api/dashboards")
    def list_dashboards(request: Request) -> list[dict]:
        return [dashboard_state(request, d) for d in visible(request).values()]

    @app.get("/api/dashboards/{slug}")
    def get_state(request: Request, slug: str) -> dict:
        return dashboard_state(request, get_dashboard(request, slug))

    @app.get("/api/dashboards/{slug}/datasets/{name}")
    def get_dataset(request: Request, slug: str, name: str):
        dashboard = get_dashboard(request, slug)
        if name not in dashboard.datasets or dashboard.datasets[name].serve == "query":
            raise HTTPException(404, f"{slug} has no dataset named {name}")
        # A browser dataset goes out whole, so a person a row filter covers on it gets none of it.
        if request.app.state.access.row_scope(viewer(request), slug, name) is not None:
            raise HTTPException(403, f"{name} is row-filtered; read it through a view")
        # One snapshot: the metadata and the rows describe the same load.
        try:
            entry = request.app.state.refresher.store.read(slug, name)
        except StoreError as exc:
            log.warning("%s/%s: the store could not be read: %s", slug, name, exc)
            return {"name": name, "status": "error", "error": "the store could not be read", "rows": []}
        meta = DatasetMeta.from_entry(entry) if entry is not None else None
        rows = entry.get("rows") if entry is not None else None
        if rows is None:
            # 200, so the browser does not log a failed request for a dataset that never loaded.
            error = meta.error if meta else None
            return {
                "name": name,
                "status": "error" if error else "pending",
                "error": error or "not loaded yet",
                "rows": [],
            }
        state = dataset_state(request, dashboard, name, meta)
        return {**state, "status": "ok", "rows": rows}

    @app.get("/api/dashboards/{slug}/views/{view}")
    async def get_view(request: Request, slug: str, view: str) -> dict:
        dashboard = get_dashboard(request, slug)
        if view not in dashboard.views:
            raise HTTPException(404, f"{slug} has no view named {view}")
        runner: ViewRunner = request.app.state.views
        identity = viewer(request)
        # Options views run while the values resolve: off the event loop.
        values = await asyncio.to_thread(runner.resolve, dashboard, request.query_params.multi_items(), identity)
        result = await runner.run(dashboard, view, values, identity)
        return {
            "name": view,
            "status": "pending" if result.pending else "error" if result.error else "ok",
            "rows": result.rows,
            "truncated": result.truncated,
            "max_rows": result.max_rows,
            "error": result.error,
        }

    @app.get("/api/dashboards/{slug}/filters")
    async def get_filters(request: Request, slug: str) -> list[dict]:
        dashboard = get_dashboard(request, slug)
        runner: ViewRunner = request.app.state.views
        values = await asyncio.to_thread(runner.resolve, dashboard, request.query_params.multi_items(), viewer(request))
        return values.public()

    @app.post("/api/dashboards/{slug}/refresh")
    def refresh(request: Request, slug: str) -> dict:
        get_dashboard(request, slug)
        who = user_email(request) or "anonymous"
        queued = request.app.state.refresher.enqueue(slug, reason=f"manual by {who}")
        log.info("manual refresh of %s by %s: %s", slug, who, "queued" if queued else "already queued")
        return {"queued": queued}

    def alert_engine(request: Request) -> AlertEngine | None:
        return getattr(request.app.state, "engine", None)

    def alert_instances(
        engine: AlertEngine, dashboard: Dashboard, name: str
    ) -> tuple[dict[str, InstanceState], dict[str, dict], list[str]]:
        """An alert's stored states and pending deliveries by key, and the keys that count as firing: those firing or
        recovering, and those whose [FIRING] some notifier has not accepted yet."""
        states = {key: s for (_, _, key), s in engine.states.load_all(dashboard.slug, name).items()}
        pending = {}
        for key in engine.states.pending_keys(dashboard.slug, name):
            record = engine.states.load_pending((dashboard.slug, name, key))
            if record:
                pending[key] = record
        firing = [
            k
            for k in sorted(set(states) | set(pending))
            if (k in states and states[k].state in EPISODE_STATES) or pending.get(k, {}).get("kind") == "fire"
        ]
        return states, pending, firing

    def alerts_view(engine: AlertEngine, dashboard: Dashboard) -> list[dict]:
        """Each alert of the dashboard with its routing, last evaluation and instances: the firing and recovering
        ones (longest firing first, an undelivered [FIRING] counting as firing), then the pending ones (breaching
        longest first), then the others whose last message is within ALERT_HISTORY (newest first).
        `delivery_failing` is true while any instance has a pending delivery."""
        cutoff = engine.clock() - ALERT_HISTORY
        out = []
        for alert in dashboard.alerts.values():
            meta = engine.states.read_meta(dashboard.slug, alert.name)
            states, pending, firing_keys = alert_instances(engine, dashboard, alert.name)
            # An instance with an undelivered [FIRING] shows the state the [FIRING] leads to.
            shown = {
                k: InstanceState.from_dict(pending[k]["new_state"])
                if pending.get(k, {}).get("kind") == "fire" or k not in states
                else states[k]
                for k in set(states) | set(pending)
            }
            firing = sorted(firing_keys, key=lambda k: shown[k].firing_since or cutoff)
            breaching = sorted(
                (k for k, s in shown.items() if k not in firing_keys and s.state == PENDING),
                key=lambda k: shown[k].pending_since or cutoff,
            )
            recent = sorted(
                (
                    k
                    for k, s in shown.items()
                    if k not in firing_keys
                    and k not in breaching
                    and (k in pending or (s.last_notified_at is not None and s.last_notified_at >= cutoff))
                ),
                key=lambda k: shown[k].last_notified_at or cutoff,
                reverse=True,
            )
            out.append(
                {
                    "name": alert.name,
                    "title": alert.title,
                    "description": alert.description,
                    "paragraphs": paragraphs(alert.description),
                    "notify": list(alert.notify),
                    "owners": list(alert.owners),
                    "remind_every": interval_text(alert.remind_every),
                    "fire_after": alert.fire_after,
                    "resolve_after": alert.resolve_after,
                    "source": alert_source(alert),
                    "last_evaluated_at": meta["last_evaluated_at"],
                    "error": meta["error"],
                    "firing": len(firing),
                    "pending": len(breaching),
                    "delivery_failing": bool(pending),
                    "instances": [instance_view(k, shown[k], pending.get(k)) for k in firing + breaching + recent],
                }
            )
        return out

    def alert_source(alert: Alert) -> dict | None:
        """The link to the code of an alert's check in the project's repository, with its text (file name and
        line), or None without repo_url or for a check defined outside the project folder."""
        url = settings.source_url(alert.source_file, alert.source_line)
        if not url:
            return None
        text = alert.source_file.name + (f":{alert.source_line}" if alert.source_line else "")
        return {"url": url, "text": text}

    def firing_count(request: Request, dashboard: Dashboard) -> int:
        engine = alert_engine(request)
        if engine is None:
            return 0
        return sum(len(alert_instances(engine, dashboard, name)[2]) for name in dashboard.alerts)

    @app.get("/d/{slug}/alerts", response_class=HTMLResponse)
    @app.get("/d/{slug}/alerts/", response_class=HTMLResponse)
    def alerts_page(request: Request, slug: str):
        try:
            dashboard = get_dashboard(request, slug)
        except HTTPException as exc:
            if exc.status_code != 404:
                raise
            return not_found_page(request)
        engine = alert_engine(request)
        if engine is None or not dashboard.alerts:
            return not_found_page(request)
        context = {
            "dashboard": dashboard,
            "alerts": alerts_view(engine, dashboard),
            "events": engine.states.events(dashboard.slug, ALERT_EVENTS),
            "index": dashboard_index(request)[2],
            "user": user_email(request),
            "max_reason": MAX_ACK_REASON,
        }
        return templates.TemplateResponse(request, "alerts.html", context)

    @app.post("/d/{slug}/alerts/{alert}/ack")
    async def acknowledge(request: Request, slug: str, alert: str):
        """Acknowledges a firing instance: from the alerts page's form, or as JSON ({"key", "reason"}) through the
        gateway as a write. A JSON request gets JSON answers: 200 with the acknowledgement, or the error's status
        with {"detail"}; the form gets the page and a redirect back to it."""
        user = user_email(request)
        as_json = request.headers.get("content-type", "").split(";")[0].strip().lower() == "application/json"

        def refuse(status: int, heading: str, text: str, back: tuple[str, str] | None = None) -> Response:
            if as_json:
                return JSONResponse({"detail": text}, status_code=status)
            return message_page(request, status, heading, text, True, user, back)

        if not (same_origin(request, settings.public_url) or gateway_write(request)):
            text = (
                "An acknowledgement is accepted only from this app's own alerts page, "
                "or through the gateway as a write."
            )
            return refuse(403, "Request refused", text)
        try:
            dashboard = get_dashboard(request, slug)
        except HTTPException as exc:
            if exc.status_code != 404:
                raise
            return refuse(404, "Not found", "Dashboard not found.") if as_json else not_found_page(request)
        engine = alert_engine(request)
        if engine is None or alert not in dashboard.alerts:
            return refuse(404, "Not found", "Alert not found.") if as_json else not_found_page(request)
        declared = request.headers.get("content-length", "")
        too_large = "The acknowledgement form is larger than this app accepts."
        if declared.isdigit() and int(declared) > MAX_ACK_BODY:
            return refuse(413, "Request too large", too_large)
        body = b""
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_ACK_BODY:
                return refuse(413, "Request too large", too_large)
        if as_json:
            try:
                payload = json.loads(body or b"{}")
            except ValueError:
                payload = None
            if not isinstance(payload, dict):
                return refuse(400, "Bad request", 'The body must be a JSON object: {"key": ..., "reason": ...}.')
            key, reason = str(payload.get("key") or ""), str(payload.get("reason") or "").strip()
        else:
            form = parse_qs(body.decode("utf-8", "replace"))
            key = (form.get("key") or [""])[0]
            reason = (form.get("reason") or [""])[0].strip()
        page_url = f"/d/{slug}/alerts/"
        back = (page_url, "Back to the alerts")
        if not reason or len(reason) > MAX_ACK_REASON:
            text = (
                f"Say why you acknowledge it, in up to {MAX_ACK_REASON} characters: "
                "the reason goes to the alert's channel."
            )
            return refuse(400, "A reason is required", text, back)
        by = viewer(request) or "anonymous"
        try:
            # acknowledge holds the alert's lock while it tells the notifiers: off the event loop.
            await asyncio.to_thread(engine.acknowledge, dashboard, alert, key, by, reason)
        except NotFiring:
            text = "This alert is not firing now, so there is nothing to acknowledge."
            return refuse(409, "Nothing to acknowledge", text, back)
        log.info("%s/%s/%s acknowledged by %s", slug, alert, key, by)
        if as_json:
            return JSONResponse({"acknowledged": True, "dashboard": slug, "alert": alert, "key": key, "by": by})
        return RedirectResponse(f"{page_url}#{alert}/{quote(key, safe='')}", status_code=303)

    @app.get("/api/dashboards/{slug}/alerts")
    def get_alerts(request: Request, slug: str) -> dict:
        dashboard = get_dashboard(request, slug)
        engine = alert_engine(request)
        if engine is None:
            return {"alerts": []}
        fields = ("name", "title", "description", "firing", "error", "delivery_failing", "instances")
        return {"alerts": [{f: a[f] for f in fields} for a in alerts_view(engine, dashboard)]}

    @app.get("/health/alerts")
    def alerts_health(
        request: Request, dashboard: str | None = None, alert: str | None = None, late_after: str | None = None
    ) -> JSONResponse:
        """Whether every alert was evaluated after the last scheduled refresh of its inputs whose grace has
        passed: 200 when all are ok or unscheduled, else 503. Public under /health, so it returns names,
        statuses and times only, never values or error text."""
        if late_after is None:
            grace = DEFAULT_LATE_AFTER
        elif late_after.isascii() and late_after.isdigit() and int(late_after) <= MAX_LATE_AFTER:
            grace = int(late_after)
        else:
            raise HTTPException(400, f"late_after must be a whole number of minutes from 0 to {MAX_LATE_AFTER}")
        dashboards: dict[str, Dashboard] = request.app.state.dashboards
        if dashboard is not None and dashboard not in dashboards:
            raise HTTPException(404, "unknown dashboard")
        chosen = [dashboards[dashboard]] if dashboard is not None else list(dashboards.values())
        if alert is not None:
            chosen = [d for d in chosen if alert in d.alerts]
            if not chosen:
                raise HTTPException(404, "unknown alert")
        engine = alert_engine(request)
        now = engine.clock() if engine is not None else now_utc()
        cutoff = now - timedelta(minutes=grace)
        rows = []
        for d in chosen if engine is not None else []:
            for view in alerts_view(engine, d):
                if alert is not None and view["name"] != alert:
                    continue
                due = alert_due(d, d.alerts[view["name"]], cutoff) if settings.scheduler else None
                status = alert_status(due, view["last_evaluated_at"], view["error"], view["delivery_failing"])
                rows.append(
                    {
                        "dashboard": d.slug,
                        "alert": view["name"],
                        "status": status,
                        "expected_by": due.isoformat() if due else None,
                        "last_evaluated_at": view["last_evaluated_at"],
                    }
                )
        ok = all(row["status"] in HEALTHY for row in rows)
        body = {"ok": ok, "checked_at": now.isoformat(), "late_after_minutes": grace, "alerts": rows}
        return JSONResponse(body, status_code=200 if ok else 503)

    return app
