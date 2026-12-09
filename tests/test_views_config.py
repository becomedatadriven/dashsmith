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


def test_options_view_may_use_only_earlier_filters(tmp_path):
    folder = make(
        tmp_path,
        sql={"institutions": "SELECT i FROM t WHERE s IN :supplier", "suppliers": "SELECT 1"},
        filters={
            "institution": {"type": "select", "options": {"view": "institutions"}},
            "supplier": {"type": "select", "options": {"view": "suppliers"}},
        },
    )
    with pytest.raises(DashboardError, match="options view of institution uses :supplier, declared after it"):
        load(folder)


def test_options_view_may_use_only_earlier_filters_under_clickhouse_lexing(tmp_path):
    # ClickHouse reads \\' as an escaped quote, so :supplier is code there, not a comment.
    folder = make(
        tmp_path,
        sql={"institutions": "SELECT i, '\\' -- ' FROM t WHERE s IN :supplier", "suppliers": "SELECT 1"},
        filters={
            "institution": {"type": "select", "options": {"view": "institutions"}},
            "supplier": {"type": "select", "options": {"view": "suppliers"}},
        },
    )
    with pytest.raises(DashboardError, match="options view of institution uses :supplier, declared after it"):
        load(folder)


def test_options_view_may_use_an_earlier_date_range_bind(tmp_path):
    folder = make(
        tmp_path,
        sql={"states": "SELECT s FROM t WHERE d >= :period_from"},
        filters={"period": {"type": "date-range"}, "state": {"type": "select", "options": {"view": "states"}}},
    )
    assert load(folder).views["states"].options_for == "state"


def test_options_view_cannot_use_its_own_filter(tmp_path):
    folder = make(
        tmp_path,
        sql={"states": "SELECT s FROM t WHERE s IN :state"},
        filters={"state": {"type": "select", "options": {"view": "states"}}},
    )
    with pytest.raises(DashboardError, match="options view of state uses :state"):
        load(folder)


def test_two_filters_cannot_share_an_options_view(tmp_path):
    folder = make(
        tmp_path,
        sql={"states": "SELECT 1"},
        filters={
            "a": {"type": "select", "options": {"view": "states"}},
            "b": {"type": "select", "options": {"view": "states"}},
        },
    )
    with pytest.raises(DashboardError, match="filters a and b both use options view states"):
        load(folder)


def test_options_on_a_non_select_filter_is_refused(tmp_path):
    folder = make(tmp_path, sql={"v": "SELECT 1"}, filters={"q": {"type": "text", "options": {"view": "v"}}})
    with pytest.raises(DashboardError, match="filter q is not a select and cannot have options"):
        load(folder)


@pytest.mark.parametrize(
    "decl, message",
    [
        ({"type": "number", "default": "abc"}, "default of filter f"),
        ({"type": "number", "value": "int", "default": 1.5}, "default of filter f"),
        ({"type": "date", "default": "yesterday"}, "default of filter f"),
        ({"type": "date-range", "default": "last_century"}, "default of filter f"),
        ({"type": "text", "default": ["a"]}, "default of filter f"),
        ({"type": "select", "values": ["a"], "multiple": True, "default": [[1]]}, "default of filter f"),
        ({"type": "select", "values": ["a", "b"], "value": "int"}, "values of filter f: 'a'"),
        ({"type": "select", "values": [1, 2], "value": "date"}, "values of filter f: 1"),
    ],
)
def test_filter_default_and_values_are_type_checked(tmp_path, decl, message):
    with pytest.raises(DashboardError, match=message):
        load(make(tmp_path, filters={"f": decl}))


def test_valid_defaults_load(tmp_path):
    load(
        make(
            tmp_path,
            sql={"v": "SELECT 1"},
            filters={
                "a": {"type": "number", "default": 3},
                "b": {"type": "date-range", "default": "2026-01-01..2026-02-01"},
                "c": {"type": "select", "options": {"view": "v"}, "default": "latest"},
                "d": {"type": "select", "values": [1, 2], "value": "int", "default": 2},
                "e": {"type": "select", "values": ["x"], "multiple": True, "default": ["x"]},
            },
        )
    )
