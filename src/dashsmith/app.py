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

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from dashsmith import __version__
from dashsmith.auth import Auth
from dashsmith.config import Settings
from dashsmith.refresher import Refresher, now_utc
from dashsmith.registry import Dashboard, load_all
from dashsmith.sources import Source, build_sources
from dashsmith.store import Store

PACKAGE_DIR = Path(__file__).resolve().parent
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


def create_app(settings: Settings, sources_factory: Callable[[], dict[str, Source]] | None = None) -> FastAPI:
    """The app for one project. sources_factory replaces the sources dashsmith.yml defines (tests use fakes)."""
    templates = Jinja2Templates(directory=PACKAGE_DIR / "templates")
    version = static_version()
    templates.env.globals["static"] = lambda name: f"/static/{name}?v={version}"
    templates.env.globals["project"] = {"title": settings.title, "repo_url": settings.repo_url}
    templates.env.globals["auth_mode"] = settings.auth.mode
    templates.env.globals["theme_default"] = settings.theme

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        sources = sources_factory() if sources_factory else build_sources(settings.sources, strict=False)
        dashboards = load_all(
            settings.dashboards_dir, set(settings.only) or None, set(sources), settings.default_source
        )
        refresher = Refresher(dashboards, Store(settings.cache_dir), sources)
        app.state.dashboards = dashboards
        app.state.refresher = refresher
        refresher.startup(now_utc())
        tasks = [asyncio.create_task(refresher.worker())]
        if settings.scheduler:
            tasks.append(asyncio.create_task(refresher.scheduler()))
        log.info("dashsmith %s serving %d dashboards: %s", __version__, len(dashboards), ", ".join(dashboards))
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            for source in sources.values():
                source.close()

    app = FastAPI(title=settings.title, lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=PACKAGE_DIR / "static"), name="static")
    Auth(settings.auth).install(app)

    def dashboard_index(request: Request) -> tuple[list[Dashboard], str]:
        """Every dashboard by title, and the same as JSON for the search palette."""
        nav = sorted(request.app.state.dashboards.values(), key=lambda d: d.title.lower())
        index = [{"slug": d.slug, "title": d.title, "description": d.description, "owner": d.owner} for d in nav]
        return nav, script_json(index)

    def get_dashboard(request: Request, slug: str) -> Dashboard:
        dashboard = request.app.state.dashboards.get(slug)
        if dashboard is None:
            raise HTTPException(404, f"no dashboard named {slug}")
        return dashboard

    def dataset_state(request: Request, dashboard: Dashboard, name: str) -> dict:
        refresher: Refresher = request.app.state.refresher
        entry = refresher.store.read(dashboard.slug, name) or {}
        refreshed_at = entry.get("refreshed_at")
        stale_after = timedelta(hours=dashboard.datasets[name].stale_after_hours)
        stale = refreshed_at is None or now_utc() - datetime.fromisoformat(refreshed_at) > stale_after
        next_run = refresher.next_run(dashboard.slug, name)
        return {
            "name": name,
            "description": dashboard.datasets[name].description,
            "refresh": dashboard.datasets[name].refresh,
            "next_run": next_run.isoformat() if next_run else None,
            "refreshed_at": refreshed_at,
            "duration_ms": entry.get("duration_ms"),
            "rows": len(entry["rows"]) if "rows" in entry else None,
            "error": entry.get("error"),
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
        nav, index = dashboard_index(request)
        states = [dashboard_state(request, d) for d in nav]
        return templates.TemplateResponse(
            request, "home.html", {"dashboards": states, "index": index, "user": user_email(request)}
        )

    @app.get("/d/{slug}", response_class=HTMLResponse)
    @app.get("/d/{slug}/", response_class=HTMLResponse)
    def page(request: Request, slug: str):
        dashboard = get_dashboard(request, slug)
        manifest = {"slug": slug, "title": dashboard.title, "datasets": list(dashboard.datasets)}
        nav, index = dashboard_index(request)
        return templates.TemplateResponse(
            request,
            "dashboard.html",
            {
                "dashboard": dashboard,
                "page": isolate_scripts(dashboard.page),
                "nav": nav,
                "index": index,
                "manifest": script_json(manifest),
                "user": user_email(request),
            },
        )

    @app.get("/api/dashboards")
    def list_dashboards(request: Request) -> list[dict]:
        return [dashboard_state(request, d) for d in request.app.state.dashboards.values()]

    @app.get("/api/dashboards/{slug}")
    def get_state(request: Request, slug: str) -> dict:
        return dashboard_state(request, get_dashboard(request, slug))

    @app.get("/api/dashboards/{slug}/datasets/{name}")
    def get_dataset(request: Request, slug: str, name: str):
        dashboard = get_dashboard(request, slug)
        if name not in dashboard.datasets:
            raise HTTPException(404, f"{slug} has no dataset named {name}")
        entry = request.app.state.refresher.store.read(slug, name)
        if not entry or "rows" not in entry:
            # 200, so the browser does not log a failed request for a dataset that never loaded.
            error = (entry or {}).get("error")
            return {
                "name": name,
                "status": "error" if error else "pending",
                "error": error or "not loaded yet",
                "rows": [],
            }
        state = dataset_state(request, dashboard, name)
        return {**state, "status": "ok", "rows": entry["rows"]}

    @app.post("/api/dashboards/{slug}/refresh")
    def refresh(request: Request, slug: str) -> dict:
        get_dashboard(request, slug)
        who = user_email(request) or "anonymous"
        queued = request.app.state.refresher.enqueue(slug, reason=f"manual by {who}")
        log.info("manual refresh of %s by %s: %s", slug, who, "queued" if queued else "already queued")
        return {"queued": queued}

    return app
