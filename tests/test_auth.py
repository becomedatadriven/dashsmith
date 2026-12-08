import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from dashsmith.auth import Auth
from dashsmith.config import AuthConfig
from tests.conftest import FakeSource, write_dashboard
from tests.test_app import make_client

TEAM = "acme.cloudflareaccess.com"
AUD = "app-audience"


@pytest.fixture
def project(tmp_path):
    write_dashboard(tmp_path / "dashboards")
    return tmp_path


def test_none_lets_everyone_in(project):
    with make_client(project, FakeSource()) as c:
        assert c.get("/").status_code == 200


def test_proxy_needs_the_email_header(project):
    auth = AuthConfig(mode="proxy", allowed_domains=("acme.com",))
    with make_client(project, FakeSource(), auth=auth) as c:
        assert c.get("/").status_code == 401
        assert c.get("/", headers={"X-Forwarded-Email": "ann@acme.com"}).status_code == 200
        assert c.get("/", headers={"X-Forwarded-Email": "eve@other.com"}).status_code == 403
        assert c.get("/health").status_code == 200
        assert c.get("/static/dash.js").status_code == 200


def test_forbidden_page_escapes_the_email(project):
    auth = AuthConfig(mode="proxy", allowed_emails=("ann@acme.com",))
    with make_client(project, FakeSource(), auth=auth) as c:
        r = c.get("/", headers={"X-Forwarded-Email": "<script>x</script>@evil.com"})
    assert r.status_code == 403 and "<script>" not in r.text


def test_signed_in_user_shows_in_the_bar(project):
    auth = AuthConfig(mode="proxy")
    with make_client(project, FakeSource(), auth=auth) as c:
        assert "ann@acme.com" in c.get("/d/demo/", headers={"X-Forwarded-Email": "ann@acme.com"}).text


class Keys:
    def __init__(self, public_key):
        self.key = public_key

    def get_signing_key_from_jwt(self, token):
        return self


def cloudflare_auth(monkeypatch):
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    auth = Auth(AuthConfig(mode="proxy", cloudflare_team_domain=TEAM, cloudflare_audience=AUD))
    monkeypatch.setattr(auth.cloudflare, "_keys", Keys(private.public_key()))

    def token(**claims):
        body = {"iss": f"https://{TEAM}", "aud": AUD, "exp": int(time.time()) + 60, **claims}
        return jwt.encode(body, private, algorithm="RS256")

    return auth, token


def test_cloudflare_token_is_verified(monkeypatch):
    auth, token = cloudflare_auth(monkeypatch)
    assert auth.cloudflare.email(token(email="ann@acme.com")) == "ann@acme.com"
    assert auth.cloudflare.email(token(common_name="ci-service-token")) == "ci-service-token"
    for bad in (token(email="a@b.c", aud="other"), token(email="a@b.c", iss="https://evil.com")):
        with pytest.raises(Exception, match="rejected"):
            auth.cloudflare.email(bad)


def test_oidc_redirects_pages_and_refuses_api(project):
    auth = AuthConfig(
        mode="oidc",
        issuer="https://accounts.example.com",
        client_id="id",
        client_secret="secret",
        session_secret="s" * 32,
    )
    with make_client(project, FakeSource(), auth=auth) as c:
        r = c.get("/d/demo/", follow_redirects=False)
        assert r.status_code == 302 and r.headers["location"] == "/auth/login?next=/d/demo/"
        assert c.get("/api/dashboards").status_code == 401


def test_email_comes_from_the_first_claim_that_holds_one():
    from dashsmith.auth import signed_in_email

    entra = ("email", "preferred_username")
    assert signed_in_email({"preferred_username": "ann@acme.com"}, entra) == "ann@acme.com"
    assert signed_in_email({"email": "a@acme.com", "preferred_username": "b@acme.com"}, entra) == "a@acme.com"
    assert signed_in_email({"email": "a@acme.com", "email_verified": False}, ("email",)) == ""
    assert signed_in_email({"preferred_username": "ann@acme.com"}, ("email",)) == ""
    assert signed_in_email({"preferred_username": "not-an-address"}, entra) == ""


def test_email_claims_are_read_from_the_config(tmp_path):
    from dashsmith.config import load_settings

    (tmp_path / "dashboards").mkdir()
    (tmp_path / "dashsmith.yml").write_text(
        "auth:\n  mode: oidc\n  oidc:\n    issuer: https://login.microsoftonline.com/t/v2.0\n"
        "    client_id: c\n    client_secret: s\n    session_secret: x\n"
        "    email_claims: [email, preferred_username]\n"
    )
    assert load_settings(tmp_path / "dashsmith.yml").auth.email_claims == ("email", "preferred_username")


def test_forbidden_page_is_styled_403(project):
    auth = AuthConfig(mode="proxy", allowed_domains=("acme.com",), email_header="X-Email")
    with make_client(project, FakeSource(), auth=auth) as c:
        r = c.get("/d/demo/", headers={"X-Email": "a@evil.com"})
    assert r.status_code == 403
    assert "a@evil.com has no access to these dashboards." in r.text
    assert "dash.css" in r.text
