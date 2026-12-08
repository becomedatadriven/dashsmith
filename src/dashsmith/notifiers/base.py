"""What a notifier is: something that delivers a message to people and can follow it up.

Part of the alert contract with `dashsmith.alerting.lifecycle` and `dashsmith.notifiers.slack`: standard library
only, no import from the rest of dashsmith.
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass
from importlib.util import find_spec
from typing import Any, ClassVar


class NotifyError(RuntimeError):
    """A delivery that failed. The message says what the service said, never a credential."""


class TransientError(NotifyError):
    """A failure of the service or the way to it rather than of the message: a network error, HTTP 429 or 5xx."""


log = logging.getLogger(__name__)


class NotifierConfigError(ValueError):
    """A notifier's options in dashsmith.yml are missing or wrong."""


@dataclass(frozen=True)
class Message:
    """What to tell people: a kind (e.g. "firing"), a headline, detail lines, labelled links and who to mention.

    `mentions` are email addresses; a notifier turns them into whatever its service uses to ping a person, on a
    final `Owners:` line."""

    kind: str
    headline: str
    lines: tuple[str, ...] = ()
    links: tuple[tuple[str, str], ...] = ()
    mentions: tuple[str, ...] = ()

    def text(self) -> str:
        """The plain-text form: the headline, the lines, one `label → url` per link, then `Owners:` and the mentioned
        emails when there are any."""
        owners = [f"Owners: {', '.join(self.mentions)}"] if self.mentions else []
        return "\n".join([self.headline, *self.lines, *(f"{label} → {url}" for label, url in self.links), *owners])


class Notifier(ABC):
    """A channel alerts are delivered through.

    A plugin subclasses this, sets `type`, and registers the class under the `dashsmith.notifiers`
    entry-point group; a notifier in dashsmith.yml with that `type` is then built with from_config.
    Every method raises NotifyError on failure, and its subclass TransientError when the service cannot be reached
    or is overloaded: a network error, HTTP 429 or 5xx. After a TransientError, dashsmith stops calling the
    notifier for the rest of the evaluation or tick; any other failure fails only that message.
    """

    #: The value of `type:` in dashsmith.yml that selects this class.
    type: ClassVar[str]
    #: The client module the notifier imports and the dashsmith extra that installs it, e.g. ("httpx", "slack").
    requires: ClassVar[tuple[str, str] | None] = None
    #: True when `reply` posts inside the thread of the message it is given; see `deliver_in_thread`.
    threads: ClassVar[bool] = False

    @classmethod
    def missing_extra(cls) -> str | None:
        """The extra to install when the notifier's client module is missing, else None."""
        if cls.requires is None:
            return None
        module, extra = cls.requires
        try:
            found = find_spec(module) is not None
        except ModuleNotFoundError:
            found = False
        return None if found else extra

    def __init__(self, name: str):
        self.name = name

    @classmethod
    @abstractmethod
    def from_config(cls, name: str, options: dict[str, Any]) -> Notifier:
        """Build the notifier from its mapping in dashsmith.yml (environment variables already expanded).

        Raise NotifierConfigError for missing or invalid options.
        """

    @abstractmethod
    def send(self, message: Message) -> dict:
        """Deliver a new message and return a JSON-serialisable reference to it, passed back to reply and update."""

    def reply(self, parent: dict, message: Message) -> dict:
        """Deliver a follow-up to the message `parent` refers to; a notifier without threads sends a new message."""
        return self.send(message)

    def update(self, parent: dict, message: Message) -> None:  # noqa: B027 - optional hook
        """Rewrite the message `parent` refers to; a notifier that cannot edit does nothing."""


def deliver_in_thread(notifier: Notifier, parent: dict | None, message: Message) -> dict:
    """Deliver one message of an episode, keeping its thread a complete log; return the thread's reference.

    Thread rule: an episode is one thread. Its first message opens the thread and, on a notifier with threads,
    is also posted as the thread's first reply, so the thread holds every message of the episode. Every later
    message is a reply, and the thread's first message is rewritten to it, so the channel shows each episode's
    current status. Only the send of a new thread and a reply count as delivery: a failed first reply or rewrite
    is logged and the message is delivered.
    """
    if not parent:
        ref = notifier.send(message)
        if notifier.threads:
            try:
                notifier.reply(ref, message)
            except Exception as exc:
                log.warning("%s: posting the thread's first reply failed: %s", notifier.name, exc)
        return ref
    notifier.reply(parent, message)
    try:
        notifier.update(parent, message)
    except Exception as exc:
        log.warning("%s: rewriting the thread's first message failed: %s", notifier.name, exc)
    return parent
