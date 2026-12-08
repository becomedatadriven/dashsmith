import pytest

from dashsmith.config import ConfigError, expand, load_settings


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
