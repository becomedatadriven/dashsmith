"""`dashsmith export`: a static copy of the project's open dashboards, for any static host (GitHub Pages, S3, a CDN).

The copy holds the home page, one page per dashboard, each dataset as a JSON file and the static assets. Datasets
that are outdated run first, as at `dashsmith serve` start-up; the rest come from the cache. Dashboards in a space
that access.yml restricts are left out: a static host has no login. So are dashboards holding a dataset that
access.yml's row_filters list, and dashboards with views or filters, which a static host cannot run. Alerts are
not evaluated and nothing is sent.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import sys
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from dashsmith.access import AccessError, load_access
from dashsmith.app import PACKAGE_DIR, create_app
from dashsmith.config import AuthConfig, Settings
from dashsmith.refresher import Refresher, now_utc
from dashsmith.registry import load_all, load_spaces
from dashsmith.sources import Source, build_sources
from dashsmith.stores import effective_stores, open_stores


def normalise_base(base: str) -> str:
    """The base path with one leading and one trailing slash: `dashsmith` → `/dashsmith/`, `` → `/`."""
    inner = base.strip("/")
    return f"/{inner}/" if inner else "/"


SourcesFactory = Callable[[], dict[str, Source]]


def refresh_outdated(settings: Settings, slugs: set[str], sources_factory: SourcesFactory | None = None) -> None:
    """Run the outdated datasets of these dashboards, and every transform downstream of them, in order. The
    stores are opened for the run and closed after it, before the pages render."""
    sources = sources_factory() if sources_factory else build_sources(settings.sources)
    try:
        store_config, default_store = effective_stores(settings)
        dashboards = load_all(
            settings.dashboards_dir, slugs, set(sources), settings.default_source, set(store_config), default_store
        )
        stores = open_stores(settings, dashboards)
        try:
            refresher = Refresher(dashboards, stores, sources)
            at = now_utc()
            for dashboard in dashboards.values():
                names = dashboard.downstream(set(refresher.outdated(dashboard, at)))
                for name in dashboard.datasets:
                    if name in names:
                        refresher.run_dataset(dashboard, name)
        finally:
            stores.close()
    finally:
        for source in sources.values():
            source.close()


async def _get(app, path: str) -> tuple[int, bytes]:
    """One GET request to the ASGI app, without a server."""
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [(b"host", b"export")],
        "client": ("127.0.0.1", 0),
        "server": ("export", 80),
    }
    status = 0
    body = bytearray()
    sent = False

    async def receive():
        nonlocal sent
        if sent:
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        nonlocal status
        if message["type"] == "http.response.start":
            status = message["status"]
        elif message["type"] == "http.response.body":
            body.extend(message.get("body", b""))

    await app(scope, receive, send)
    return status, bytes(body)


async def _render(settings: Settings, out: Path, base: str, sources_factory: SourcesFactory | None) -> list[str]:
    """Write every page and dataset of the app into out; returns the datasets that carry an error."""
    app = create_app(settings, sources_factory, static_base=base)
    failed = []

    async def save(path: str, target: Path) -> bytes:
        status, body = await _get(app, path)
        if status != 200:
            raise RuntimeError(f"GET {path} answered {status}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(body)
        return body

    async with app.router.lifespan_context(app):
        await save("/", out / "index.html")
        for slug, dashboard in app.state.dashboards.items():
            await save(f"/d/{slug}/", out / "d" / slug / "index.html")
            await save(f"/api/dashboards/{slug}", out / "api" / "dashboards" / f"{slug}.json")
            for name, dataset in dashboard.datasets.items():
                if dataset.serve == "query":
                    continue
                body = await save(
                    f"/api/dashboards/{slug}/datasets/{name}",
                    out / "api" / "dashboards" / slug / "datasets" / f"{name}.json",
                )
                state = json.loads(body)
                if state.get("error") or state.get("status") != "ok":
                    failed.append(f"{slug}/{name}: {state.get('error') or state.get('status')}")
    return failed


def export(settings: Settings, out: Path, base: str = "/", sources_factory: SourcesFactory | None = None) -> int:
    """Write the static copy into out (emptied first). Returns 1 when a dataset carries an error, so a scheduled
    export does not publish a copy with broken charts; the copy is written either way. sources_factory replaces
    the sources dashsmith.yml defines (tests use fakes)."""
    base = normalise_base(base)
    spaces = load_spaces(settings.dashboards_dir)
    access = load_access(settings.root / "access.yml", set(spaces))
    restricted = set(access.restricted)
    every = load_all(settings.dashboards_dir, set(settings.only) or None, None, settings.default_source)
    public = {slug for slug, d in every.items() if d.space not in restricted}
    for slug in sorted(set(every) - public):
        print(f"  left out {slug}: its space {every[slug].space} is restricted in access.yml")
    # As at `dashsmith serve` start-up, a row filter on a browser dataset stops the export: it cannot hold.
    whole = access.whole_row_datasets(every)
    if whole:
        raise AccessError("access.yml: " + "\n".join(whole))
    # A row filter needs a signed-in person; a static host has none.
    for slug in sorted(public):
        covered = access.row_filtered(every[slug])
        if covered:
            print(f"  left out {slug}: row_filters in access.yml cover its dataset {', '.join(covered)}")
            public.discard(slug)
    # Views and filters run on the server; a static host cannot.
    dynamic = {slug for slug in public if every[slug].views or every[slug].filters}
    for slug in sorted(dynamic):
        print(f"  left out {slug}: it uses views or filters, which a static host cannot run")
    public -= dynamic
    if not public:
        print("dashsmith: no dashboard to export", file=sys.stderr)
        return 1

    refresh_outdated(settings, public, sources_factory)

    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    # Pages are rendered as for a viewer with no login: the copy has no user, no notifiers, no scheduler.
    view = replace(settings, only=frozenset(public), auth=AuthConfig(), notifiers={}, scheduler=False)
    failed = asyncio.run(_render(view, out, base, sources_factory))
    shutil.copytree(PACKAGE_DIR / "static", out / "static")
    # GitHub Pages would otherwise run the copy through Jekyll.
    (out / ".nojekyll").write_text("")

    print(f"exported {len(public)} dashboards to {out} (base {base})")
    for line in failed:
        print(f"  error {line}", file=sys.stderr)
    return 1 if failed else 0
