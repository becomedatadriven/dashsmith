import json
import logging
from importlib.metadata import EntryPoint

import pytest

from dashsmith import notifiers
from dashsmith.notifiers import Message, Notifier, NotifierConfigError, NotifyError, TransientError, build_notifiers
from dashsmith.notifiers.slack import SlackNotifier


def test_message_text():
    m = Message("firing", "Head", lines=("a", "b"), links=(("Open", "https://x.example.com/d"),))
    assert m.text() == "Head\na\nb\nOpen → https://x.example.com/d"
    assert Message("k", "only").text() == "only"
    owned = Message("k", "h", links=(("Open", "https://x.example.com/d"),), mentions=("a@example.com", "b@example.com"))
    assert owned.text() == "h\nOpen → https://x.example.com/d\nOwners: a@example.com, b@example.com"


def test_available_has_builtins():
    assert {"log", "slack"} <= set(notifiers.available())


def test_unknown_type_is_error():
    with pytest.raises(NotifierConfigError, match="unknown type 'pager'"):
        build_notifiers({"x": {"type": "pager"}})


def test_entry_point_plugin_registered(monkeypatch):
    class Plugin(Notifier):
        type = "plug"

        @classmethod
        def from_config(cls, name, options):
            return cls(name)

        def send(self, message):
            return {}

    class NotANotifier:
        pass

    def fake(cls):
        ep = EntryPoint("plug", "x:y", notifiers.ENTRY_POINT_GROUP)
        monkeypatch.setattr(EntryPoint, "load", lambda self: cls)
        monkeypatch.setattr(notifiers, "entry_points", lambda group: [ep])

    fake(Plugin)
    assert notifiers.available()["plug"] is Plugin
    assert isinstance(build_notifiers({"p": {"type": "plug"}})["p"], Plugin)
    fake(NotANotifier)
    with pytest.raises(NotifierConfigError, match="not a dashsmith Notifier"):
        notifiers.available()


def test_missing_extra_is_error_when_strict(monkeypatch):
    monkeypatch.setattr(SlackNotifier, "requires", ("no_such_module_xyz", "slack"))
    cfg = {"s": {"type": "slack", "token": "t", "channel": "C"}}
    with pytest.raises(NotifierConfigError, match="slack extra"):
        build_notifiers(cfg)
    assert build_notifiers(cfg, strict=False) == {}


def test_log_notifier_logs(caplog):
    n = build_notifiers({"ops": {"type": "log"}})["ops"]
    with caplog.at_level(logging.INFO, logger="dashsmith.notify"):
        ref = n.send(Message("firing", "Orders low"))
        n.reply(ref, Message("update", "still low"))
        n.update(ref, Message("resolved", "ok"))
    assert "notify ops firing: Orders low" in caplog.text
    assert "still low" in caplog.text and "ok" in caplog.text
    assert len(ref["id"]) == 32


class Fake:
    def __init__(self, *responses):
        self.calls = []
        self.responses = list(responses)

    def __call__(self, method, payload):
        self.calls.append((method, payload))
        r = self.responses.pop(0) if self.responses else {"ok": True, "channel": "C1", "ts": "1.1"}
        if isinstance(r, Exception):
            raise r
        return r


def slack(post):
    return SlackNotifier("s", "#alerts", post, retry_delay=0)


def text(call):
    return call[1]["attachments"][0]["text"]


def test_slack_send_reply_update_payloads():
    post = Fake(
        {"ok": True, "channel": "C99", "ts": "10.5"}, {"ok": True, "channel": "C99", "ts": "11.0"}, {"ok": True}
    )
    n = slack(post)
    msg = Message("firing", "Head", lines=("l1",), links=(("Open", "https://x.example.com/d"),))
    ref = n.send(msg)
    assert ref == {"channel": "C99", "ts": "10.5"}
    assert post.calls[0] == (
        "chat.postMessage",
        {
            "channel": "#alerts",
            "attachments": [
                {
                    "color": "#cccccc",
                    "text": "Head\nl1\n<https://x.example.com/d|Open>",
                    "mrkdwn_in": ["text"],
                    "fallback": "Head",
                }
            ],
        },
    )
    assert n.reply(ref, Message("update", "again")) == {"channel": "C99", "ts": "11.0"}
    assert post.calls[1][0] == "chat.postMessage"
    assert {k: v for k, v in post.calls[1][1].items() if k != "attachments"} == {"channel": "C99", "thread_ts": "10.5"}
    assert text(post.calls[1]) == "again"
    assert n.update(ref, Message("resolved", "fixed")) is None
    assert post.calls[2][0] == "chat.update"
    assert {k: v for k, v in post.calls[2][1].items() if k != "attachments"} == {"channel": "C99", "ts": "10.5"}
    assert text(post.calls[2]) == "fixed"


@pytest.mark.parametrize(
    ("kind", "color"),
    [
        ("fire", "#d63232"),
        ("reminder", "#d63232"),
        ("acked", "#6b7280"),
        ("error", "#d69632"),
        ("resolved", "#36a64f"),
        ("error_cleared", "#36a64f"),
        ("other", "#cccccc"),
    ],
)
def test_slack_color_by_kind(kind, color):
    post = Fake()
    slack(post).send(Message(kind, "h"))
    assert post.calls[0][1]["attachments"][0]["color"] == color


def test_slack_retries_once_then_raises():
    post = Fake(TransientError("net"), {"ok": True, "channel": "C1", "ts": "1"})
    assert slack(post).send(Message("k", "h")) == {"channel": "C1", "ts": "1"}
    assert len(post.calls) == 2
    post = Fake(TransientError("a"), TransientError("b"), TransientError("c"))
    with pytest.raises(NotifyError, match="b"):
        slack(post).send(Message("k", "h"))
    assert len(post.calls) == 2


def test_slack_ok_false_raises():
    with pytest.raises(NotifyError, match="channel_not_found"):
        slack(Fake({"ok": False, "error": "channel_not_found"})).send(Message("k", "h"))


def test_slack_mentions_lookup_cached_and_fallback():
    post = Fake(
        {"ok": True, "user": {"id": "U1"}},
        {"ok": False, "error": "users_not_found"},
        {"ok": True, "channel": "C1", "ts": "1"},
        {"ok": True, "channel": "C1", "ts": "2"},
    )
    n = slack(post)
    msg = Message("firing", "h", mentions=("a@example.com", "b@example.com"))
    n.send(msg)
    assert text(post.calls[2]) == "h\nOwners: <@U1>, b@example.com"
    n.send(msg)
    lookups = [c for c in post.calls if c[0] == "users.lookupByEmail"]
    assert len(lookups) == 2  # a and the unknown b are each looked up once


def test_slack_other_lookup_failures_are_not_cached():
    post = Fake({"ok": False, "error": "ratelimited"}, {"ok": True, "channel": "C1", "ts": "1"})
    post.responses += [{"ok": True, "user": {"id": "U2"}}, {"ok": True, "channel": "C1", "ts": "2"}]
    n = slack(post)
    msg = Message("firing", "h", mentions=("a@example.com",))
    n.send(msg)
    n.send(msg)
    assert text(post.calls[-1]) == "h\nOwners: <@U2>"


def test_slack_escapes_markup():
    post = Fake()
    msg = Message("k", "A & B <!channel>", lines=("x <!here> y",), links=(("a|b <c>", "https://x.example.com"),))
    slack(post).send(msg)
    assert text(post.calls[0]) == "A &amp; B &lt;!channel&gt;\nx &lt;!here&gt; y\n<https://x.example.com|ab &lt;c&gt;>"


@pytest.mark.parametrize("body", [["x"], "x", {"ok": True}, {"ok": True, "channel": "C"}])
def test_slack_malformed_response_raises_notify_error(body):
    with pytest.raises(NotifyError):
        slack(Fake(body)).send(Message("k", "h"))


@pytest.mark.parametrize("parent", [{}, {"channel": "C"}, {"ts": "1"}, None])
def test_slack_malformed_parent_raises_notify_error(parent):
    with pytest.raises(NotifyError):
        slack(Fake()).reply(parent, Message("k", "h"))
    with pytest.raises(NotifyError):
        slack(Fake()).update(parent, Message("k", "h"))


class Response:
    def __init__(self, raw):
        self.raw = raw

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self.raw


def urlopen_returning(monkeypatch, outcome, seen=None):
    import urllib.request

    def urlopen(request, timeout):
        if seen is not None:
            seen.append((request, timeout))
        if isinstance(outcome, Exception):
            raise outcome
        return Response(outcome)

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)


def test_slack_default_post_sends_json_with_bearer(monkeypatch):
    seen = []
    urlopen_returning(monkeypatch, b'{"ok": true, "channel": "C1", "ts": "1.0"}', seen)
    n = SlackNotifier.from_config("s", {"token": "t0k", "channel": "C1", "timeout": 3})
    assert n.send(Message("fire", "h")) == {"channel": "C1", "ts": "1.0"}
    request, timeout = seen[0]
    assert request.full_url == "https://slack.com/api/chat.postMessage"
    assert request.get_header("Authorization") == "Bearer t0k"
    assert json.loads(request.data)["attachments"][0]["text"] == "h"
    assert timeout == 3.0


def test_slack_non_object_http_body_raises(monkeypatch):
    urlopen_returning(monkeypatch, b"[1]")
    n = SlackNotifier.from_config("s", {"token": "t", "channel": "C"})
    with pytest.raises(NotifyError, match="not a JSON object"):
        n.send(Message("k", "h"))


@pytest.mark.parametrize(("code", "transient"), [(429, True), (500, True), (503, True), (400, False), (403, False)])
def test_slack_http_errors_classified(monkeypatch, code, transient):
    import urllib.error

    from dashsmith.notifiers.slack import default_post

    urlopen_returning(monkeypatch, urllib.error.HTTPError("https://slack.com/api/x", code, "no", {}, None))
    with pytest.raises(NotifyError) as err:
        default_post("t", 1)("chat.postMessage", {})
    assert isinstance(err.value, TransientError) is transient
    assert f"HTTP {code}" in str(err.value)


def test_slack_network_error_is_transient(monkeypatch):
    import urllib.error

    from dashsmith.notifiers.slack import default_post

    urlopen_returning(monkeypatch, urllib.error.URLError("down"))
    with pytest.raises(TransientError, match="URLError"):
        default_post("t", 1)("chat.postMessage", {})
    urlopen_returning(monkeypatch, TimeoutError())
    with pytest.raises(TransientError, match="TimeoutError"):
        default_post("t", 1)("chat.postMessage", {})


@pytest.mark.parametrize("options", [{"channel": "C"}, {"token": "t"}, {"token": "", "channel": "C"}])
def test_slack_requires_token_and_channel(options):
    with pytest.raises(NotifierConfigError, match="required"):
        SlackNotifier.from_config("s", options)


def test_slack_error_never_contains_token(monkeypatch):
    import urllib.error

    urlopen_returning(monkeypatch, urllib.error.URLError("failed https://slack.com Bearer sekrit"))
    n = SlackNotifier.from_config("s", {"token": "sekrit", "channel": "C"})
    n._retry_delay = 0
    with pytest.raises(NotifyError) as err:
        n.send(Message("k", "h"))
    assert "sekrit" not in str(err.value)


def test_slack_members_mention_without_lookup():
    post = Fake({"ok": True, "channel": "C1", "ts": "1"})
    n = SlackNotifier("s", "#a", post, retry_delay=0, members={"a@example.com": "U7"})
    n.send(Message("fire", "h", mentions=("A@Example.com ",)))
    assert [c[0] for c in post.calls] == ["chat.postMessage"]
    assert text(post.calls[0]) == "h\nOwners: <@U7>"


@pytest.mark.parametrize("members", [["a@example.com"], {"a@example.com": ""}, {"a@example.com": 7}])
def test_slack_members_must_map_emails_to_ids(members):
    with pytest.raises(NotifierConfigError, match="members"):
        SlackNotifier.from_config("s", {"token": "t", "channel": "C", "members": members})


def test_slack_members_from_config_are_used(monkeypatch):
    seen = []
    urlopen_returning(monkeypatch, b'{"ok": true, "channel": "C1", "ts": "1.0"}', seen)
    n = SlackNotifier.from_config("s", {"token": "t", "channel": "C", "members": {"A@example.com": "U9"}})
    n.send(Message("fire", "h", mentions=("a@example.com",)))
    assert len(seen) == 1
    assert json.loads(seen[0][0].data)["attachments"][0]["text"] == "h\nOwners: <@U9>"


def test_slack_lookup_without_scope_is_written_as_text_and_not_retried():
    post = Fake(
        {"ok": False, "error": "missing_scope"},
        {"ok": True, "channel": "C1", "ts": "1"},
        {"ok": True, "channel": "C1", "ts": "2"},
    )
    n = slack(post)
    n.send(Message("fire", "h", mentions=("a@example.com",)))
    n.send(Message("fire", "h", mentions=("a@example.com",)))
    assert [c[0] for c in post.calls] == ["users.lookupByEmail", "chat.postMessage", "chat.postMessage"]
    assert text(post.calls[-1]) == "h\nOwners: a@example.com"


def test_slack_transient_lookup_failure_backs_off(monkeypatch):
    from dashsmith.notifiers import slack as slack_module

    clock = [1000.0]
    monkeypatch.setattr(slack_module.time, "monotonic", lambda: clock[0])
    post = Fake(TransientError("Slack users.lookupByEmail: HTTP 503"), TransientError("again"))
    n = slack(post)
    msg = Message("firing", "h", mentions=("a@example.com", "b@example.com"))
    n.send(msg)
    assert text(post.calls[-1]) == "h\nOwners: a@example.com, b@example.com"
    assert [c[0] for c in post.calls].count("users.lookupByEmail") == 2  # one call and its retry
    n.send(msg)
    assert [c[0] for c in post.calls].count("users.lookupByEmail") == 2
    clock[0] += 601
    post.responses = [{"ok": True, "user": {"id": "U1"}}, {"ok": True, "user": {"id": "U2"}}]
    n.send(msg)
    assert text(post.calls[-1]) == "h\nOwners: <@U1>, <@U2>"
