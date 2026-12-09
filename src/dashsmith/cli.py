"""The dashsmith command: serve, validate, export, init, sources, stores, version."""

from __future__ import annotations

import argparse
import logging
import os
import sys
from importlib import resources
from pathlib import Path

from dashsmith import __version__


def _settings(args, *, strict: bool = True, scheduler: bool | None = None):
    from dashsmith.config import load_settings

    only = {s.strip() for s in (args.only or "").split(",") if s.strip()} if hasattr(args, "only") else None
    return load_settings(Path(args.config) if args.config else None, only=only, scheduler=scheduler, strict=strict)


def cmd_serve(args) -> int:
    import uvicorn

    from dashsmith.app import create_app
    from dashsmith.stores import build_stores, effective_stores

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    settings = _settings(args, scheduler=False if args.no_scheduler else None)
    # The stores open before the server starts, so a DuckDB file another process holds stops `serve` with a clear
    # message; they stay open while it runs, and the app's own opens of the file share this process's database.
    config, _ = effective_stores(settings)
    held = build_stores(config, root=settings.root, cache_dir=settings.cache_dir)
    try:
        # Behind a reverse proxy: trust its X-Forwarded-* headers for the scheme and client address.
        uvicorn.run(
            create_app(settings),
            host=args.host,
            port=args.port,
            proxy_headers=True,
            forwarded_allow_ips="*",
            log_level="info",
        )
    finally:
        for store in held.values():
            store.close()
    return 0


def cmd_validate(args) -> int:
    from dashsmith.validate import validate

    # Without --run the check needs the project's shape, not its secrets: unset variables read as empty.
    return validate(_settings(args, strict=args.run), args.dashboards, run=args.run)


def cmd_export(args) -> int:
    from dashsmith.export import export

    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s %(message)s")
    return export(_settings(args, scheduler=False), Path(args.out), args.base)


def cmd_init(args) -> int:
    target = Path(args.directory).resolve()
    if (target / "dashsmith.yml").exists():
        print(f"{target}/dashsmith.yml already exists; nothing changed", file=sys.stderr)
        return 1
    scaffold = resources.files("dashsmith") / "scaffold"
    written = []

    def copy(node, dest: Path) -> None:
        for child in node.iterdir():
            name = child.name.removesuffix(".tmpl")
            if child.is_dir():
                copy(child, dest / name)
            elif not (dest / name).exists():
                (dest / name).parent.mkdir(parents=True, exist_ok=True)
                (dest / name).write_text(child.read_text().replace("{{version}}", __version__))
                written.append(dest / name)

    copy(scaffold, target)
    for path in written:
        print(f"  created {path.relative_to(Path.cwd()) if path.is_relative_to(Path.cwd()) else path}")
    print(f"\nNext: set the ClickHouse variables in dashsmith.yml, then\n  cd {args.directory} && dashsmith serve")
    return 0


def _list_types(types: dict) -> int:
    """One line per installed type: its class and the first line of its docstring, or the extra it needs."""
    for kind, cls in sorted(types.items()):
        missing = cls.missing_extra()
        if missing:
            doc = f'not installed: pip install "dashsmith[{missing}]"'
        else:
            doc = (cls.__doc__ or "").strip().split("\n")[0]
        print(f"{kind:12} {cls.__module__}.{cls.__name__}  {doc}")
    return 0


def cmd_sources(args) -> int:
    from dashsmith.sources import available

    return _list_types(available())


def cmd_stores(args) -> int:
    from dashsmith.stores import available

    return _list_types(available())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="dashsmith", description="Dashboards as code, refreshed on a schedule.")
    parser.add_argument("--version", action="version", version=f"dashsmith {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    def with_config(p):
        p.add_argument("--config", help="path to dashsmith.yml (default: $DASHSMITH_CONFIG or ./dashsmith.yml)")
        return p

    serve = with_config(sub.add_parser("serve", help="run the web app and the refresh scheduler"))
    serve.add_argument("--host", default=os.environ.get("DASHSMITH_HOST", "127.0.0.1"))
    serve.add_argument("--port", type=int, default=int(os.environ.get("DASHSMITH_PORT", "8000")))
    serve.add_argument("--only", help="comma-separated dashboards to serve (default: all)")
    serve.add_argument("--no-scheduler", action="store_true", help="refresh only on start-up and on demand")
    serve.set_defaults(func=cmd_serve)

    validate = with_config(sub.add_parser("validate", help="check dashboards; --run also runs their queries"))
    validate.add_argument("dashboards", nargs="*", help="dashboard folders to check (default: all)")
    validate.add_argument("--run", action="store_true", help="run every query and transform against the sources")
    validate.set_defaults(func=cmd_validate)

    export = with_config(
        sub.add_parser("export", help="write a static copy of the dashboards open to everyone, for any static host")
    )
    export.add_argument("out", help="directory to write; emptied first")
    export.add_argument("--base", default="/", help="the path the copy is served under, e.g. /dashsmith/ (default: /)")
    export.add_argument("--only", help="comma-separated dashboards to export (default: all open to everyone)")
    export.set_defaults(func=cmd_export)

    init = sub.add_parser("init", help="create a new project: dashsmith.yml, a first dashboard, an authoring guide")
    init.add_argument("directory", nargs="?", default=".")
    init.set_defaults(func=cmd_init)

    sources = sub.add_parser("sources", help="list the installed data source types, plugins included")
    sources.set_defaults(func=cmd_sources)

    stores = sub.add_parser("stores", help="list the installed store types, plugins included")
    stores.set_defaults(func=cmd_stores)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except Exception as exc:  # a clean message, not a traceback, for configuration errors
        from dashsmith.access import AccessError
        from dashsmith.config import ConfigError
        from dashsmith.sources import SourceConfigError
        from dashsmith.stores import StoreConfigError, StoreError

        if isinstance(exc, AccessError | ConfigError | SourceConfigError | StoreConfigError | StoreError):
            print(f"dashsmith: {exc}", file=sys.stderr)
            return 2
        raise
