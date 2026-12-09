import textwrap

import pytest

from dashsmith.registry import DashboardError
from dashsmith.validate import page_problems
from tests.conftest import load, write_alert, write_dashboard


def make(tmp_path, sql=None, py=None, **meta):
    folder = write_dashboard(tmp_path, **meta)
    (folder / "views").mkdir()
    for name, text in (sql or {}).items():
        (folder / "views" / f"{name}.sql").write_text(text)
    for name, source in (py or {}).items():
        (folder / "views" / f"{name}.py").write_text(textwrap.dedent(source))
    return folder


def test_serve_defaults_to_browser(tmp_path):
    d = load(write_dashboard(tmp_path))
    assert d.datasets["rows"].serve == "browser"
    assert d.views == {} and d.filters == {}


def test_serve_query_is_read(tmp_path):
    d = load(write_dashboard(tmp_path, datasets={"rows": {"serve": "query"}}))
    assert d.datasets["rows"].serve == "query"


def test_serve_must_be_browser_or_query(tmp_path):
    folder = write_dashboard(tmp_path, datasets={"rows": {"serve": "both"}})
    with pytest.raises(DashboardError, match="serve of dataset rows must be browser or query"):
        load(folder)


def test_a_transform_cannot_be_serve_query(tmp_path):
    folder = write_dashboard(tmp_path, datasets={"t": {"serve": "query"}})
    (folder / "transforms").mkdir()
    (folder / "transforms" / "t.py").write_text("INPUTS = ['rows']\ndef build(rows):\n    return rows\n")
    with pytest.raises(DashboardError, match="transform t cannot be serve: query"):
        load(folder)


def test_a_transform_cannot_read_a_query_dataset(tmp_path):
    folder = write_dashboard(
        tmp_path, queries={"rows": "SELECT 1", "big": "SELECT 2"}, datasets={"big": {"serve": "query"}}
    )
    (folder / "transforms").mkdir()
    (folder / "transforms" / "t.py").write_text("INPUTS = ['big']\ndef build(big):\n    return big\n")
    with pytest.raises(DashboardError, match="transform t reads serve: query dataset big"):
        load(folder)


def test_an_alert_cannot_read_a_query_dataset(tmp_path):
    folder = write_dashboard(
        tmp_path,
        queries={"rows": "SELECT 1", "big": "SELECT 2"},
        datasets={"big": {"serve": "query"}},
        alerts={"a": {"notify": ["x"]}},
    )
    write_alert(folder, "a", "INPUTS = ['big']\ndef check(big):\n    return []\n")
    with pytest.raises(DashboardError, match="alert a reads serve: query dataset big"):
        load(folder)


def test_a_dataset_name_cannot_end_in_the_staging_suffix(tmp_path):
    folder = write_dashboard(tmp_path, queries={"rows": "SELECT 1", "big__staging": "SELECT 2"})
    with pytest.raises(DashboardError, match="big__staging.*__staging"):
        load(folder)


def test_a_view_py_needs_its_sql(tmp_path):
    folder = make(tmp_path, py={"trend": "def build(rows, params):\n    return rows\n"})
    with pytest.raises(DashboardError, match="views/trend.py has no views/trend.sql"):
        load(folder)


def test_a_view_in_dashboard_yml_needs_its_sql(tmp_path):
    folder = write_dashboard(tmp_path, views={"trend": {"max_rows": 5}})
    with pytest.raises(DashboardError, match="views.trend in dashboard.yml has no views/trend.sql"):
        load(folder)


def test_unknown_view_key(tmp_path):
    folder = make(tmp_path, sql={"trend": "SELECT 1"}, views={"trend": {"limit": 5}})
    with pytest.raises(DashboardError, match="unknown keys for view trend"):
        load(folder)


def test_view_settings_and_build(tmp_path):
    folder = make(
        tmp_path,
        sql={"trend": "SELECT 1", "other": "SELECT 2"},
        py={"trend": "def build(rows, params):\n    return rows\n"},
        views={"trend": {"description": "d", "max_rows": 7, "timeout": 2.5, "max_per_minute": 3}},
    )
    v = load(folder).views
    assert (v["trend"].description, v["trend"].max_rows, v["trend"].timeout_s) == ("d", 7, 2.5)
    assert v["trend"].max_per_minute == 3 and callable(v["trend"].build)
    assert v["other"].sql == "SELECT 2" and v["other"].build is None and v["other"].max_rows is None


def test_views_and_filters_load_in_declaration_order(tmp_path):
    folder = make(
        tmp_path,
        sql={"a": "SELECT 1", "b": "SELECT 2", "c": "SELECT 3"},
        views={"c": {}, "a": {}},
        filters={
            "zeta": {"type": "text"},
            "alpha": {"type": "select", "values": ["x", "y"], "multiple": True},
            "when": {"type": "date-range", "default": "last_30_days", "label": "When"},
        },
    )
    d = load(folder)
    assert list(d.views) == ["c", "a", "b"]
    assert list(d.filters) == ["zeta", "alpha", "when"]
    assert d.filters["alpha"].values == ("x", "y") and d.filters["alpha"].multiple is True
    assert d.filters["when"].label == "When" and d.filters["when"].default == "last_30_days"


def test_filter_options_view_is_marked(tmp_path):
    folder = make(
        tmp_path,
        sql={"states": "SELECT 1", "trend": "SELECT 2"},
        filters={"state": {"type": "select", "options": {"view": "states"}}},
    )
    d = load(folder)
    assert d.filters["state"].options_view == "states"
    assert d.views["states"].options_for == "state" and d.views["trend"].options_for == ""


def test_filter_options_view_must_exist(tmp_path):
    folder = make(tmp_path, filters={"state": {"type": "select", "options": {"view": "nope"}}})
    with pytest.raises(DashboardError, match="filter state: options view nope has no views/nope.sql"):
        load(folder)


def test_a_select_needs_values_or_options(tmp_path):
    folder = make(tmp_path, filters={"state": {"type": "select"}})
    with pytest.raises(DashboardError, match="filter state is a select and needs 'values' or 'options'"):
        load(folder)


@pytest.mark.parametrize(
    "decl, message",
    [
        ({"type": "slider"}, "type of filter f must be one of"),
        ({"type": "text", "bogus": 1}, "unknown keys for filter f"),
        ({"type": "number", "value": "bool"}, "value of filter f must be one of"),
        ({"type": "select", "values": "ab"}, "values of filter f must be a non-empty list"),
        ({"type": "text", "multiple": "yes"}, "multiple of filter f must be true or false"),
    ],
)
def test_filter_declaration_errors(tmp_path, decl, message):
    folder = make(tmp_path, filters={"f": decl})
    with pytest.raises(DashboardError, match=message):
        load(folder)


@pytest.mark.parametrize("name", ["__row_year", "__x"])
def test_filter_names_cannot_start_with_two_underscores(tmp_path, name):
    folder = make(tmp_path, filters={name: {"type": "text"}})
    with pytest.raises(DashboardError, match="internal bind names"):
        load(folder)


@pytest.mark.parametrize("name", ["when_from", "when_to"])
def test_filter_names_cannot_collide_with_a_date_range_bind(tmp_path, name):
    folder = make(tmp_path, filters={"when": {"type": "date-range"}, name: {"type": "text"}})
    with pytest.raises(DashboardError, match=f"filter {name} collides with the bind names of date-range 'when'"):
        load(folder)


def test_page_problems_report_unknown_views_and_query_datasets(tmp_path):
    folder = make(
        tmp_path,
        sql={"trend": "SELECT 1"},
        queries={"rows": "SELECT 1", "big": "SELECT 2"},
        datasets={"big": {"serve": "query"}},
    )
    (folder / "index.html").write_text(
        "<script>dash.view('trend'); dash.view('ghost'); dash.data('big'); dash.data('rows')</script>"
    )
    problems = page_problems(load(folder))
    assert problems == [
        "demo: index.html reads dash.data('big'), which is serve: query; read it through a view",
        "demo: index.html reads dash.view('ghost'), which is no view",
    ]
