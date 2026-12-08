"""The alert contract: the modules other alerting systems reuse unchanged.

They import only the standard library and each other, and the thread rule holds for any notifier.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

from dashsmith.notifiers import Message, Notifier, NotifyError, deliver_in_thread

SRC = Path(__file__).resolve().parents[1] / "src"
CONTRACT = {
    "dashsmith.alerting.lifecycle": SRC / "dashsmith/alerting/lifecycle.py",
    "dashsmith.notifiers.base": SRC / "dashsmith/notifiers/base.py",
    "dashsmith.notifiers.slack": SRC / "dashsmith/notifiers/slack.py",
}


def imported(path: Path) -> set[str]:
    names = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            names.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names.add(node.module)
    return names


@pytest.mark.parametrize("module", sorted(CONTRACT))
def test_contract_module_imports_only_stdlib_and_contract(module):
    for name in imported(CONTRACT[module]):
        assert name in CONTRACT or name.split(".")[0] in sys.stdlib_module_names, f"{module} imports {name}"


class Threaded(Notifier):
    type = "threaded"
    threads = True

    def __init__(self, fail=()):
        super().__init__("t")
        self.calls = []
        self.fail = set(fail)

    @classmethod
    def from_config(cls, name, options):
        return cls()

    def _do(self, what, parent, message):
        self.calls.append((what, parent, message.headline))
        if what in self.fail:
            raise NotifyError(f"{what} refused")

    def send(self, message):
        self._do("send", None, message)
        return {"id": "p"}

    def reply(self, parent, message):
        self._do("reply", parent, message)
        return {"id": "r"}

    def update(self, parent, message):
        self._do("update", parent, message)


class Flat(Threaded):
    type = "flat"
    threads = False


def test_first_message_opens_thread_and_is_its_first_reply():
    n = Threaded()
    assert deliver_in_thread(n, None, Message("fire", "[FIRING] x")) == {"id": "p"}
    assert n.calls == [("send", None, "[FIRING] x"), ("reply", {"id": "p"}, "[FIRING] x")]


def test_later_message_replies_and_rewrites_the_first():
    n = Threaded()
    assert deliver_in_thread(n, {"id": "p"}, Message("resolved", "[RESOLVED] x")) == {"id": "p"}
    assert n.calls == [("reply", {"id": "p"}, "[RESOLVED] x"), ("update", {"id": "p"}, "[RESOLVED] x")]


def test_notifier_without_threads_sends_once():
    n = Flat()
    deliver_in_thread(n, None, Message("fire", "[FIRING] x"))
    assert n.calls == [("send", None, "[FIRING] x")]


def test_failed_first_reply_or_rewrite_still_delivers(caplog):
    n = Threaded(fail={"reply"})
    assert deliver_in_thread(n, None, Message("fire", "f")) == {"id": "p"}
    n = Threaded(fail={"update"})
    assert deliver_in_thread(n, {"id": "p"}, Message("resolved", "r")) == {"id": "p"}
    assert "first reply failed" in caplog.text
    assert "rewriting the thread's first message failed" in caplog.text


def test_failed_send_or_reply_is_not_delivered():
    with pytest.raises(NotifyError):
        deliver_in_thread(Threaded(fail={"send"}), None, Message("fire", "f"))
    with pytest.raises(NotifyError):
        deliver_in_thread(Threaded(fail={"reply"}), {"id": "p"}, Message("reminder", "r"))
