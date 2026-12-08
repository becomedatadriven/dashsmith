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


def project(tmp_path, notify=("data-alerts",), **settings) -> Settings:
    folder = write_dashboard(
        tmp_path / "dashboards",
        "cloud-costs",
        queries={"rows": "SELECT spend"},
        title="Cloud costs",
        alerts={"over_budget": {"notify": list(notify)}},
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
