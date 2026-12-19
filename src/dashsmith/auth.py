"""Who may see the dashboards.

- none:  everyone (local development, or a network that is already private).
- proxy: a reverse proxy signs people in and passes their email in a header. Behind Cloudflare Access the
         signed JWT it adds is verified too, since a header alone can be forged by anyone who reaches the app
         without going through the proxy. A gateway audience also admits tokens minted for another Access
         application that forwards its callers' tokens here (an API gateway): those requests read freely and
         change state only with X-Gateway-Write: 1.
- oidc:  the app signs people in itself with any OpenID Connect provider (Google, Okta, Entra ID, ...); the
         session is a signed cookie. Needs the `oidc` extra.

In every mode but none, allowed_domains / allowed_emails (when set) decide who of the signed-in people gets in.
"""

from __future__ import annotations

import html
import logging
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import quote

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from dashsmith.config import AuthConfig

log = logging.getLogger("dashsmith.auth")

# Paths anyone may reach: the load balancer's probe, the page assets, the sign-in flow itself.
PUBLIC_PREFIXES = ("/health", "/static/", "/auth/")

# The header a gateway sets on a request its caller asked to send as a write.
GATEWAY_WRITE_HEADER = "X-Gateway-Write"
# Methods a gateway request may use without it.
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


@dataclass(frozen=True)
class User:
    email: str
    # True when the token was accepted only for the gateway audience: the request came through the gateway.
    via_gateway: bool = False


def gateway_write(request: Request) -> bool:
    """True when the request came through the gateway and its caller sent it as a write."""
    user = getattr(request.state, "user", None)
    return bool(user and user.via_gateway and request.headers.get(GATEWAY_WRITE_HEADER) == "1")


class Unauthenticated(Exception):
    pass


class Forbidden(Exception):
    pass


def allowed(config: AuthConfig, email: str) -> bool:
    if not config.allowed_domains and not config.allowed_emails:
        return True
    email = email.lower()
    return email in config.allowed_emails or email.rsplit("@", 1)[-1] in config.allowed_domains


class CloudflareVerifier:
    """Checks the Cf-Access-Jwt-Assertion token against the team's signing keys and the application's audience, or
    the gateway's audience when one is set."""

    def __init__(self, team_domain: str, audience: str, gateway_audience: str = ""):
        import jwt

        self._jwt = jwt
        team = team_domain.removeprefix("https://").rstrip("/")
        self.issuer = f"https://{team}"
        self.audience = audience
        self.gateway_audience = gateway_audience
        self._keys = jwt.PyJWKClient(f"{self.issuer}/cdn-cgi/access/certs", cache_keys=True)

    def identify(self, token: str) -> tuple[str, bool]:
        """The token's email and whether it was accepted only for the gateway audience."""
        audiences = [a for a in (self.audience, self.gateway_audience) if a]
        try:
            key = self._keys.get_signing_key_from_jwt(token)
            claims = self._jwt.decode(token, key.key, algorithms=["RS256"], audience=audiences, issuer=self.issuer)
        except self._jwt.PyJWTError as exc:
            raise Unauthenticated(f"Cloudflare Access token rejected: {exc}") from exc
        email = claims.get("email")
        if not email:
            # A service token signs in with no email: it identifies itself by its common name.
            email = claims.get("common_name") or ""
        if not email:
            raise Unauthenticated("Cloudflare Access token carries no email")
        aud = claims.get("aud")
        aud = {aud} if isinstance(aud, str) else set(aud or ())
        return email, self.audience not in aud

    def email(self, token: str) -> str:
        return self.identify(token)[0]


def signed_in_email(claims: dict, email_claims: tuple[str, ...]) -> str:
    """The email of the person the provider signed in: the first of email_claims that holds an address.
    An `email` the provider marks unverified (email_verified false) is skipped."""
    for claim in email_claims:
        value = claims.get(claim)
        if claim == "email" and claims.get("email_verified") is False:
            continue
        if isinstance(value, str) and "@" in value:
            return value
    return ""


class Auth:
    def __init__(self, config: AuthConfig):
        self.config = config
        self.cloudflare = (
            CloudflareVerifier(
                config.cloudflare_team_domain, config.cloudflare_audience, config.cloudflare_gateway_audience
            )
            if config.mode == "proxy" and config.cloudflare_team_domain
            else None
        )
        self.oauth = None
        if config.mode == "oidc":
            try:
                from authlib.integrations.starlette_client import OAuth
            except ImportError as exc:  # pragma: no cover - depends on the install
                raise RuntimeError('auth.mode oidc needs the oidc extra: pip install "dashsmith[oidc]"') from exc
            self.oauth = OAuth()
            self.oauth.register(
                "oidc",
                server_metadata_url=config.issuer.rstrip("/") + "/.well-known/openid-configuration",
                client_id=config.client_id,
                client_secret=config.client_secret,
                client_kwargs={"scope": config.scopes},
            )

    def user(self, request: Request) -> User | None:
        """The signed-in user, None in mode none; raises Unauthenticated or Forbidden otherwise."""
        mode = self.config.mode
        if mode == "none":
            return None
        via_gateway = False
        if mode == "proxy":
            if self.cloudflare:
                token = request.headers.get("cf-access-jwt-assertion") or request.cookies.get("CF_Authorization")
                if not token:
                    raise Unauthenticated("no Cloudflare Access token")
                email, via_gateway = self.cloudflare.identify(token)
            else:
                email = request.headers.get(self.config.email_header, "")
                if not email:
                    raise Unauthenticated(f"no {self.config.email_header} header from the proxy")
        else:
            email = (request.session.get("user") or {}).get("email", "")
            if not email:
                raise Unauthenticated("not signed in")
        if not allowed(self.config, email):
            raise Forbidden(email)
        return User(email=email, via_gateway=via_gateway)

    def install(self, app: FastAPI, forbidden_page: Callable[[Request, str], Response] | None = None) -> None:
        """The access check on every request, and for oidc the session and the /auth routes.

        forbidden_page(request, email) renders the 403 for someone outside the project-wide rule; without it the
        403 is a bare paragraph."""

        def forbidden(request: Request, email: str) -> Response:
            if forbidden_page is not None:
                return forbidden_page(request, email)
            return HTMLResponse(f"<p>{html.escape(email)} has no access to these dashboards.</p>", status_code=403)

        @app.middleware("http")
        async def require_user(request: Request, call_next) -> Response:
            path = request.url.path
            if path.startswith(PUBLIC_PREFIXES):
                return await call_next(request)
            try:
                request.state.user = self.user(request)
            except Unauthenticated as exc:
                if self.config.mode == "oidc" and not path.startswith("/api/"):
                    return RedirectResponse(f"/auth/login?next={quote(str(request.url.path))}", status_code=302)
                log.info("refused %s: %s", path, exc)
                return JSONResponse({"detail": "sign-in required"}, status_code=401)
            except Forbidden as exc:
                log.info("forbidden %s for %s", path, exc)
                return forbidden(request, str(exc))
            user = request.state.user
            if user and user.via_gateway and request.method not in SAFE_METHODS and not gateway_write(request):
                log.info(
                    "refused %s %s through the gateway for %s: not sent as a write", request.method, path, user.email
                )
                detail = (
                    f"{request.method} changes state: through the gateway it needs {GATEWAY_WRITE_HEADER}: 1. "
                    "Send it again as a write: the gateway sets that header for callers allowed to write."
                )
                return JSONResponse({"detail": detail}, status_code=403)
            return await call_next(request)

        if self.oauth is None:
            return
        from starlette.middleware.sessions import SessionMiddleware

        # Added after require_user, so it runs first and the session is there when require_user reads it.
        app.add_middleware(
            SessionMiddleware,
            secret_key=self.config.session_secret,
            session_cookie="dashsmith_session",
            same_site="lax",
            https_only=True,
            max_age=7 * 24 * 3600,
        )
        client = self.oauth.oidc

        @app.get("/auth/login", include_in_schema=False)
        async def login(request: Request, next: str = "/"):
            request.session["next"] = next if next.startswith("/") and not next.startswith("//") else "/"
            return await client.authorize_redirect(request, str(request.url_for("auth_callback")))

        @app.get("/auth/callback", name="auth_callback", include_in_schema=False)
        async def callback(request: Request):
            token = await client.authorize_access_token(request)
            info = token.get("userinfo") or await client.userinfo(token=token)
            email = signed_in_email(info or {}, self.config.email_claims)
            if not email:
                return HTMLResponse("<p>Your provider gave no verified email.</p>", status_code=403)
            if not allowed(self.config, email):
                return forbidden(request, email)
            request.session["user"] = {"email": email}
            return RedirectResponse(request.session.pop("next", "/"), status_code=302)

        @app.get("/auth/logout", include_in_schema=False)
        async def logout(request: Request):
            request.session.clear()
            return RedirectResponse("/", status_code=302)
