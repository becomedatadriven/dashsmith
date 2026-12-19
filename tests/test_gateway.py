"""Requests behind Cloudflare Access, from the browser and through an API gateway that forwards its callers'
tokens minted for its own Access application."""

import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from dashsmith.config import AuthConfig, ConfigError, load_settings
from tests.test_alerts_page import client_for, project, settle

TEAM = "acme.cloudflareaccess.com"
AUD = "app-audience"
GATEWAY = "gateway-audience"
ACK = "/d/cloud-costs/alerts/over_budget/ack"
PRIVATE = rsa.generate_private_key(public_exponent=65537, key_size=2048)


class Keys:
    key = PRIVATE.public_key()

    def __init__(self, *args, **kwargs):
        pass

    def get_signing_key_from_jwt(self, token):
        return self


def token(aud, email="ann@acme.com", **claims):
    body = {"iss": f"https://{TEAM}", "aud": aud, "exp": int(time.time()) + 60, "email": email, **claims}
    return jwt.encode(body, PRIVATE, algorithm="RS256")


def bearer(aud, **claims):
    return {"Cf-Access-Jwt-Assertion": token(aud, **claims)}


@pytest.fixture
def gateway_client(tmp_path, monkeypatch):
    """A firing over_budget/AWS behind Cloudflare Access; the factory takes the gateway audience ("" = none)."""
    monkeypatch.setattr(jwt, "PyJWKClient", Keys)

    def make(gateway_audience=GATEWAY):
        fake = project(tmp_path, [{"provider": "AWS", "amount": 150}])
        auth = AuthConfig(
            mode="proxy",
            cloudflare_team_domain=TEAM,
            cloudflare_audience=AUD,
            cloudflare_gateway_audience=gateway_audience,
        )
        return client_for(tmp_path, fake, auth=auth)

    return make


def test_browser_token_reads_and_acknowledges_from_the_page(gateway_client):
    with gateway_client() as c:
        engine = settle(c)
        assert c.get("/d/cloud-costs/", headers=bearer(AUD)).status_code == 200
        assert c.get("/d/cloud-costs/", headers=bearer([AUD, "other"])).status_code == 200
        response = c.post(
            ACK,
            data={"key": "AWS", "reason": "on it"},
            headers={**bearer(AUD), "Origin": "https://dashboards.example.com"},
            follow_redirects=False,
        )
        assert response.status_code == 303
        assert engine.states.load(("cloud-costs", "over_budget", "AWS")).ack.by == "ann@acme.com"


def test_browser_token_never_passes_as_a_gateway_write(gateway_client):
    with gateway_client() as c:
        settle(c)
        headers = {**bearer(AUD), "X-Gateway-Write": "1"}
        response = c.post(ACK, json={"key": "AWS", "reason": "on it"}, headers=headers)
        assert response.status_code == 403


def test_gateway_reads_without_the_write_header(gateway_client):
    with gateway_client() as c:
        settle(c)
        alerts = c.get("/api/dashboards/cloud-costs/alerts", headers=bearer([GATEWAY]))
        assert alerts.status_code == 200
        assert c.get("/d/cloud-costs/alerts/", headers=bearer(GATEWAY)).status_code == 200


def test_gateway_post_without_the_write_header_is_403(gateway_client):
    with gateway_client() as c:
        engine = settle(c)
        refresh = c.post("/api/dashboards/cloud-costs/refresh", headers=bearer(GATEWAY))
        ack = c.post(ACK, json={"key": "AWS", "reason": "on it"}, headers=bearer(GATEWAY))
        assert refresh.status_code == ack.status_code == 403
        assert "X-Gateway-Write" in ack.json()["detail"]
        assert engine.states.load(("cloud-costs", "over_budget", "AWS")).ack is None


def test_gateway_write_acknowledges_as_the_caller(gateway_client):
    with gateway_client() as c:
        engine = settle(c)
        headers = {**bearer(GATEWAY, email="bob@acme.com"), "X-Gateway-Write": "1"}
        response = c.post(ACK, json={"key": "AWS", "reason": "one-off spike"}, headers=headers)
        assert response.status_code == 200
        assert response.json() == {
            "acknowledged": True,
            "dashboard": "cloud-costs",
            "alert": "over_budget",
            "key": "AWS",
            "by": "bob@acme.com",
        }
        ack = engine.states.load(("cloud-costs", "over_budget", "AWS")).ack
        assert (ack.by, ack.reason) == ("bob@acme.com", "one-off spike")
        again = c.post(ACK, json={"key": "GCP", "reason": "x"}, headers=headers)
        assert again.status_code == 409 and "nothing to acknowledge" in again.json()["detail"]
        bad = c.post(ACK, content=b"[1]", headers={**headers, "Content-Type": "application/json"})
        assert bad.status_code == 400


def test_wrong_audience_is_401(gateway_client):
    with gateway_client() as c:
        settle(c)
        assert c.get("/d/cloud-costs/", headers=bearer("other")).status_code == 401
        assert (
            c.get("/d/cloud-costs/", headers={"Cf-Access-Authenticated-User-Email": "ann@acme.com"}).status_code == 401
        )


def test_without_a_gateway_audience_gateway_tokens_are_refused(gateway_client):
    with gateway_client(gateway_audience="") as c:
        settle(c)
        assert c.get("/d/cloud-costs/", headers=bearer(GATEWAY)).status_code == 401
        assert c.get("/d/cloud-costs/", headers=bearer(AUD)).status_code == 200


def test_health_stays_public(gateway_client):
    with gateway_client() as c:
        settle(c)
        assert c.get("/health").status_code == 200
        assert c.get("/health/alerts").status_code in (200, 503)


def test_gateway_audience_needs_cloudflare_and_differs(tmp_path):
    def config(cloudflare):
        (tmp_path / "dashsmith.yml").write_text(
            "auth:\n  mode: proxy\n  proxy:\n    cloudflare:\n"
            + "".join(f"      {k}: {v}\n" for k, v in cloudflare.items())
        )
        return load_settings(tmp_path / "dashsmith.yml")

    ok = config({"team_domain": TEAM, "audience": AUD, "gateway_audience": GATEWAY})
    assert ok.auth.cloudflare_gateway_audience == GATEWAY
    with pytest.raises(ConfigError, match="gateway_audience"):
        config({"gateway_audience": GATEWAY})
    with pytest.raises(ConfigError, match="must differ"):
        config({"team_domain": TEAM, "audience": AUD, "gateway_audience": AUD})
