from datetime import timedelta
from pathlib import Path

import pytest

from dashsmith.config import Settings, load_settings
from dashsmith.registry import DashboardError, Space, load_dashboard, load_spaces
from dashsmith.validate import validate
from tests.conftest import DEFAULT, SOURCES, load, load_root, write_alert, write_dashboard, write_space

SCAFFOLD = Path(__file__).resolve().parent.parent / "src" / "dashsmith" / "scaffold" / "dashboards"
DEMO = Path(__file__).resolve().parent.parent / "examples" / "demo" / "dashsmith.yml"


def check(root: Path) -> int:
    settings = Settings(
        root=root,
        dashboards_dir=root,
        default_source="warehouse",
        sources={"warehouse": {"type": "fake"}, "bq": {"type": "fake"}},
    )
    return validate(settings, [])


def test_loads_folder(tmp_path):
    folder = write_dashboard(tmp_path, queries={"a": "SELECT 1;\n", "b": "SELECT 2"})
    d = load(folder)
    assert d.slug == "demo"
    assert list(d.datasets) == ["a", "b"]
    assert d.datasets["a"].sql == "SELECT 1"


@pytest.mark.parametrize(
    "change, message",
    [
        (lambda f: (f / "index.html").unlink(), "index.html is missing"),
        (lambda f: (f / "queries" / "rows.sql").unlink(), "at least one .sql"),
        (lambda f: (f / "queries" / "Bad-Name.sql").write_text("SELECT 1"), "snake_case"),
        (lambda f: (f / "queries" / "rows.sql").write_text("SELECT 1 FORMAT CSV"), "must not set FORMAT"),
        (lambda f: (f / "dashboard.yml").write_text("title: x\nowner: y\nrefresh: 'every day'\n"), "cron"),
        (lambda f: (f / "dashboard.yml").write_text("title: x\nrefresh: '0 6 * * *'\n"), "'owner'"),
        (
            lambda f: (f / "dashboard.yml").write_text("title: x\nowner: y\nrefresh: '0 6 * * *'\ncolour: red\n"),
            "unknown keys",
        ),
    ],
)
def test_rejects_broken_folder(tmp_path, change, message):
    folder = write_dashboard(tmp_path)
    change(folder)
    with pytest.raises(DashboardError, match=message):
        load(folder)


def test_dataset_settings_must_match_a_query(tmp_path):
    folder = write_dashboard(tmp_path)
    (folder / "dashboard.yml").write_text(
        "title: x\nowner: y\nrefresh: '0 6 * * *'\ndatasets:\n  ghost:\n    stale_after_hours: 3\n"
    )
    with pytest.raises(DashboardError, match="no query or transform"):
        load(folder)


def test_load_all_reports_every_broken_folder(tmp_path):
    write_dashboard(tmp_path, "good")
    (write_dashboard(tmp_path, "bad-one") / "index.html").unlink()
    (write_dashboard(tmp_path, "bad-two") / "dashboard.yml").unlink()
    with pytest.raises(DashboardError) as exc:
        load_root(tmp_path)
    assert "bad-one" in str(exc.value) and "bad-two" in str(exc.value)


def test_validate_flags_unknown_dataset_reference(tmp_path, capsys):
    folder = write_dashboard(tmp_path)
    (folder / "index.html").write_text("<script>dash.data('nope')</script>")
    assert check(tmp_path) == 1
    assert "dash.data('nope')" in capsys.readouterr().err


def test_validate_accepts_calc_reference(tmp_path):
    folder = write_dashboard(tmp_path)
    (folder / "index.html").write_text("<script>dash.calc('sum', {inputs: ['rows']}); dash.data('sum')</script>")
    assert check(tmp_path) == 0


def test_scaffold_dashboards_are_valid():
    settings = Settings(
        root=SCAFFOLD,
        dashboards_dir=SCAFFOLD,
        default_source="clickhouse",
        sources={"clickhouse": {"type": "clickhouse"}},
    )
    assert validate(settings, []) == 0


def test_demo_dashboards_are_valid():
    settings = load_settings(DEMO, strict=False)
    assert validate(settings, ["flight-explorer"]) == 0
    assert validate(settings, []) == 0


def test_query_on_another_source(tmp_path):
    folder = write_dashboard(tmp_path)
    (folder / "queries" / "billing.bq.sql").write_text("SELECT 2")
    d = load(folder)
    assert d.datasets["rows"].source_name == "warehouse"
    assert d.datasets["billing"].source_name == "bq"
    assert d.datasets["billing"].sql == "SELECT 2"


def test_query_on_an_undefined_source(tmp_path):
    folder = write_dashboard(tmp_path)
    (folder / "queries" / "x.snow.sql").write_text("SELECT 2")
    with pytest.raises(DashboardError, match="source 'snow'"):
        load(folder)


def test_dataset_store_defaults_and_overrides(tmp_path):
    folder = write_dashboard(tmp_path, queries={"a": "SELECT 1", "b": "SELECT 2"}, datasets={"b": {"store": "big"}})
    d = load_dashboard(folder, SOURCES, DEFAULT, stores={"local", "big"}, default_store="local")
    assert d.datasets["a"].store == "local"
    assert d.datasets["b"].store == "big"


def test_dataset_on_an_unknown_store_is_an_error(tmp_path):
    folder = write_dashboard(tmp_path, queries={"rows": "SELECT 1"}, datasets={"rows": {"store": "nowhere"}})
    with pytest.raises(DashboardError, match="store 'nowhere', which dashsmith.yml does not define"):
        load_dashboard(folder, SOURCES, DEFAULT, stores={"local"})


def test_dataset_refresh_overrides_dashboard_cron(tmp_path):
    folder = write_dashboard(tmp_path, queries={"daily": "SELECT 1", "monthly": "SELECT 2"})
    (folder / "dashboard.yml").write_text(
        "title: x\nowner: y\nrefresh: '15 8 * * *'\ndatasets:\n  monthly:\n    refresh: '0 9 2 * *'\n"
    )
    d = load(folder)
    assert d.datasets["daily"].refresh == "15 8 * * *"
    assert d.datasets["monthly"].refresh == "0 9 2 * *"


def test_dataset_refresh_must_be_cron(tmp_path):
    folder = write_dashboard(tmp_path)
    (folder / "dashboard.yml").write_text(
        "title: x\nowner: y\nrefresh: '15 8 * * *'\ndatasets:\n  rows:\n    refresh: monthly\n"
    )
    with pytest.raises(DashboardError, match="dataset rows"):
        load(folder)


def fan_out(tmp_path, datasets_yaml: str, queries: dict[str, str] | None = None):
    folder = write_dashboard(tmp_path, queries=queries or {"orders": "SELECT 1 AS x"})
    (folder / "dashboard.yml").write_text(f"title: x\nowner: y\nrefresh: '0 6 * * *'\ndatasets:\n{datasets_yaml}")
    return load_dashboard(folder, {"eu", "us", "warehouse"}, "warehouse")


def test_one_query_runs_on_each_listed_source(tmp_path):
    d = fan_out(tmp_path, "  orders:\n    description: per region\n    sources: [eu, us]\n")
    assert list(d.datasets) == ["orders_eu", "orders_us"]
    assert [(ds.source_name, ds.sql, ds.description) for ds in d.datasets.values()] == [
        ("eu", "SELECT 1 AS x", "per region"),
        ("us", "SELECT 1 AS x", "per region"),
    ]


@pytest.mark.parametrize(
    ("datasets_yaml", "queries", "message"),
    [
        ("  orders:\n    sources: [eu, nowhere]\n", None, "source 'nowhere'"),
        ("  orders:\n    sources: eu\n", None, "must be a list"),
        ("  orders:\n    sources: [eu]\n", {"orders.us": "SELECT 1"}, "names its source"),
        ("  orders:\n    sources: [eu]\n", {"orders": "SELECT 1", "orders_eu": "SELECT 2"}, "two files make"),
    ],
)
def test_listed_sources_are_checked(tmp_path, datasets_yaml, queries, message):
    with pytest.raises(DashboardError, match=message):
        fan_out(tmp_path, datasets_yaml, queries)


def test_timezone_is_checked_and_reaches_every_dataset(tmp_path):
    folder = write_dashboard(tmp_path, timezone="America/Los_Angeles")
    assert {ds.timezone for ds in load(folder).datasets.values()} == {"America/Los_Angeles"}
    (folder / "dashboard.yml").write_text("title: x\nowner: y\nrefresh: '0 6 * * *'\ntimezone: Mars/Olympus\n")
    with pytest.raises(DashboardError, match="IANA"):
        load(folder)


def test_flat_project_is_all_default(tmp_path):
    for slug in ("a", "b", "c"):
        write_dashboard(tmp_path, slug)
    assert {d.space for d in load_root(tmp_path).values()} == {"default"}
    assert list(load_spaces(tmp_path)) == ["default"]


def test_space_folder_holds_dashboards(tmp_path):
    write_dashboard(tmp_path, "acq", space="growth")
    write_dashboard(tmp_path, "bgm", space="growth")
    write_dashboard(tmp_path, "infra")
    ds = load_root(tmp_path)
    assert ds["acq"].space == "growth"
    assert ds["bgm"].space == "growth"
    assert ds["infra"].space == "default"


def test_space_yml_and_defaults(tmp_path):
    write_space(tmp_path, "finance", title="Money", description="d", order=20)
    write_dashboard(tmp_path, "budget", space="finance")
    write_dashboard(tmp_path, "acq", space="growth")
    spaces = load_spaces(tmp_path)
    assert spaces["finance"] == Space("finance", "Money", "d", 20)
    assert spaces["growth"] == Space("growth", "Growth", "", 100)
    assert spaces["default"] == Space("default", "Default", "", 0)
    assert list(spaces) == ["default", "finance", "growth"]


def test_space_yml_unknown_key_fails(tmp_path):
    write_space(tmp_path, "finance", owner="x")
    write_dashboard(tmp_path, "budget", space="finance")
    with pytest.raises(DashboardError, match="owner"):
        load_spaces(tmp_path)


def test_folder_named_default_fails(tmp_path):
    write_dashboard(tmp_path, "default")
    with pytest.raises(DashboardError, match="reserved"):
        load_root(tmp_path)


def test_space_named_default_fails(tmp_path):
    write_dashboard(tmp_path, "budget", space="default")
    with pytest.raises(DashboardError, match="reserved"):
        load_root(tmp_path)


def test_space_subfolder_without_dashboard_yml_fails(tmp_path):
    write_dashboard(tmp_path, "budget", space="finance")
    (tmp_path / "finance" / "stray").mkdir()
    with pytest.raises(DashboardError, match="stray"):
        load_root(tmp_path)


@pytest.mark.parametrize("remaining", ["index.html", "queries"])
def test_dashboard_without_dashboard_yml_is_not_a_space(tmp_path, remaining):
    folder = write_dashboard(tmp_path, "budget")
    (folder / "dashboard.yml").unlink()
    if remaining == "queries":
        (folder / "index.html").unlink()
    else:
        for path in (folder / "queries").iterdir():
            path.unlink()
        (folder / "queries").rmdir()
    with pytest.raises(DashboardError) as exc:
        load_root(tmp_path)
    assert str(exc.value) == "budget: dashboard.yml is missing"
    with pytest.raises(DashboardError, match=r"^budget: dashboard.yml is missing$"):
        load_spaces(tmp_path)


def test_empty_space_fails(tmp_path):
    (tmp_path / "finance" / "_drafts" / "x").mkdir(parents=True)
    (tmp_path / "finance" / ".git").mkdir()
    with pytest.raises(DashboardError, match="finance"):
        load_root(tmp_path)


def test_duplicate_slug_across_spaces_fails(tmp_path):
    write_dashboard(tmp_path, "budget")
    write_dashboard(tmp_path, "budget", space="finance")
    with pytest.raises(DashboardError, match="budget"):
        load_root(tmp_path)


def test_slug_equal_to_space_name_is_fine(tmp_path):
    # A dashboard folder and a space folder cannot share a path, so the slug equals the name of
    # another space, and of its own space.
    write_dashboard(tmp_path, "finance", space="growth")
    write_dashboard(tmp_path, "budget", space="finance")
    write_dashboard(tmp_path, "ops", space="ops")
    ds = load_root(tmp_path)
    assert ds["finance"].space == "growth"
    assert ds["budget"].space == "finance"
    assert ds["ops"].space == "ops"


def test_only_filters_by_slug_inside_spaces(tmp_path):
    write_dashboard(tmp_path, "budget", space="finance")
    write_dashboard(tmp_path, "other", space="finance")
    write_dashboard(tmp_path, "infra")
    ds = load_root(tmp_path, only={"budget"})
    assert list(ds) == ["budget"]
    assert ds["budget"].space == "finance"


ALERT = """
    INPUTS = ["rows"]

    def check(rows):
        return []
"""


def alert_dashboard(tmp_path, alerts: dict | None = None, slug: str = "demo"):
    entries = {"over_budget": {"notify": ["local"]}} if alerts is None else alerts
    return write_dashboard(tmp_path, slug, alerts=entries)


def test_alert_is_loaded_with_its_routing(tmp_path):
    folder = alert_dashboard(
        tmp_path, {"over_budget": {"notify": ["local"], "owners": ["someone@example.com"], "remind_every": "4h"}}
    )
    write_alert(folder, "over_budget", ALERT)
    alert = load(folder).alerts["over_budget"]
    assert alert.title == "Over budget"
    assert alert.inputs == ("rows",)
    assert alert.notify == ("local",)
    assert alert.owners == ("someone@example.com",)
    assert alert.remind_every == timedelta(hours=4)
    assert alert.takes_now is False
    assert alert.check(rows=[]) == []


def test_alert_records_where_its_check_is_defined(tmp_path):
    folder = alert_dashboard(tmp_path)
    path = write_alert(folder, "over_budget", ALERT)
    alert = load(folder).alerts["over_budget"]
    assert alert.source_file == path.resolve()
    assert alert.source_line == 4


def test_alert_check_from_a_helper_points_at_the_helper(tmp_path):
    folder = alert_dashboard(tmp_path, slug="alert-source-helper")
    helper = write_alert(folder, "_rules", "\n\ndef check(rows):\n    return []\n")
    write_alert(folder, "over_budget", 'INPUTS = ["rows"]\nfrom ._rules import check\n')
    alert = load(folder).alerts["over_budget"]
    assert alert.source_file == helper.resolve()
    assert alert.source_line == 3


def test_alert_check_without_source_lines_points_at_the_file(tmp_path):
    folder = alert_dashboard(tmp_path)
    path = write_alert(
        folder,
        "over_budget",
        """
        import functools

        INPUTS = ["rows"]

        def _check(rows, limit):
            return []

        check = functools.partial(_check, limit=3)
        """,
    )
    alert = load(folder).alerts["over_budget"]
    assert alert.source_file == path.resolve()
    assert alert.source_line is None


DOCUMENTED = '''
    """Posts when a provider is over budget.

    One message per provider."""

    INPUTS = ["rows"]

    def check(rows):
        """What is firing now: one item per instance."""
        return []
'''


def test_alert_description_is_the_module_docstring(tmp_path):
    folder = alert_dashboard(tmp_path)
    write_alert(folder, "over_budget", DOCUMENTED)
    alert = load(folder).alerts["over_budget"]
    assert alert.description == "Posts when a provider is over budget.\n\nOne message per provider."


def test_alert_description_in_dashboard_yml_wins(tmp_path):
    folder = alert_dashboard(tmp_path, {"over_budget": {"notify": ["local"], "description": "  From the YAML.  "}})
    write_alert(folder, "over_budget", DOCUMENTED)
    assert load(folder).alerts["over_budget"].description == "From the YAML."


def test_alert_description_ignores_the_check_docstring(tmp_path):
    folder = alert_dashboard(tmp_path)
    write_alert(folder, "over_budget", DOCUMENTED.replace('"""Posts', 'X = """Posts'))
    assert load(folder).alerts["over_budget"].description == ""


def test_alert_defaults_and_now(tmp_path):
    folder = alert_dashboard(
        tmp_path, {"late": {"notify": ["local"]}, "quiet": {"notify": ["local"], "remind_every": "never"}}
    )
    write_alert(
        folder, "late", 'TITLE = "Data is late"\nINPUTS = ["rows"]\n\ndef check(rows, *, now):\n    return []\n'
    )
    write_alert(folder, "quiet", ALERT)
    d = load(folder)
    assert d.alerts["late"].title == "Data is late"
    assert d.alerts["late"].takes_now is True
    assert d.alerts["late"].remind_every == timedelta(hours=24)
    assert d.alerts["quiet"].remind_every is None


def test_alert_without_entry_is_error(tmp_path):
    folder = alert_dashboard(tmp_path, {})
    write_alert(folder, "over_budget", ALERT)
    with pytest.raises(DashboardError, match="alerts/over_budget.py has no entry under 'alerts'"):
        load(folder)


def test_entry_without_file_is_error(tmp_path):
    folder = alert_dashboard(tmp_path)
    with pytest.raises(DashboardError, match="no alerts/over_budget.py"):
        load(folder)


@pytest.mark.parametrize(
    "entry, message",
    [
        ({"notify": []}, "notify"),
        ({"notify": "local"}, "notify"),
        ({"notify": [1]}, "notify"),
        ({}, "notify"),
        ({"notify": ["local"], "owners": "a@example.com"}, "owners"),
        ({"notify": ["local"], "channel": "x"}, "unknown keys"),
        ("local", "mapping"),
        ({"notify": ["local"], "description": ""}, "description of alert over_budget must"),
        ({"notify": ["local"], "description": "   "}, "description of alert over_budget must"),
        ({"notify": ["local"], "description": ["a"]}, "description of alert over_budget must"),
    ],
)
def test_bad_alert_entry_is_error(tmp_path, entry, message):
    folder = alert_dashboard(tmp_path, {"over_budget": entry})
    write_alert(folder, "over_budget", ALERT)
    with pytest.raises(DashboardError, match=message):
        load(folder)


@pytest.mark.parametrize("value", ["soon", "0h", "24", 24])
def test_bad_remind_every_is_error(tmp_path, value):
    folder = alert_dashboard(tmp_path, {"over_budget": {"notify": ["local"], "remind_every": value}})
    write_alert(folder, "over_budget", ALERT)
    with pytest.raises(DashboardError, match="remind_every"):
        load(folder)


def test_alert_unknown_input_is_error(tmp_path):
    folder = alert_dashboard(tmp_path)
    write_alert(folder, "over_budget", 'INPUTS = ["ghost"]\n\ndef check(ghost):\n    return []\n')
    with pytest.raises(DashboardError, match=r"over_budget reads unknown datasets: \['ghost'\]"):
        load(folder)


@pytest.mark.parametrize(
    "body, message",
    [
        ("def check(rows):\n    return []\n", "INPUTS"),
        ('INPUTS = ["rows"]\n', "check"),
        ('INPUTS = ["rows"]\nTITLE = 3\n\ndef check(rows):\n    return []\n', "TITLE"),
        ("import no_such_module_xyz\n", "fails to import"),
    ],
)
def test_broken_alert_module_is_error(tmp_path, body, message):
    folder = alert_dashboard(tmp_path)
    write_alert(folder, "over_budget", body)
    with pytest.raises(DashboardError, match=message):
        load(folder)


def test_alert_helpers_not_alerts(tmp_path):
    folder = alert_dashboard(tmp_path, slug="alert-helpers")
    write_alert(folder, "_limits", "LIMIT = 100\n")
    write_alert(
        folder,
        "over_budget",
        'from ._limits import LIMIT\n\nINPUTS = ["rows"]\n\ndef check(rows):\n    return [LIMIT]\n',
    )
    d = load(folder)
    assert list(d.alerts) == ["over_budget"]
    assert d.alerts["over_budget"].check(rows=[]) == [100]


def test_alert_name_must_be_snake_case(tmp_path):
    folder = alert_dashboard(tmp_path, {"Over-budget": {"notify": ["local"]}})
    write_alert(folder, "Over-budget", ALERT)
    with pytest.raises(DashboardError, match="snake_case"):
        load(folder)


def test_alert_fire_after_and_resolve_after_default_to_one(tmp_path):
    folder = alert_dashboard(tmp_path)
    write_alert(folder, "over_budget", ALERT)
    alert = load(folder).alerts["over_budget"]
    assert alert.fire_after == 1
    assert alert.resolve_after == 1
    assert alert.takes_firing is False


def test_alert_fire_after_and_resolve_after_are_read(tmp_path):
    folder = alert_dashboard(tmp_path, {"over_budget": {"notify": ["local"], "fire_after": 2, "resolve_after": 3}})
    write_alert(folder, "over_budget", ALERT)
    alert = load(folder).alerts["over_budget"]
    assert alert.fire_after == 2
    assert alert.resolve_after == 3


@pytest.mark.parametrize("key", ["fire_after", "resolve_after"])
@pytest.mark.parametrize("value", [0, -1, 101, "30m", "2", True, 1.5, None])
def test_bad_fire_after_or_resolve_after_is_error(tmp_path, key, value):
    folder = alert_dashboard(tmp_path, {"over_budget": {"notify": ["local"], key: value}})
    write_alert(folder, "over_budget", ALERT)
    with pytest.raises(DashboardError, match=rf"{key} of alert over_budget counts scheduled refreshes"):
        load(folder)


def test_alert_check_declaring_firing_takes_it(tmp_path):
    folder = alert_dashboard(tmp_path)
    write_alert(folder, "over_budget", 'INPUTS = ["rows"]\n\ndef check(rows, *, now, firing):\n    return []\n')
    alert = load(folder).alerts["over_budget"]
    assert alert.takes_firing is True
    assert alert.takes_now is True
