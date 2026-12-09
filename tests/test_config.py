import pytest

from dashsmith.config import ConfigError, Settings, expand, load_settings


def write(tmp_path, text):
    path = tmp_path / "dashsmith.yml"
    path.write_text(text)
    return path


def test_expand_reads_the_environment(monkeypatch):
    monkeypatch.setenv("HOST", "ch.example.com")
    monkeypatch.delenv("MISSING", raising=False)
    assert expand({"h": "${HOST}", "p": "${PORT:-8443}"}) == {"h": "ch.example.com", "p": "8443"}
    with pytest.raises(ConfigError, match="MISSING"):
        expand("${MISSING}")
    assert expand("${MISSING}", strict=False) == ""


def test_settings_resolve_paths_and_single_source(tmp_path):
    path = write(tmp_path, "title: Acme\nsources:\n  wh:\n    type: clickhouse\n    host: x\n")
    s = load_settings(path)
    assert s.title == "Acme"
    assert s.default_source == "wh"
    assert s.dashboards_dir == (tmp_path / "dashboards").resolve()
    assert s.auth.mode == "none"


@pytest.mark.parametrize(
    "text, message",
    [
        ("colour: red\n", "unknown keys"),
        ("sources:\n  wh: {host: x}\n", "'type'"),
        ("default_source: nope\nsources:\n  wh: {type: clickhouse}\n", "default_source 'nope'"),
        ("auth:\n  mode: magic\n", "auth.mode"),
        ("auth:\n  mode: oidc\n  oidc:\n    issuer: https://accounts.google.com\n", "auth.oidc needs"),
        ("auth:\n  mode: proxy\n  proxy:\n    cloudflare:\n      team_domain: t.cloudflareaccess.com\n", "both"),
    ],
)
def test_rejects_broken_settings(tmp_path, text, message):
    with pytest.raises(ConfigError, match=message):
        load_settings(write(tmp_path, text))


def test_auth_settings(tmp_path):
    s = load_settings(
        write(
            tmp_path,
            "auth:\n  mode: proxy\n  allowed_domains: ['@Acme.com']\n  proxy:\n    email_header: X-Email\n",
        )
    )
    assert s.auth.allowed_domains == ("acme.com",)
    assert s.auth.email_header == "X-Email"


def test_cache_dir_from_the_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("DASHSMITH_CACHE_DIR", "/data")
    assert str(load_settings(write(tmp_path, "cache_dir: here\n")).cache_dir) == "/data"


def test_stores_default_to_none_configured(tmp_path):
    s = load_settings(write(tmp_path, "title: x\n"))
    assert (s.stores, s.default_store) == ({}, "")
    assert (s.view_max_rows, s.view_timeout_s, s.view_workers, s.view_cache_entries) == (50_000, 30, 4, 512)
    assert s.view_cache_rows == 500_000


def test_single_store_is_the_default(tmp_path):
    s = load_settings(write(tmp_path, "stores:\n  local: {type: duckdb}\n"))
    assert s.default_store == "local"


def test_store_must_name_a_configured_store(tmp_path):
    with pytest.raises(ConfigError, match="store 'other' is not one of the stores"):
        load_settings(write(tmp_path, "store: other\nstores:\n  local: {type: duckdb}\n"))


def test_stores_need_a_type(tmp_path):
    with pytest.raises(ConfigError, match="stores must map a name to a mapping with a 'type'"):
        load_settings(write(tmp_path, "stores:\n  local: {path: x.duckdb}\n"))


def test_duckdb_path_is_relative_to_the_project(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path.parent)
    s = load_settings(write(tmp_path, "stores:\n  local: {type: duckdb, path: data/d.duckdb}\n"))
    assert s.stores["local"]["path"] == str(tmp_path.resolve() / "data" / "d.duckdb")


def test_theme_defaults_to_auto_and_is_checked(tmp_path):
    from dashsmith.config import ConfigError, load_settings

    (tmp_path / "dashboards").mkdir()
    path = tmp_path / "dashsmith.yml"
    path.write_text("title: x\n")
    assert load_settings(path).theme == "auto"
    path.write_text("theme: Light\n")
    assert load_settings(path).theme == "light"
    path.write_text("theme: sepia\n")
    with pytest.raises(ConfigError, match="theme must be one of"):
        load_settings(path)


def test_public_url_and_notifiers_parsed(tmp_path):
    path = write(
        tmp_path,
        "public_url: https://dash.example.com/\nnotifiers:\n  ops:\n    type: slack\n    channel: C1\n",
    )
    s = load_settings(path)
    assert s.public_url == "https://dash.example.com"
    assert s.notifiers == {"ops": {"type": "slack", "channel": "C1"}}
    assert load_settings(write(tmp_path, "title: x\n")).notifiers == {}


def test_notifiers_need_type(tmp_path):
    with pytest.raises(ConfigError, match="notifiers must map"):
        load_settings(write(tmp_path, "notifiers:\n  ops: {channel: C1}\n"))


def test_several_stores_need_a_default(tmp_path):
    with pytest.raises(ConfigError, match="name the default one with `store:`"):
        load_settings(write(tmp_path, "stores:\n  a: {type: duckdb}\n  b: {type: duckdb}\n"))


def test_views_settings_are_read(tmp_path):
    text = "views: {max_rows: 10, timeout: 2.5, workers: 2, cache_entries: 8, cache_rows: 100}\n"
    s = load_settings(write(tmp_path, text))
    assert (s.view_max_rows, s.view_timeout_s, s.view_workers, s.view_cache_entries) == (10, 2.5, 2, 8)
    assert s.view_cache_rows == 100


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("views: [1]", "views must be a mapping"),
        ("views: {rows: 1}", "unknown keys"),
        ("views: {max_rows: 0}", "views.max_rows must be a positive integer"),
        ("views: {workers: true}", "views.workers must be a positive integer"),
        ("views: {timeout: -1}", "views.timeout must be a positive number of seconds"),
    ],
)
def test_views_settings_are_checked(tmp_path, text, message):
    with pytest.raises(ConfigError, match=message):
        load_settings(write(tmp_path, text + "\n"))


def test_repo_ref_and_dir_default_to_main_and_the_repo_root(tmp_path):
    s = load_settings(write(tmp_path, "repo_url: https://github.com/acme/dash\n"))
    assert s.repo_ref == "main"
    assert s.repo_dir == ""


def test_repo_ref_and_dir_are_read(tmp_path):
    s = load_settings(write(tmp_path, "repo_ref: release/2026\nrepo_dir: /analytics/dashboards/\n"))
    assert s.repo_ref == "release/2026"
    assert s.repo_dir == "analytics/dashboards"


@pytest.mark.parametrize(
    "text, message",
    [
        ("repo_ref: ''", "repo_ref must"),
        ("repo_ref: has space", "repo_ref must"),
        ("repo_ref: [main]", "repo_ref must"),
        ("repo_dir: ../elsewhere", "repo_dir must"),
        ("repo_dir: a/../../b", "repo_dir must"),
        ("repo_dir: [a]", "repo_dir must"),
    ],
)
def test_repo_ref_and_dir_are_checked(tmp_path, text, message):
    with pytest.raises(ConfigError, match=message):
        load_settings(write(tmp_path, text + "\n"))


def test_source_url_of_a_file_in_the_project(tmp_path):
    s = Settings(root=tmp_path, repo_url="https://github.com/acme/dash")
    file = tmp_path / "dashboards" / "a b" / "alerts" / "x.py"
    assert s.source_url(file, 7) == "https://github.com/acme/dash/blob/main/dashboards/a%20b/alerts/x.py#L7"
    assert s.source_url(file, None) == "https://github.com/acme/dash/blob/main/dashboards/a%20b/alerts/x.py"
    assert s.source_url(tmp_path.parent / "elsewhere.py", 1) == ""
    assert s.source_url(None, None) == ""
    assert Settings(root=tmp_path).source_url(file, 7) == ""
