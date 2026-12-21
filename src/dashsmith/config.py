"""The project file, dashsmith.yml: where the dashboards are, the data sources, authentication, the page chrome.

Any string value may use ${VAR} or ${VAR:-default}; it is read from the environment when the file loads,
so secrets stay out of the file.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote

import yaml

ENV = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")
TOP_KEYS = {
    "title",
    "repo_url",
    "repo_ref",
    "repo_dir",
    "theme",
    "dashboards_dir",
    "cache_dir",
    "default_source",
    "sources",
    "auth",
    "scheduler",
    "public_url",
    "notifiers",
    "stores",
    "store",
    "views",
}
VIEW_SETTINGS = {"max_rows", "timeout", "workers", "cache_entries", "cache_rows"}
AUTH_MODES = {"none", "proxy", "oidc"}
THEMES = {"auto", "light", "dark"}


class ConfigError(ValueError):
    pass


def expand(value: Any, where: str = "", strict: bool = True) -> Any:
    """Replace ${VAR} and ${VAR:-default} in every string, recursively.

    An unset VAR with no default is an error, or an empty string when strict is False (checks that need
    the project's shape but none of its secrets, e.g. `dashsmith validate` in CI)."""
    if isinstance(value, dict):
        return {k: expand(v, f"{where}.{k}" if where else str(k), strict) for k, v in value.items()}
    if isinstance(value, list):
        return [expand(v, f"{where}[{i}]", strict) for i, v in enumerate(value)]
    if not isinstance(value, str):
        return value

    def sub(m: re.Match) -> str:
        name, default = m.group(1), m.group(2)
        if name in os.environ:
            return os.environ[name]
        if default is not None:
            return default
        if not strict:
            return ""
        raise ConfigError(f"{where}: environment variable {name} is not set and has no default")

    return ENV.sub(sub, value)


@dataclass(frozen=True)
class AuthConfig:
    mode: str = "none"
    allowed_domains: tuple[str, ...] = ()
    allowed_emails: tuple[str, ...] = ()
    # proxy: the header the reverse proxy sets to the signed-in user's email.
    email_header: str = "X-Forwarded-Email"
    # proxy behind Cloudflare Access: verify its signed JWT, not only the header.
    cloudflare_team_domain: str = ""
    cloudflare_audience: str = ""
    # The audience of an API gateway that forwards its callers' Access tokens: its requests read freely and change
    # state only with X-Gateway-Write: 1. Empty: tokens of other applications are refused.
    cloudflare_gateway_audience: str = ""
    # oidc
    issuer: str = ""
    client_id: str = ""
    client_secret: str = ""
    session_secret: str = ""
    scopes: str = "openid email profile"
    # The claims the signed-in person's email is read from, the first one present wins.
    email_claims: tuple[str, ...] = ("email",)


@dataclass(frozen=True)
class Settings:
    root: Path
    title: str = "Dashboards"
    repo_url: str = ""
    # The branch, tag or commit source links point at, and the project folder's path inside the repository
    # ("" when dashsmith.yml is at the repository's root).
    repo_ref: str = "main"
    repo_dir: str = ""
    # The theme a person sees until they pick one: auto (the system's), light or dark.
    theme: str = "auto"
    dashboards_dir: Path = Path("dashboards")
    cache_dir: Path = Path(".cache")
    default_source: str = ""
    sources: dict[str, dict] = field(default_factory=dict)
    auth: AuthConfig = field(default_factory=AuthConfig)
    scheduler: bool = True
    # The address people reach the app at, without a trailing slash; links in alerts start with it.
    public_url: str = ""
    notifiers: dict[str, dict] = field(default_factory=dict)
    # Where datasets are stored; empty is one DuckDB file in cache_dir (see dashsmith.stores.effective_stores).
    stores: dict[str, dict] = field(default_factory=dict)
    default_store: str = ""
    # Views: the most rows one returns, how long it may run, the threads that run them, the results kept and the
    # rows those results hold in all.
    view_max_rows: int = 50_000
    view_timeout_s: float = 30
    view_workers: int = 4
    view_cache_entries: int = 512
    view_cache_rows: int = 500_000
    # Restricts the app to these dashboards (folder names); empty is all.
    only: frozenset[str] = frozenset()

    def source_url(self, file: Path | None, line: int | None) -> str:
        """The page showing `file` (at `line`, when given) in the project's repository, in GitHub's URL shape
        `<repo_url>/blob/<repo_ref>/<repo_dir>/<path>#L<line>`. Empty without repo_url, or for a file outside the
        project folder."""
        if not self.repo_url or file is None:
            return ""
        try:
            relative = file.resolve().relative_to(self.root.resolve())
        except ValueError:
            return ""
        path = "/".join(p for p in (self.repo_dir, relative.as_posix()) if p)
        url = f"{self.repo_url.rstrip('/')}/blob/{quote(self.repo_ref, safe='/')}/{quote(path, safe='/')}"
        return f"{url}#L{line}" if line else url


def repo_settings(raw: dict, path: Path) -> dict[str, str]:
    """repo_ref and repo_dir of dashsmith.yml, checked; repo_dir without leading or trailing slashes."""
    ref = raw.get("repo_ref", Settings.repo_ref)
    if not isinstance(ref, str) or not ref.strip() or any(c.isspace() for c in ref.strip()):
        raise ConfigError(f"{path}: repo_ref must be a branch, tag or commit name, e.g. main")
    folder = raw.get("repo_dir") or ""
    if not isinstance(folder, str):
        raise ConfigError(f"{path}: repo_dir must be the project folder's path inside the repository, e.g. analytics")
    parts = [p for p in PurePosixPath(folder.strip().strip("/")).parts if p != "."]
    if ".." in parts:
        raise ConfigError(f"{path}: repo_dir must be a path inside the repository, without '..'")
    return {"repo_ref": ref.strip(), "repo_dir": "/".join(parts)}


def resolve_store_paths(options: dict, root: Path) -> dict:
    """A store's options with a duckdb `path` made absolute, relative to the project folder."""
    raw = options.get("path")
    if options.get("type") != "duckdb" or not isinstance(raw, str) or not raw:
        return options
    resolved = Path(raw).expanduser()
    return {**options, "path": str(resolved if resolved.is_absolute() else root / resolved)}


def view_settings(raw: Any, path: Path) -> dict[str, Any]:
    """The Settings fields of the `views:` mapping of dashsmith.yml."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: views must be a mapping of {sorted(VIEW_SETTINGS)}")
    unknown = set(raw) - VIEW_SETTINGS
    if unknown:
        raise ConfigError(f"{path}: unknown keys under views: {sorted(unknown)} (allowed: {sorted(VIEW_SETTINGS)})")
    out: dict[str, Any] = {}
    for key, field_name in (
        ("max_rows", "view_max_rows"),
        ("workers", "view_workers"),
        ("cache_entries", "view_cache_entries"),
        ("cache_rows", "view_cache_rows"),
    ):
        if key in raw:
            value = raw[key]
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ConfigError(f"{path}: views.{key} must be a positive integer")
            out[field_name] = value
    if "timeout" in raw:
        value = raw["timeout"]
        if isinstance(value, bool) or not isinstance(value, int | float) or value <= 0:
            raise ConfigError(f"{path}: views.timeout must be a positive number of seconds")
        out["view_timeout_s"] = float(value)
    return out


def load_settings(
    path: Path | None = None, *, only: set[str] | None = None, scheduler: bool | None = None, strict: bool = True
) -> Settings:
    """Read dashsmith.yml (DASHSMITH_CONFIG, or ./dashsmith.yml); paths in it are relative to its folder."""
    path = Path(path or os.environ.get("DASHSMITH_CONFIG", "dashsmith.yml")).resolve()
    if not path.is_file():
        raise ConfigError(f"{path} not found: run `dashsmith init` to create one")
    raw = yaml.safe_load(path.read_text()) or {}
    if not isinstance(raw, dict):
        raise ConfigError(f"{path} must be a mapping")
    unknown = set(raw) - TOP_KEYS
    if unknown:
        raise ConfigError(f"{path}: unknown keys {sorted(unknown)}")
    # Notifier options are always read leniently: a secret they need never stops a check or a start;
    # a notifier left without one fails to build and is reported then.
    raw_notifiers = raw.pop("notifiers", None)
    raw = expand(raw, strict=strict)
    raw["notifiers"] = expand(raw_notifiers, "notifiers", strict=False)
    root = path.parent

    sources = raw.get("sources") or {}
    if not isinstance(sources, dict) or not all(isinstance(v, dict) and v.get("type") for v in sources.values()):
        raise ConfigError(f"{path}: sources must map a name to a mapping with a 'type'")
    notifiers = raw.get("notifiers") or {}
    if not isinstance(notifiers, dict) or not all(isinstance(v, dict) and v.get("type") for v in notifiers.values()):
        raise ConfigError(f"{path}: notifiers must map a name to a mapping with a 'type'")
    default_source = str(raw.get("default_source") or (next(iter(sources)) if len(sources) == 1 else ""))
    if default_source and default_source not in sources:
        raise ConfigError(f"{path}: default_source '{default_source}' is not one of the sources {sorted(sources)}")

    stores = raw.get("stores") or {}
    if not isinstance(stores, dict) or not all(isinstance(v, dict) and v.get("type") for v in stores.values()):
        raise ConfigError(f"{path}: stores must map a name to a mapping with a 'type'")
    stores = {name: resolve_store_paths(options, root) for name, options in stores.items()}
    default_store = str(raw.get("store") or (next(iter(stores)) if len(stores) == 1 else ""))
    if default_store and default_store not in stores:
        raise ConfigError(f"{path}: store '{default_store}' is not one of the stores {sorted(stores)}")
    if len(stores) > 1 and not default_store:
        raise ConfigError(f"{path}: several stores are defined; name the default one with `store:`")

    auth_raw = raw.get("auth") or {"mode": "none"}
    mode = str(auth_raw.get("mode", "none"))
    if mode not in AUTH_MODES:
        raise ConfigError(f"{path}: auth.mode must be one of {sorted(AUTH_MODES)}")
    proxy = auth_raw.get("proxy") or {}
    cloudflare = proxy.get("cloudflare") or {}
    oidc = auth_raw.get("oidc") or {}
    auth = AuthConfig(
        mode=mode,
        allowed_domains=tuple(d.lower().lstrip("@") for d in auth_raw.get("allowed_domains") or ()),
        allowed_emails=tuple(e.lower() for e in auth_raw.get("allowed_emails") or ()),
        email_header=str(proxy.get("email_header", AuthConfig.email_header)),
        cloudflare_team_domain=str(cloudflare.get("team_domain", "")),
        cloudflare_audience=str(cloudflare.get("audience", "")),
        cloudflare_gateway_audience=str(cloudflare.get("gateway_audience", "")),
        issuer=str(oidc.get("issuer", "")),
        client_id=str(oidc.get("client_id", "")),
        client_secret=str(oidc.get("client_secret", "")),
        session_secret=str(oidc.get("session_secret", "")),
        scopes=str(oidc.get("scopes", AuthConfig.scopes)),
        email_claims=tuple(str(c) for c in oidc.get("email_claims") or AuthConfig.email_claims),
    )
    if strict and mode == "oidc" and not all([auth.issuer, auth.client_id, auth.client_secret, auth.session_secret]):
        raise ConfigError(f"{path}: auth.oidc needs issuer, client_id, client_secret and session_secret")
    if bool(auth.cloudflare_team_domain) != bool(auth.cloudflare_audience):
        raise ConfigError(f"{path}: auth.proxy.cloudflare needs both team_domain and audience")
    if auth.cloudflare_gateway_audience and not auth.cloudflare_audience:
        raise ConfigError(f"{path}: auth.proxy.cloudflare.gateway_audience needs team_domain and audience")
    if auth.cloudflare_gateway_audience and auth.cloudflare_gateway_audience == auth.cloudflare_audience:
        raise ConfigError(f"{path}: auth.proxy.cloudflare.gateway_audience must differ from audience")

    theme = str(raw.get("theme") or Settings.theme).strip().lower()
    if theme not in THEMES:
        raise ConfigError(f"{path}: theme must be one of {sorted(THEMES)}")

    sched = raw.get("scheduler", True)
    if scheduler is not None:
        sched = scheduler
    return Settings(
        root=root,
        title=str(raw.get("title") or Settings.title),
        repo_url=str(raw.get("repo_url") or ""),
        **repo_settings(raw, path),
        theme=theme,
        dashboards_dir=(root / str(raw.get("dashboards_dir", "dashboards"))).resolve(),
        # DASHSMITH_CACHE_DIR wins over the file: the container image points it at its /data volume.
        cache_dir=(root / (os.environ.get("DASHSMITH_CACHE_DIR") or str(raw.get("cache_dir", ".cache")))).resolve(),
        default_source=default_source,
        sources=sources,
        auth=auth,
        public_url=str(raw.get("public_url") or "").strip().rstrip("/"),
        notifiers=notifiers,
        stores=stores,
        default_store=default_store,
        scheduler=bool(sched) if not isinstance(sched, str) else sched.lower() not in ("0", "false", "no"),
        only=frozenset(only or ()),
        **view_settings(raw.get("views"), path),
    )
