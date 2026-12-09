"""Isolation of spaces: someone who can open one space can neither see nor read any other.

Every viewer x every dashboard x every route is checked against an expected set of spaces written out by hand
from the visibility rule, never computed with `Access`.
"""

from __future__ import annotations

import pytest

from dashsmith.config import AuthConfig
from tests.conftest import FakeSource, write_dashboard, write_space
from tests.test_app import drain, make_client

# Space -> its dashboards. `default` holds the dashboards outside any space.
SPACES = {
    "default": ("infra", "ops-daily"),
    "growth": ("acq", "bgm"),
    "product": ("funnel",),
    "fin": ("budget", "cash"),
    "hr": ("people",),
    "board": ("pack",),
    "ops": ("sla",),
    # `fin` is a dashboard slug equal to the name of the `fin` space.
    "internal": ("roadmap", "fin"),
    "mixed": ("pnl",),
    "client-space": ("client-report",),
}
SPACE_OF = {slug: space for space, slugs in SPACES.items() for slug in slugs}
DASHBOARDS = sorted(SPACE_OF)

ACCESS_YML = """\
admins: [data-team]
groups:
  data-team: [admin@acme.com, ann@client.com]
  client: ["@client.com", dual@acme.com]
  fin-leads: [lead@acme.com]
  finance: [fin-leads, hrboss@acme.com, fiona@acme.com, cfo@client.com]
  ops-bots: [5e5e.access]
spaces:
  default:
    deny: [client]
  fin: [finance]
  hr: [hrboss@acme.com]
  board: ["@board.acme.com"]
  ops: [9f2c.access, ops-bots]
  internal:
    deny: [client]
  mixed:
    allow: ["@acme.com"]
    deny: [client]
  client-space: [client, finance]
"""

ALL = frozenset(SPACES)
FORBIDDEN = None  # outside the project-wide rule: 403 on every route

# name -> (identity, the spaces it may open), each set derived by hand from access.yml above.
VIEWERS: dict[str, tuple[str, frozenset[str] | None]] = {
    # In `finance` through the nested group `fin-leads`.
    "finance_member": (
        "lead@acme.com",
        frozenset({"default", "growth", "product", "fin", "internal", "mixed", "client-space"}),
    ),
    # In `finance` and named alone on `hr`.
    "member_of_two": (
        "hrboss@acme.com",
        frozenset({"default", "growth", "product", "fin", "hr", "internal", "mixed", "client-space"}),
    ),
    # In no group and no allow list: the spaces with no allow, plus `mixed` through `@acme.com`.
    "default_only": ("joe@acme.com", frozenset({"default", "growth", "product", "internal", "mixed"})),
    "admin": ("admin@acme.com", ALL),
    # `@board.acme.com` opens `board`; `@acme.com` does not match a subdomain, so `mixed` stays shut.
    "board_domain": ("pat@board.acme.com", frozenset({"default", "growth", "product", "board", "internal"})),
    # `fiona@acme.com` in `finance`, sent upper case.
    "mixed_case": (
        "FIONA@ACME.COM",
        frozenset({"default", "growth", "product", "fin", "internal", "mixed", "client-space"}),
    ),
    # allowed_domains matches exactly: a subdomain of board.acme.com is outside the project-wide rule.
    "subdomain": ("x@sub.board.acme.com", FORBIDDEN),
    "outsider": ("x@evil.com", FORBIDDEN),
    # A service token named on `ops`; `@acme.com` never matches a token, so `mixed` stays shut.
    "token_listed": ("9f2c.access", frozenset({"default", "growth", "product", "ops", "internal"})),
    # A service token named on `ops` through the group `ops-bots`.
    "token_in_group": ("5e5e.access", frozenset({"default", "growth", "product", "ops", "internal"})),
    "token_unlisted": ("7777.access", frozenset({"default", "growth", "product", "internal"})),
    # In `client`: denied in `default` and `internal`, allowed in `client-space`.
    "client_user": ("p@client.com", frozenset({"growth", "product", "client-space"})),
    # An acme member in `client`: `@acme.com` allows `mixed` but the deny wins; `client` opens `client-space`.
    "dual": ("dual@acme.com", frozenset({"growth", "product", "client-space"})),
    # Allowed by `finance`, denied by `client` (through @client.com): opens `fin`, but not the dashboard `fin`,
    # which sits in `internal`.
    "finance_client": ("cfo@client.com", frozenset({"growth", "product", "fin", "client-space"})),
    # An admin also in `client` (through @client.com): admins beat deny.
    "admin_in_client": ("ann@client.com", ALL),
}
IN_PROJECT = [name for name, (_, spaces) in VIEWERS.items() if spaces is not FORBIDDEN]


def title(slug: str) -> str:
    return f"Title-{slug}"


def dataset(slug: str, n: int = 0) -> str:
    return slug.replace("-", "_") + ("_a", "_b")[n]


def missing(slug: str) -> str:
    """A slug no dashboard has, as long as `slug`, so the two responses have the same content-length."""
    return ("zz-missing-" + "x" * 64)[: len(slug)]


def visible_dashboards(viewer: str) -> set[str]:
    return {slug for slug in DASHBOARDS if SPACE_OF[slug] in VIEWERS[viewer][1]}


# Each route: (method, path template).
ROUTES = {
    "page": ("GET", "/d/{slug}/"),
    "page_no_slash": ("GET", "/d/{slug}"),
    "page_upper": ("GET", "/d/{upper}/"),
    "api_state": ("GET", "/api/dashboards/{slug}"),
    "api_dataset": ("GET", "/api/dashboards/{slug}/datasets/{first}"),
    "api_refresh": ("POST", "/api/dashboards/{slug}/refresh"),
}


def url(route: str, slug: str, first: str) -> str:
    return ROUTES[route][1].format(slug=slug, upper=slug.upper(), first=first)


def build_project(root):
    dashboards = root / "dashboards"
    for space, slugs in SPACES.items():
        if space != "default":
            write_space(dashboards, space, title=f"Space-{space}", description=f"About-{space}")
        for slug in slugs:
            write_dashboard(
                dashboards,
                slug,
                queries={dataset(slug, 0): "SELECT 1 AS x", dataset(slug, 1): "SELECT 2 AS x"},
                space=None if space == "default" else space,
                title=title(slug),
                description=f"Desc-{slug}",
                owner=f"owner-{slug}@acme.com",
            )
    (root / "access.yml").write_text(ACCESS_YML)
    return root


@pytest.fixture(scope="module")
def project(tmp_path_factory):
    return build_project(tmp_path_factory.mktemp("isolation"))


@pytest.fixture(scope="module")
def client(project):
    auth = AuthConfig(
        mode="proxy",
        email_header="X-Email",
        allowed_domains=("acme.com", "board.acme.com", "client.com"),
        allowed_emails=("9f2c.access", "7777.access", "5e5e.access"),
    )
    with make_client(project, FakeSource(), auth=auth) as c:
        drain(c.app.state.refresher)
        yield c


def get(client, viewer: str, method: str, path: str):
    return client.request(method, path, headers={"X-Email": VIEWERS[viewer][0]})


def headers(response) -> dict[str, str]:
    return {k: v for k, v in response.headers.items() if k != "date"}


CASES = [
    pytest.param(viewer, slug, route, id=f"{viewer}-{slug}-{route}")
    for viewer in VIEWERS
    for slug in DASHBOARDS
    for route in ROUTES
]


@pytest.mark.parametrize(("viewer", "slug", "route"), CASES)
def test_every_route(client, viewer, slug, route):
    method = ROUTES[route][0]
    first = dataset(slug)
    response = get(client, viewer, method, url(route, slug, first))
    spaces = VIEWERS[viewer][1]

    if spaces is FORBIDDEN:
        assert response.status_code == 403
        assert "has no access to these dashboards" in response.text
        assert title(slug) not in response.text
        return

    # Slugs are lower case, so the upper-case path names no dashboard for anyone.
    if SPACE_OF[slug] in spaces and route != "page_upper":
        assert response.status_code == 200
        if route.startswith("page"):
            assert title(slug) in response.text
        elif route == "api_state":
            assert response.json()["slug"] == slug
        elif route == "api_dataset":
            assert response.json()["name"] == first
        else:
            assert "queued" in response.json()
        return

    other = missing(slug)
    reference = get(client, viewer, method, url(route, other, first))
    assert response.status_code == reference.status_code == 404
    if route.startswith("page"):
        assert response.content == reference.content
    else:
        # The API's 404 names the slug it was asked for.
        assert response.content == reference.content.replace(other.encode(), slug.encode())
    assert headers(response) == headers(reference)


def leak_strings(viewer: str) -> list[str]:
    """Every string that names a dashboard or space the viewer may not open."""
    spaces = VIEWERS[viewer][1]
    out = []
    for slug in DASHBOARDS:
        if SPACE_OF[slug] not in spaces:
            out += [f"/d/{slug}/", f'"{slug}"', title(slug), f"Desc-{slug}", f"owner-{slug}@acme.com"]
    for space in SPACES:
        if space != "default" and space not in spaces:
            out += [f"Space-{space}", f'data-space="{space}"', f"About-{space}"]
    if "default" not in spaces:
        out += [
            '<button class="nav-space-head" aria-expanded="true">Default</button>',
            '<h2 class="home-space">Default</h2>',
        ]
    return out


@pytest.mark.parametrize("viewer", IN_PROJECT)
def test_no_leak_in_html(client, viewer):
    open_slug = sorted(visible_dashboards(viewer))[0]
    strings = leak_strings(viewer)
    assert bool(strings) == (VIEWERS[viewer][1] != ALL)
    for path in ("/", f"/d/{open_slug}/", "/d/zz-missing/"):
        response = get(client, viewer, "GET", path)
        assert response.status_code == (404 if "missing" in path else 200), path
        # A space the viewer can open names itself in `data-space`; the dashboard `fin` shares the name of space `fin`.
        text = response.text
        for space in VIEWERS[viewer][1] or ():
            text = text.replace(f'data-space="{space}"', "")
        found = [s for s in strings if s in text]
        assert found == [], f"{viewer} {path} shows {found}"


@pytest.mark.parametrize("viewer", IN_PROJECT)
def test_api_list_is_exact(client, viewer):
    response = get(client, viewer, "GET", "/api/dashboards")
    assert response.status_code == 200
    assert sorted(d["slug"] for d in response.json()) == sorted(visible_dashboards(viewer))


@pytest.mark.parametrize("viewer", [name for name, (_, spaces) in VIEWERS.items() if spaces is FORBIDDEN])
def test_outsider_forbidden_everywhere(client, viewer):
    for path in ("/", "/api/dashboards", "/d/zz-missing/"):
        assert get(client, viewer, "GET", path).status_code == 403, path


def test_refused_never_reads_store_or_queues(client, monkeypatch):
    refresher = client.app.state.refresher
    drain(refresher)
    calls = []
    for method in ("meta", "rows", "read"):
        monkeypatch.setattr(refresher.store, method, lambda *a: calls.append(a))
    # Positive control: an allowed dataset request goes through the spy.
    allowed = get(client, "admin", "GET", url("api_dataset", "infra", dataset("infra")))
    assert allowed.status_code == 200
    assert calls != []
    calls.clear()
    refused = 0
    for viewer in VIEWERS:
        spaces = VIEWERS[viewer][1]
        for slug in DASHBOARDS:
            if spaces is not FORBIDDEN and SPACE_OF[slug] in spaces:
                continue
            for route in ROUTES:
                response = get(client, viewer, ROUTES[route][0], url(route, slug, dataset(slug)))
                assert response.status_code in (403, 404), (viewer, slug, route)
                refused += 1
    assert refused > 0
    assert calls == []
    assert not refresher.queued


def test_mode_none_sees_everything(tmp_path):
    with make_client(build_project(tmp_path), FakeSource()) as c:
        for slug in DASHBOARDS:
            response = c.get(f"/d/{slug}/")
            assert response.status_code == 200, slug
            assert title(slug) in response.text
        assert sorted(d["slug"] for d in c.get("/api/dashboards").json()) == DASHBOARDS


# A project with Default and restricted spaces only: a viewer who opens none of the restricted spaces gets the same
# pages as from the project without those folders, so nothing tells them a hidden space exists.
FLAT_DEFAULT = ("alpha", "beta")
FLAT_HIDDEN = {"secret": ("plans",), "board": ("pack",)}
FLAT_ACCESS = """\
spaces:
  secret: [boss@acme.com]
  board: ["@board.acme.com"]
"""


@pytest.fixture
def flat_pages(tmp_path):
    """The pages one viewer gets from the project without the restricted folders, then with them, on one cache."""
    dashboards = tmp_path / "dashboards"
    for slug in FLAT_DEFAULT:
        write_dashboard(dashboards, slug, title=title(slug), description=f"Desc-{slug}")
    auth = AuthConfig(mode="proxy", email_header="X-Email")
    paths = ("/", f"/d/{FLAT_DEFAULT[0]}/", "/d/missing/")

    def pages():
        with make_client(tmp_path, FakeSource(), auth=auth) as c:
            drain(c.app.state.refresher)
            return [c.get(path, headers={"X-Email": "joe@acme.com"}) for path in paths]

    without = pages()
    for space, slugs in FLAT_HIDDEN.items():
        write_space(dashboards, space, title=f"Space-{space}")
        for slug in slugs:
            write_dashboard(dashboards, slug, space=space, title=title(slug))
    (tmp_path / "access.yml").write_text(FLAT_ACCESS)
    return paths, without, pages()


def test_hidden_spaces_leave_default_flat(flat_pages):
    paths, without, with_hidden = flat_pages
    for path, a, b in zip(paths, without, with_hidden, strict=True):
        assert a.status_code == b.status_code == (404 if "missing" in path else 200), path
        assert a.content == b.content, path
    assert "Default</" not in with_hidden[0].text
