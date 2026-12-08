"""The `log` notifier: writes every message to the application log. Needs no options."""

from __future__ import annotations

import logging
import uuid
from typing import Any

from dashsmith.notifiers.base import Message, Notifier

log = logging.getLogger("dashsmith.notify")


class LogNotifier(Notifier):
    type = "log"

    @classmethod
    def from_config(cls, name: str, options: dict[str, Any]) -> LogNotifier:
        return cls(name)

    def send(self, message: Message) -> dict:
        log.info("notify %s %s: %s", self.name, message.kind, message.text())
        return {"id": uuid.uuid4().hex}

    def reply(self, parent: dict, message: Message) -> dict:
        log.info("notify %s %s (reply to %s): %s", self.name, message.kind, parent.get("id"), message.text())
        return {"id": uuid.uuid4().hex}

    def update(self, parent: dict, message: Message) -> None:
        log.info("notify %s %s (update of %s): %s", self.name, message.kind, parent.get("id"), message.text())
