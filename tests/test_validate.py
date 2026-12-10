from dashsmith import validate as validate_module
from dashsmith.config import Settings
from dashsmith.validate import validate
from tests.conftest import FakeSource, write_alert, write_dashboard

ALERT = """
    INPUTS = ["rows"]
    TITLE = "Cloud spend over budget"

    def check(rows):
        return [
            {"key": r["provider"], "summary": f"{r['provider']} at {r['amount']}"} for r in rows if r["amount"] > 100
        ]
"""


def project(tmp_path, notify=("data-alerts",), entry=None, **settings) -> Settings:
    folder = write_dashboard(
        tmp_path / "dashboards",
        "cloud-costs",
        queries={"rows": "SELECT spend"},
        title="Cloud costs",
        alerts={"over_budget": {"notify": list(notify), **(entry or {})}},
    )
    write_alert(folder, "over_budget", ALERT)
    defaults = {
        "public_url": "https://dashboards.example.com",
        "notifiers": {"data-alerts": {"type": "log"}},
    }
    return Settings(
        root=tmp_path,
        dashboards_dir=tmp_path / "dashboards",
        cache_dir=tmp_path / "cache",
        default_source="warehouse",
        sources={"warehouse": {"type": "fake"}},
        **(defaults | settings),
    )


def test_validate_accepts_alerts(tmp_path, capsys):
    assert validate(project(tmp_path), []) == 0
    assert "cloud-costs: 1 datasets, 1 alerts" in capsys.readouterr().out


def test_validate_unknown_notifier(tmp_path, capsys):
    assert validate(project(tmp_path, notify=("data-alerts", "pager")), []) == 1
    err = capsys.readouterr().err
    assert "cloud-costs: alert over_budget notifies 'pager', which dashsmith.yml does not define" in err


def test_validate_needs_public_url(tmp_path, capsys):
    assert validate(project(tmp_path, public_url=""), []) == 1
    assert "public_url" in capsys.readouterr().err


def test_validate_reports_an_unknown_notifier_type_or_missing_extra(tmp_path, capsys, monkeypatch):
    from dashsmith.notifiers.slack import SlackNotifier

    settings = project(tmp_path, notifiers={"data-alerts": {"type": "pager"}})
    assert validate(settings, []) == 1
    assert "notifier 'data-alerts': unknown type 'pager'" in capsys.readouterr().err
    monkeypatch.setattr(SlackNotifier, "requires", ("dashsmith_no_such_module", "slack"))
    settings = project(tmp_path / "x", notifiers={"data-alerts": {"type": "slack"}})
    assert validate(settings, []) == 1
    assert "needs the slack extra" in capsys.readouterr().err


SECRET_PROJECT = """\
default_source: warehouse
sources:
  warehouse: {type: clickhouse, host: localhost}
public_url: https://dashboards.example.com
notifiers:
  data-alerts:
    type: slack
    token: ${DASHSMITH_TEST_UNSET_TOKEN}
    channel: C0123456789
"""


def test_validate_passes_with_an_unset_notifier_secret(tmp_path, monkeypatch, capsys):
    from dashsmith.config import load_settings

    monkeypatch.delenv("DASHSMITH_TEST_UNSET_TOKEN", raising=False)
    project(tmp_path)
    (tmp_path / "dashsmith.yml").write_text(SECRET_PROJECT)
    for strict in (False, True):
        settings = load_settings(tmp_path / "dashsmith.yml", strict=strict)
        assert settings.notifiers["data-alerts"]["token"] == ""
    assert validate(load_settings(tmp_path / "dashsmith.yml", strict=False), []) == 0
    fake = FakeSource({"SELECT spend": [{"provider": "AWS", "amount": 150}]})
    monkeypatch.setattr(validate_module, "build_sources", lambda config, strict: {"warehouse": fake})
    assert validate(load_settings(tmp_path / "dashsmith.yml", strict=True), [], run=True) == 0
    assert "[FIRING] Cloud spend over budget — AWS" in capsys.readouterr().out


def test_validate_run_prints_alert_messages_and_writes_nothing(tmp_path, monkeypatch, capsys):
    fake = FakeSource({"SELECT spend": [{"provider": "AWS", "amount": 150}, {"provider": "GCP", "amount": 10}]})
    monkeypatch.setattr(validate_module, "build_sources", lambda config, strict: {"warehouse": fake})
    assert validate(project(tmp_path), [], run=True) == 0
    out = capsys.readouterr().out
    assert "  alert over_budget: 1 firing" in out
    assert "    [FIRING] Cloud spend over budget — AWS" in out
    assert "    AWS at 150" in out
    assert "Owners" not in out
    assert "GCP" not in out
    assert not (tmp_path / "cache").exists()


def test_validate_run_fails_on_an_alert_error(tmp_path, monkeypatch, capsys):
    fake = FakeSource({"SELECT spend": [{"provider": "AWS"}]})
    monkeypatch.setattr(validate_module, "build_sources", lambda config, strict: {"warehouse": fake})
    assert validate(project(tmp_path), [], run=True) == 1
    out = capsys.readouterr().out
    assert "  alert over_budget: error: check failed: KeyError: 'amount'" in out


VALID_VIEWS = {
    "by_state": "SELECT state, sum(amount) AS total FROM big WHERE state IN :state AND year = :year GROUP BY state",
    "states": "SELECT DISTINCT state FROM big ORDER BY state",
}


def views_project(tmp_path, sql=None, filters=None, datasets=None, **settings) -> Settings:
    from tests.test_views import FILTERS

    folder = write_dashboard(
        tmp_path / "dashboards",
        "explorer",
        queries={"big": "SELECT big", "small": "SELECT small"},
        datasets=datasets or {"big": {"serve": "query"}},
        filters=filters or FILTERS,
    )
    (folder / "index.html").write_text("<div></div>")
    (folder / "views").mkdir()
    for name, text in {**VALID_VIEWS, **(sql or {})}.items():
        (folder / "views" / f"{name}.sql").write_text(text)
    return Settings(
        root=tmp_path,
        dashboards_dir=tmp_path / "dashboards",
        cache_dir=tmp_path / "cache",
        default_source="warehouse",
        sources={"warehouse": {"type": "fake"}},
        **settings,
    )


def test_valid_views_pass(tmp_path, capsys):
    assert validate(views_project(tmp_path), []) == 0, capsys.readouterr().err


def test_view_with_undeclared_param_fails(tmp_path, capsys):
    assert validate(views_project(tmp_path, {"bad": "SELECT * FROM big WHERE x = :nope"}), []) == 1
    assert "explorer: view bad: ':nope' is not a declared filter" in capsys.readouterr().err


def test_view_with_a_date_range_alone_fails(tmp_path, capsys):
    assert validate(views_project(tmp_path, {"bad": "SELECT * FROM big WHERE d = :period"}), []) == 1
    assert "explorer: view bad: :period is a date range; use :period_from and :period_to" in capsys.readouterr().err


def test_view_with_two_statements_fails(tmp_path, capsys):
    assert validate(views_project(tmp_path, {"bad": "SELECT 1; SELECT 2"}), []) == 1
    assert "explorer: view bad holds more than one statement" in capsys.readouterr().err


def test_view_reading_two_stores_fails(tmp_path, capsys):
    settings = views_project(
        tmp_path,
        {"trend": "SELECT * FROM big JOIN small USING (x)"},
        datasets={"big": {"serve": "query"}, "small": {"store": "ch_cache"}},
        stores={
            "local": {"type": "duckdb", "path": str(tmp_path / "a.duckdb")},
            "ch_cache": {"type": "duckdb", "path": str(tmp_path / "b.duckdb")},
        },
        default_store="local",
    )
    assert validate(settings, []) == 1
    assert "explorer: view trend reads datasets in stores local and ch_cache" in capsys.readouterr().err


def test_view_reading_two_stores_fails_when_only_clickhouse_lexing_sees_them(tmp_path, capsys):
    # Standard SQL reads '\\' as a whole string and the rest as a comment; ClickHouse reads an escaped quote.
    settings = views_project(
        tmp_path,
        {"trend": "SELECT '\\' -- ', * FROM big JOIN small USING (x)"},
        datasets={"big": {"serve": "query"}, "small": {"store": "local"}},
        stores={"local": {"type": "duckdb", "path": str(tmp_path / "a.duckdb")}, "ch": {"type": "clickhouse"}},
        default_store="ch",
    )
    assert validate(settings, []) == 1
    assert "explorer: view trend reads datasets in stores ch and local" in capsys.readouterr().err


def test_select_without_default_used_in_view_fails(tmp_path, capsys):
    from tests.test_views import FILTERS

    filters = {**FILTERS, "kind": {"type": "select", "values": ["a", "b"]}}
    settings = views_project(tmp_path, {"bad": "SELECT * FROM big WHERE k = :kind"}, filters=filters)
    assert validate(settings, []) == 1
    assert "explorer: view bad uses :kind, but filter kind has no default" in capsys.readouterr().err


def test_date_range_without_default_used_in_view_fails(tmp_path, capsys):
    from tests.test_views import FILTERS

    filters = {**FILTERS, "period": {"type": "date-range"}}
    sql = {"bad": "SELECT * FROM big WHERE d BETWEEN :period_from AND :period_to"}
    assert validate(views_project(tmp_path, sql, filters=filters), []) == 1
    assert "explorer: view bad uses :period_from, but filter period has no default" in capsys.readouterr().err


def test_validate_run_runs_views_and_writes_nothing(tmp_path, monkeypatch, capsys):
    from tests.test_views import ROWS

    fake = FakeSource({"SELECT big": ROWS, "SELECT small": [{"x": 1}]})
    monkeypatch.setattr(validate_module, "build_sources", lambda config, strict: {"warehouse": fake})
    assert validate(views_project(tmp_path), [], run=True) == 0
    out = capsys.readouterr().out
    assert "  ok   view states: 3 rows in " in out
    assert "  ok   view by_state: 3 rows in " in out
    assert not (tmp_path / "cache" / "dashsmith.duckdb").exists()


def test_validate_run_reads_browser_datasets_in_views(tmp_path, monkeypatch, capsys):
    fake = FakeSource({"SELECT big": [], "SELECT small": [{"x": 1}, {"x": 2}]})
    monkeypatch.setattr(validate_module, "build_sources", lambda config, strict: {"warehouse": fake})
    settings = views_project(tmp_path, {"by_x": "SELECT x FROM small"})
    assert validate(settings, [], run=True) == 0
    assert "  ok   view by_x: 2 rows in " in capsys.readouterr().out


def test_validate_run_fails_a_view_that_fails(tmp_path, monkeypatch, capsys):
    from tests.test_views import ROWS

    fake = FakeSource({"SELECT big": ROWS, "SELECT small": [{"x": 1}]})
    monkeypatch.setattr(validate_module, "build_sources", lambda config, strict: {"warehouse": fake})
    assert validate(views_project(tmp_path, {"bad": "SELECT nope FROM big"}), [], run=True) == 1
    assert "  FAIL view bad: " in capsys.readouterr().out


def test_validate_run_fails_an_options_view_of_another_type(tmp_path, monkeypatch, capsys):
    from tests.test_views import FILTERS, ROWS

    fake = FakeSource({"SELECT big": ROWS, "SELECT small": [{"x": 1}]})
    monkeypatch.setattr(validate_module, "build_sources", lambda config, strict: {"warehouse": fake})
    filters = {
        **FILTERS,
        "year": {"type": "select", "value": "string", "options": {"view": "years"}, "default": "latest"},
    }
    settings = views_project(tmp_path, {"years": "SELECT DISTINCT year FROM big"}, filters=filters)
    assert validate(settings, [], run=True) == 1
    assert "  FAIL view years: lists int values, but filter year declares value: string" in capsys.readouterr().out


def test_validate_run_prints_the_engine_error_of_a_failing_view(tmp_path, monkeypatch, capsys):
    from tests.test_views import ROWS

    fake = FakeSource({"SELECT big": ROWS, "SELECT small": [{"x": 1}]})
    monkeypatch.setattr(validate_module, "build_sources", lambda config, strict: {"warehouse": fake})
    sql = {"bad": "SELECT nope FROM big", "states": "SELECT DISTINCT CAST(state AS INTEGER) FROM big"}
    assert validate(views_project(tmp_path, sql), [], run=True) == 1
    out = capsys.readouterr().out
    bad = next(line for line in out.splitlines() if line.startswith("  FAIL view bad: "))
    states = next(line for line in out.splitlines() if line.startswith("  FAIL view states: "))
    assert "nope" in bad and "(error " not in bad
    assert "Conversion" in states and "(error " not in states


def test_validate_prints_what_fire_after_and_resolve_after_mean_in_time(tmp_path, capsys):
    assert validate(project(tmp_path, entry={"fire_after": 2, "resolve_after": 3}), []) == 0
    out = capsys.readouterr().out
    assert (
        "  alert over_budget: fires after 2 scheduled refreshes in a row (about 1 day of breaching); "
        "resolves after 3 (about 2 days clear)"
    ) in out


def test_validate_prints_nothing_more_for_counts_of_one(tmp_path, capsys):
    assert validate(project(tmp_path), []) == 0
    assert "scheduled refreshes" not in capsys.readouterr().out


def test_validate_run_with_fire_after_prints_pending_and_the_firing_text(tmp_path, monkeypatch, capsys):
    fake = FakeSource({"SELECT spend": [{"provider": "AWS", "amount": 150}]})
    monkeypatch.setattr(validate_module, "build_sources", lambda config, strict: {"warehouse": fake})
    assert validate(project(tmp_path, entry={"fire_after": 2}), [], run=True) == 0
    out = capsys.readouterr().out
    assert "  alert over_budget: 0 firing, 1 pending" in out
    assert "    AWS: pending (1 of 2)" in out
    assert "    [FIRING] Cloud spend over budget — AWS" in out
    assert "    Breaching for 2 evaluations since" in out
    assert out.index("pending (1 of 2)") < out.index("[FIRING]")
