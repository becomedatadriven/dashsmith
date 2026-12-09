from pathlib import Path

import pytest

from dashsmith.access import Access, AccessError, Rule, load_access, matches
from dashsmith.registry import Dashboard, Space

ALL = {"default", "fin", "hr", "ops", "open"}


def load(tmp_path: Path, text: str, names=ALL) -> Access:
    path = tmp_path / "access.yml"
    path.write_text(text)
    return load_access(path, set(names))


@pytest.mark.parametrize("text", [None, "", "spaces:\n"])
def test_missing_empty_and_null_files_open_everything(tmp_path, text):
    path = tmp_path / "access.yml"
    if text is not None:
        path.write_text(text)
    access = load_access(path, {"default", "fin"})
    assert access == Access()
    assert access.visible_spaces("a@x.com", {"default", "fin"}) == {"default", "fin"}


def test_restricted_space_by_email_group_domain_token(tmp_path):
    a = load(
        tmp_path,
        "groups: {finance: [fiona@acme.com]}\n"
        'spaces: {fin: [finance, cfo@acme.com], hr: ["@hr.acme.com"], ops: [9f2c.access]}\n',
    )
    v = lambda who: a.visible_spaces(who, ALL)  # noqa: E731
    assert v("fiona@acme.com") == {"default", "fin", "open"}
    assert v("cfo@acme.com") == {"default", "fin", "open"}
    assert v("ion@hr.acme.com") == {"default", "hr", "open"}
    assert v("9f2c.access") == {"default", "ops", "open"}
    assert v("x@acme.com") == {"default", "open"}


def test_domain_is_exact():
    assert matches("@hr.acme.com", "a@hr.acme.com")
    assert not matches("@hr.acme.com", "a@sub.hr.acme.com")
    assert not matches("@hr.acme.com", "a@acme.com")
    assert not matches("@hr.acme.com", "hr.acme.com.access")


def test_identity_is_normalised(tmp_path):
    assert matches("fiona@acme.com", "  Fiona@ACME.com ")
    assert matches("@hr.acme.com", "ION@HR.ACME.COM")
    a = load(tmp_path, 'spaces: {hr: ["@HR.acme.com"]}\n')
    assert "hr" in a.visible_spaces("ION@HR.ACME.COM", ALL)


def test_admin_sees_everything(tmp_path):
    a = load(
        tmp_path,
        "admins: [data-team, cto@acme.com]\n"
        "groups: {data-team: [l@acme.com], bad: [l@acme.com]}\n"
        "spaces: {fin: {allow: [x@acme.com], deny: [bad]}}\n",
    )
    assert a.visible_spaces("l@acme.com", ALL) == ALL
    assert a.visible_spaces("cto@acme.com", ALL) == ALL
    assert a.visible_spaces("z@acme.com", ALL) == ALL - {"fin"}


ACME = """
admins: [data-engineers]
groups:
  everyone: ["@acme.com"]
  data-engineers: [alice@acme.com, bob@acme.com]
  data: [data-engineers, dave@acme.com, erin@acme.com]
  client-x: ["@client-x.com", frank@acme.com]
x-internal: &internal {deny: [client-x]}
spaces:
  default: *internal
  growth: *internal
  finance: [data, cfo@acme.com]
  client-x: {allow: [client-x, data]}
  board: {allow: [everyone], deny: [client-x]}
"""
ACME_SPACES = {"default", "growth", "finance", "client-x", "board", "product"}


def test_deny_and_allow(tmp_path):
    a = load(tmp_path, ACME, ACME_SPACES)
    v = lambda who: a.visible_spaces(who, ACME_SPACES)  # noqa: E731
    assert v("dave@acme.com") == {"default", "growth", "finance", "client-x", "board", "product"}
    assert v("x@acme.com") == {"default", "growth", "board", "product"}
    assert v("carol@client-x.com") == {"client-x", "product"}
    # In `everyone` through the domain and in the denied `client-x`: deny wins.
    assert v("frank@acme.com") == {"client-x", "product"}
    assert v("alice@acme.com") == ACME_SPACES


def test_nested_groups_and_many_groups(tmp_path):
    a = load(
        tmp_path,
        "groups: {data: [engineers], engineers: [e@x.com], a: [p@x.com], b: [p@x.com], c: [p@x.com]}\n"
        "spaces: {fin: [data], hr: [a], ops: [b], open: [c]}\n",
    )
    assert a.members("data") == {"e@x.com"}
    assert "fin" in a.visible_spaces("e@x.com", ALL)
    assert a.visible_spaces("p@x.com", ALL) == {"default", "hr", "ops", "open"}


def test_star_domain_alias(tmp_path):
    a = load(tmp_path, 'spaces: {fin: ["*@acme.com"]}\n')
    assert a.spaces["fin"] == Rule(allow=("@acme.com",))
    assert "fin" in a.visible_spaces("a@acme.com", ALL)
    assert "fin" not in a.visible_spaces("a@other.in", ALL)


def test_no_identity_sees_everything(tmp_path):
    a = load(tmp_path, "spaces: {fin: [a@x.com]}\n")
    assert a.visible_spaces(None, ALL) == ALL


def test_errors_are_all_reported(tmp_path):
    with pytest.raises(AccessError) as e:
        load(
            tmp_path,
            "owners: [a@x.com]\n"
            "x-anything: {}\n"
            "admins: [finanse]\n"
            "groups: {a: [b], b: [a], Bad Name: [c@x.com]}\n"
            "spaces:\n"
            "  finanse: [a@x.com]\n"
            "  fin: []\n"
            "  hr: {deny: []}\n"
            "  ops: {allow: [a@x.com], block: [b@x.com]}\n",
        )
    text = str(e.value)
    for fragment in ["owners", "finanse", "spaces.fin", "hr", "block", "cycle", "Bad Name"]:
        assert fragment in text
    assert "x-anything" not in text


def test_x_keys_alone_are_fine(tmp_path):
    assert load(tmp_path, "x-anything: {}\n") == Access()


def test_can_open_uses_dashboard_space(tmp_path):
    a = load(tmp_path, "spaces: {fin: [m@x.com]}\n")
    d = Dashboard(slug="b", title="B", description="", owner="", refresh="", page="", space="fin")
    assert a.can_open("m@x.com", d)
    assert not a.can_open("n@x.com", d)
    assert a.can_open(None, d)


def test_describe_lists_who(tmp_path):
    a = load(
        tmp_path,
        "admins: [data-team, cto@acme.com]\n"
        "groups: {data-team: [l@acme.com], outer: [data-team, z@acme.com]}\n"
        "spaces: {fin: {allow: [outer], deny: [bad@x.com]}}\n",
        {"default", "fin"},
    )
    spaces = {"default": Space("default", "Default", order=0), "fin": Space("fin", "Finance", order=20)}
    out = "\n".join(a.describe(spaces, {"x": "default", "b": "fin"}))
    assert "default" in out and "open" in out
    assert "rule" in out and "b" in out
    assert "allow: outer (data-team (l@acme.com), z@acme.com)" in out
    assert "deny:  bad@x.com" in out
    assert "admins: data-team (l@acme.com), cto@acme.com" in out


@pytest.mark.parametrize(
    "text, message",
    [
        ("spaces: []\n", "spaces: must be a mapping"),
        ("spaces: false\n", "spaces: must be a mapping"),
        ("spaces: 0\n", "spaces: must be a mapping"),
        ("spaces: ''\n", "spaces: must be a mapping"),
        ('groups: ""\n', "groups: must be a mapping"),
        ("groups: []\n", "groups: must be a mapping"),
        ("groups: false\n", "groups: must be a mapping"),
    ],
)
def test_falsy_non_mapping_sections_are_errors(tmp_path, text, message):
    with pytest.raises(AccessError, match=message):
        load(tmp_path, text)


def test_null_sections_are_empty(tmp_path):
    assert load(tmp_path, "groups:\nspaces:\n") == Access()


@pytest.mark.parametrize(
    "text, key",
    [
        ("spaces: {fin: [a@x.com]}\nspaces: {hr: [b@x.com]}\n", "spaces"),
        ("spaces:\n  fin: [a@x.com]\n  fin: {deny: [b@x.com]}\n", "fin"),
        ("groups:\n  g: [a@x.com]\n  g: ['@evil.com']\nspaces: {fin: [g]}\n", "g"),
    ],
)
def test_duplicate_keys_are_errors(tmp_path, text, key):
    with pytest.raises(AccessError, match=f"'{key}' appears twice"):
        load(tmp_path, text)


def test_anchors_aliases_and_merge_keys_still_load(tmp_path):
    a = load(
        tmp_path,
        "x-internal: &internal {deny: [bad@x.com]}\n"
        "x-base: &base {allow: [a@x.com]}\n"
        "spaces:\n  fin: *internal\n  hr: *internal\n  ops:\n    <<: *base\n    deny: [bad@x.com]\n",
    )
    assert a.spaces["fin"] == a.spaces["hr"] == Rule(deny=("bad@x.com",))
    assert a.spaces["ops"] == Rule(allow=("a@x.com",), deny=("bad@x.com",))


@pytest.mark.parametrize("entry", ["*@*.evil.com", "**@evil.com", "a*@evil.com", "@*.evil.com"])
def test_wildcards_other_than_leading_star_domain_are_errors(tmp_path, entry):
    with pytest.raises(AccessError, match="neither a defined group"):
        load(tmp_path, f"spaces: {{fin: {{deny: ['{entry}']}}}}\n")


def test_explicit_key_overrides_a_merged_one(tmp_path):
    a = load(
        tmp_path,
        "x-base: &base {allow: [a@x.com]}\nspaces:\n  ops:\n    <<: *base\n    allow: [z@x.com]\n",
    )
    assert a.spaces["ops"] == Rule(allow=("z@x.com",))


def test_two_merge_sources_with_the_same_key_load(tmp_path):
    a = load(
        tmp_path,
        "x-a: &a {allow: [a@x.com]}\nx-b: &b {allow: [b@x.com]}\nspaces:\n  ops:\n    <<: [*a, *b]\n",
    )
    assert len(a.spaces["ops"].allow) == 1


def test_unhashable_key_is_an_access_error(tmp_path):
    with pytest.raises(AccessError, match="unsupported mapping key"):
        load(tmp_path, "? [a]\n: 1\n")


def _in(space: str) -> Dashboard:
    return Dashboard(slug="b", title="B", description="", owner="", refresh="", page="", space=space)


def test_export_defaults_to_allowed(tmp_path):
    a = load(tmp_path, 'spaces: {fin: ["@x.com"]}\n')
    assert a.can_export("a@x.com", _in("fin"))
    assert a.can_export("a@x.com", _in("default"))
    assert Access().can_export(None, _in("fin"))


def test_space_rule_can_turn_export_off(tmp_path):
    a = load(tmp_path, 'admins: [boss@x.com]\nspaces: {fin: {allow: ["@x.com"], export: false}}\n')
    assert not a.can_export("a@x.com", _in("fin"))
    assert a.can_export("boss@x.com", _in("fin"))
    assert a.can_export("a@x.com", _in("default"))
    assert a.visible_spaces("a@x.com", ALL) == ALL


def test_export_must_be_boolean(tmp_path):
    with pytest.raises(AccessError, match="spaces.fin.export: must be true or false"):
        load(tmp_path, 'spaces: {fin: {allow: ["@x.com"], export: "no"}}\n')


def test_rule_with_only_export_is_a_mapping_rule(tmp_path):
    a = load(tmp_path, "spaces: {fin: {export: false}}\n")
    assert a.restricted == []
    assert a.visible_spaces("a@y.com", ALL) == ALL
    assert not a.can_export("a@y.com", _in("fin"))


ROW_FILTERS = """\
admins: [boss@x.com]
groups: {north: [ana@x.com, "@north.x.com"]}
row_filters:
  route:
    datasets: [deliveries, other/stops]
    values:
      north: [NORTE]
      ana@x.com: [NORTE, CENTRO]
      nobody@x.com: []
  zone:
    datasets: [deliveries]
    values: {ana@x.com: [1]}
    unmatched: all
"""


def load_rows(tmp_path: Path, text: str = ROW_FILTERS, auth_mode: str | None = "proxy") -> Access:
    path = tmp_path / "access.yml"
    path.write_text(text)
    return load_access(path, ALL, auth_mode)


def test_row_scope_is_the_union_of_matching_entries(tmp_path):
    a = load_rows(tmp_path)
    assert a.row_scope("ana@x.com", "demo", "deliveries") == {"route": ("NORTE", "CENTRO"), "zone": (1,)}
    assert a.row_scope("x@north.x.com", "demo", "deliveries") == {"route": ("NORTE",)}
    assert a.row_scope("stranger@x.com", "demo", "deliveries") == {"route": ()}
    assert a.row_scope("nobody@x.com", "demo", "deliveries") == {"route": ()}
    assert a.row_scope("ana@x.com", "other", "stops") == {"route": ("NORTE", "CENTRO")}
    assert a.row_scope("ana@x.com", "demo", "stops") is None


def test_row_scope_is_none_for_admins_and_auth_none(tmp_path):
    a = load_rows(tmp_path)
    assert a.row_scope("boss@x.com", "demo", "deliveries") is None
    assert a.row_scope(None, "demo", "deliveries") is None
    assert not a.row_restricted("boss@x.com")
    assert not a.row_restricted(None)
    assert a.row_restricted("stranger@x.com")
    assert Access().row_scope("ana@x.com", "demo", "deliveries") is None


def test_row_restricted_follows_unmatched(tmp_path):
    every_filter_all = ROW_FILTERS.replace("nobody@x.com: []\n", "nobody@x.com: []\n    unmatched: all\n")
    a = load_rows(tmp_path, every_filter_all)
    assert a.row_restricted("ana@x.com")
    assert not a.row_restricted("stranger@x.com")
    assert load_rows(tmp_path).row_restricted("stranger@x.com")


def test_required_columns_per_dashboard_dataset(tmp_path):
    a = load_rows(tmp_path)
    demo = Dashboard(
        slug="demo",
        title="",
        description="",
        owner="",
        refresh="",
        page="",
        datasets={"deliveries": None, "stops": None},
    )
    other = Dashboard(slug="other", title="", description="", owner="", refresh="", page="", datasets={"stops": None})
    assert a.required_columns({"demo": demo, "other": other}) == {
        ("demo", "deliveries"): frozenset({"route", "zone"}),
        ("other", "stops"): frozenset({"route"}),
    }


def test_row_filters_need_auth(tmp_path):
    with pytest.raises(AccessError, match="row_filters needs auth: auth.mode is none"):
        load_rows(tmp_path, auth_mode="none")


@pytest.mark.parametrize("datasets", ["", "    datasets: []\n"])
def test_row_filter_datasets_are_required(tmp_path, datasets):
    text = f"row_filters:\n  route:\n{datasets}    values: {{ana@x.com: [N]}}\n"
    with pytest.raises(AccessError, match=r"row_filters.route.datasets is required"):
        load_rows(tmp_path, text)


def test_row_filter_entry_follows_space_entry_rules(tmp_path):
    text = "row_filters:\n  route:\n    datasets: [d]\n    values: {not-a-group: [N]}\n"
    with pytest.raises(AccessError, match="row_filters.route.values: 'not-a-group' is neither a defined group"):
        load_rows(tmp_path, text)


def test_row_filter_unmatched_is_deny_or_all(tmp_path):
    text = "row_filters:\n  route:\n    datasets: [d]\n    values: {ana@x.com: [N]}\n    unmatched: some\n"
    with pytest.raises(AccessError, match="row_filters.route.unmatched: must be deny or all"):
        load_rows(tmp_path, text)


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ("    datasets: [d]\n    values: {ana@x.com: N}\n", "row_filters.route.values.ana@x.com: must be a list"),
        ("    datasets: [d]\n    values: {ana@x.com: [[N]]}\n", "row_filters.route.values.ana@x.com: '\\['N'\\]'"),
        ("    datasets: [d]\n    values: [ana@x.com]\n", "row_filters.route.values: must be a mapping"),
        ("    datasets: [d]\n    values: {}\n    other: 1\n", "row_filters.route: unknown key 'other'"),
        ("    datasets: [a/b/c]\n    values: {}\n", "row_filters.route.datasets: 'a/b/c'"),
        ("    datasets: [Deliveries]\n    values: {}\n", "row_filters.route.datasets: 'Deliveries'"),
        ("    datasets: [Explorer/d]\n    values: {}\n", "row_filters.route.datasets: 'Explorer/d'"),
    ],
)
def test_row_filter_shape_errors(tmp_path, body, message):
    with pytest.raises(AccessError, match=message):
        load_rows(tmp_path, "row_filters:\n  route:\n" + body)


def test_row_filter_column_must_be_a_plain_name(tmp_path):
    text = 'row_filters:\n  "my route":\n    datasets: [d]\n    values: {}\n'
    with pytest.raises(AccessError, match="row_filters: 'my route' is not a column name"):
        load_rows(tmp_path, text)
