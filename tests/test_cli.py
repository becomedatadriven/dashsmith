from dashsmith import __version__
from dashsmith.cli import main
from tests.conftest import held_by_another_process, write_dashboard


def test_init_creates_a_project(tmp_path, capsys):
    assert main(["init", str(tmp_path / "p")]) == 0
    root = tmp_path / "p"
    for name in (
        "dashsmith.yml",
        "CLAUDE.md",
        "Dockerfile",
        ".gitignore",
        "dashboards/github-stars/index.html",
        ".claude/skills/dashboards-access/SKILL.md",
        ".claude/skills/dashboards-alerts/SKILL.md",
    ):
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


def _spaces_project(tmp_path, monkeypatch, access: str | None):
    from tests.conftest import write_dashboard, write_space

    main(["init", str(tmp_path)])
    monkeypatch.chdir(tmp_path)
    root = tmp_path / "dashboards"
    write_space(root, "finance", title="Finance")
    write_space(root, "board")
    write_dashboard(root, "budget", space="finance", queries={"rows": "SELECT 1"})
    write_dashboard(root, "board-pack", space="board", queries={"rows": "SELECT 1"})
    if access is not None:
        (tmp_path / "access.yml").write_text(access)
    return root


def test_validate_prints_spaces(tmp_path, monkeypatch, capsys):
    _spaces_project(
        tmp_path,
        monkeypatch,
        "admins: [data-engineers]\n"
        "groups: {data-engineers: [alice@acme.com, bob@acme.com]}\n"
        "spaces: {finance: [data-engineers, cfo@acme.com]}\n",
    )
    assert main(["validate"]) == 0
    out = capsys.readouterr().out
    assert "\nspaces:\n" in out
    assert "  finance    rule        budget" in out
    assert "alice@acme.com" in out
    assert "\nadmins: data-engineers (alice@acme.com, bob@acme.com)" in out


def test_validate_only_still_checks_access(tmp_path, monkeypatch, capsys):
    _spaces_project(tmp_path, monkeypatch, "spaces: {finanse: [a@x.com]}\n")
    assert main(["validate", "budget"]) == 1
    assert "finanse" in capsys.readouterr().err


def test_validate_named_lists_every_dashboard_in_spaces(tmp_path, monkeypatch, capsys):
    root = _spaces_project(tmp_path, monkeypatch, "spaces: {finance: [a@x.com]}\n")
    # An unrelated dashboard that fails to load.
    (root / "board" / "board-pack" / "index.html").unlink()
    assert main(["validate", "budget"]) == 0
    out = capsys.readouterr().out
    assert "budget: 1 datasets" in out and "board-pack: " not in out
    assert "  board      open        board-pack" in out
    assert "  finance    rule        budget" in out


def test_validate_access_typo_fails(tmp_path, monkeypatch, capsys):
    _spaces_project(tmp_path, monkeypatch, "spaces: {finanse: [a@x.com]}\n")
    assert main(["validate"]) == 1
    assert "finanse" in capsys.readouterr().err


def test_validate_prints_allow_and_deny(tmp_path, monkeypatch, capsys):
    _spaces_project(
        tmp_path,
        monkeypatch,
        "groups: {everyone: ['@acme.com'], client-x: ['@client-x.com']}\n"
        "spaces: {board: {allow: [everyone], deny: [client-x]}}\n",
    )
    assert main(["validate"]) == 0
    out = capsys.readouterr().out
    assert "allow: everyone (@acme.com)" in out
    assert "deny:  client-x (@client-x.com)" in out


def test_validate_flat_project_output_unchanged(tmp_path, monkeypatch, capsys):
    main(["init", str(tmp_path)])
    monkeypatch.chdir(tmp_path)
    assert main(["validate"]) == 0
    assert "spaces:" not in capsys.readouterr().out


def test_validate_flat_project_with_access_prints_spaces(tmp_path, monkeypatch, capsys):
    main(["init", str(tmp_path)])
    monkeypatch.chdir(tmp_path)
    (tmp_path / "access.yml").write_text("admins: [a@x.com]\n")
    assert main(["validate"]) == 0
    out = capsys.readouterr().out
    assert "spaces:" in out and "admins: a@x.com" in out


def test_stores_lists_builtins(capsys):
    assert main(["stores"]) == 0
    out = capsys.readouterr().out
    assert "duckdb" in out and "dashsmith.stores.duckdb.DuckDBStore" in out


def serve_project(tmp_path, monkeypatch):
    """A project in tmp_path, with uvicorn.run replaced by a recorder; returns the list of apps it was given."""
    import uvicorn

    write_dashboard(tmp_path / "dashboards")
    (tmp_path / "dashsmith.yml").write_text("sources:\n  warehouse: {type: clickhouse, host: ch.example.com}\n")
    (tmp_path / ".cache").mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DASHSMITH_CONFIG", raising=False)
    monkeypatch.delenv("DASHSMITH_CACHE_DIR", raising=False)
    started = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: started.append(app))
    return started


def test_serve_while_the_store_is_in_use_fails_cleanly(tmp_path, monkeypatch, capsys):
    started = serve_project(tmp_path, monkeypatch)
    with held_by_another_process(tmp_path / ".cache" / "dashsmith.duckdb"):
        assert main(["serve"]) == 2
    err = capsys.readouterr().err
    assert err.startswith("dashsmith: ") and "is in use by another dashsmith process" in err
    assert "Traceback" not in err
    assert started == []


def test_serve_starts_the_app_when_the_store_opens(tmp_path, monkeypatch):
    started = serve_project(tmp_path, monkeypatch)
    assert main(["serve"]) == 0
    assert len(started) == 1


def test_access_errors_are_one_line(tmp_path, capsys):
    write_dashboard(tmp_path / "dashboards")
    (tmp_path / "dashsmith.yml").write_text("sources: {}\n")
    (tmp_path / "access.yml").write_text("colour: red\n")
    code = main(["export", str(tmp_path / "site"), "--config", str(tmp_path / "dashsmith.yml")])
    assert code == 2
    err = capsys.readouterr().err
    assert err.startswith("dashsmith: ") and "unknown top-level key 'colour'" in err
