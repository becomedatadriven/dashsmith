# Authentication

`auth.mode` decides who may open the dashboards. In `proxy` and `oidc` mode, `allowed_domains` and
`allowed_emails` narrow it further; with neither set, everyone who signs in gets in.

`/health` (with [`/health/alerts`](alerts.md#health-check)) and `/static/` are always public.

To give some people only some dashboards, group them in spaces: [docs/spaces.md](spaces.md).

## none

Everyone. For local work, or a network that is already private.

## proxy

A reverse proxy signs people in and passes their email in a header: oauth2-proxy, Pomerium, an ingress with
external auth, Cloudflare Access.

```yaml
auth:
  mode: proxy
  allowed_domains: [acme.com]
  proxy:
    email_header: X-Forwarded-Email      # the default; oauth2-proxy sets it
```

The app trusts the header, so it must be reachable only through the proxy.

### Behind Cloudflare Access

Cloudflare signs a JWT for every request. With `cloudflare` set, dashsmith verifies that token against your
team's keys and the application's audience tag, and reads the email from it; the header is not used.

```yaml
auth:
  mode: proxy
  proxy:
    cloudflare:
      team_domain: acme.cloudflareaccess.com
      audience: ${CF_ACCESS_AUD}         # the Application Audience (AUD) tag
```

A service token signs in with no email; its common name stands in for one, so list it in `allowed_emails`.

#### Through an API gateway

An API gateway in front of several apps can sign people in through its own Access application and forward
each caller's token to the app. `gateway_audience` is that application's audience tag: dashsmith then accepts
tokens minted for it too, and reads the caller's email from them.

```yaml
auth:
  mode: proxy
  proxy:
    cloudflare:
      team_domain: acme.cloudflareaccess.com
      audience: ${CF_ACCESS_AUD}
      gateway_audience: ${CF_ACCESS_GATEWAY_AUD}   # the gateway's own Access application
```

A request whose token carries the gateway's audience and not the app's is a gateway request:

- `GET`, `HEAD` and `OPTIONS` pass like any signed-in request, under the same access rules.
- Any other method needs the header `X-Gateway-Write: 1`, which the gateway sets only for callers it lets
  write; without it the answer is 403. A gateway request has no `Origin`, so this header stands in for the
  same-origin check where the app makes one (acknowledging an alert).
- A browser token never counts as a gateway request, with or without the header.

The app checks the token, not the network path: a gateway token sent straight to the app's port is accepted
the same way, so keep the port reachable only from the load balancer and the gateway. Without
`gateway_audience`, tokens of other Access applications are refused (401).

## oidc

dashsmith signs people in itself with an OpenID Connect provider: Google, Okta, Microsoft Entra ID, Auth0,
Keycloak. Needs the `oidc` extra (the image has it).

```yaml
auth:
  mode: oidc
  allowed_domains: [acme.com]
  oidc:
    issuer: https://accounts.google.com
    client_id: ${OIDC_CLIENT_ID}
    client_secret: ${OIDC_CLIENT_SECRET}
    session_secret: ${DASHSMITH_SESSION_SECRET}   # a long random string
```

Register `https://<your host>/auth/callback` as the redirect URI. Sessions last seven days in a signed,
HTTPS-only cookie. Only a verified email gets in.

`email_claims` (default `[email]`) lists the claims the email is read from; the first one present wins.

Microsoft Entra ID: an app registration with "Accounts in this organizational directory only", a web redirect
URI `https://<your host>/auth/callback`, and a client secret. The issuer is
`https://login.microsoftonline.com/<tenant id>/v2.0`. Entra puts `email` in the token only for people whose
account has a mailbox address; `preferred_username` (the sign-in name, `name@company.com`) is always there:

```yaml
  oidc:
    issuer: https://login.microsoftonline.com/${ENTRA_TENANT_ID}/v2.0
    client_id: ${OIDC_CLIENT_ID}
    client_secret: ${OIDC_CLIENT_SECRET}
    session_secret: ${DASHSMITH_SESSION_SECRET}
    email_claims: [email, preferred_username]
```

With a single-tenant registration only people of that directory can sign in. To let in only a group, set
"Assignment required" on the app's enterprise application and assign the group to it.

Google: an OAuth client of type "Web application" in Google Cloud. For a Workspace domain, `allowed_domains`
is what keeps other Google accounts out.
