from dashsmith import __version__
from dashsmith.cli import main


def test_init_creates_a_project(tmp_path, capsys):
    assert main(["init", str(tmp_path / "p")]) == 0
    root = tmp_path / "p"
    for name in ("dashsmith.yml", "CLAUDE.md", "Dockerfile", ".gitignore", "dashboards/github-stars/index.html"):
        assert (root / name).is_file(), name
    assert f"dashsmith:{__version__}" in (root / "Dockerfile").read_text()
    assert main(["init", str(root)]) == 1


def test_validate_the_new_project_without_credentials(tmp_path, monkeypatch, capsys):
    main(["init", str(tmp_path)])
    monkeypatch.chdir(tmp_path)
    assert main(["validate"]) == 0
    assert "github-stars" in capsys.readouterr().out


def test_config_errors_are_one_line(tmp_path, capsys):
    (tmp_path / "dashsmith.yml").write_text("colour: red\n")
    assert main(["validate", "--config", str(tmp_path / "dashsmith.yml")]) == 2
    assert "unknown keys" in capsys.readouterr().err


def test_sources_lists_builtins(capsys):
    assert main(["sources"]) == 0
    out = capsys.readouterr().out
    assert "clickhouse" in out and "bigquery" in out


def test_sources_names_the_extra_a_missing_driver_needs(capsys, monkeypatch):
    from dashsmith.sources.postgres import Postgres

    monkeypatch.setattr(Postgres, "requires", ("dashsmith_no_such_driver", "postgres"))
    assert main(["sources"]) == 0
    line = next(line for line in capsys.readouterr().out.splitlines() if line.startswith("postgres"))
    assert 'not installed: pip install "dashsmith[postgres]"' in line


def test_a_dotted_driver_whose_package_is_missing_is_missing():
    from dashsmith.sources.bigquery import BigQuery

    assert BigQuery.missing_extra() is None
    BigQuery.requires = ("dashsmith_no_such_package.oauth2", "bigquery")
    try:
        assert BigQuery.missing_extra() == "bigquery"
    finally:
        BigQuery.requires = ("google.oauth2", "bigquery")


def test_sources_names_the_clickhouse_extra_when_httpx_is_missing(capsys, monkeypatch):
    from dashsmith.sources.clickhouse import ClickHouse

    assert ClickHouse.missing_extra() is None
    monkeypatch.setattr(ClickHouse, "requires", ("dashsmith_no_such_driver", "clickhouse"))
    assert main(["sources"]) == 0
    line = next(line for line in capsys.readouterr().out.splitlines() if line.startswith("clickhouse"))
    assert 'not installed: pip install "dashsmith[clickhouse]"' in line
