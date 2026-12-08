"""Slack through its Web API: a message per alert, replies in its thread, edits in place.

Needs the `slack` extra: pip install "dashsmith[slack]".
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from dashsmith.notifiers.base import Message, Notifier, NotifierConfigError, NotifyError

API = "https://slack.com/api/"
RETRY_DELAY = 0.5
# After a lookup fails on the network or with a transient error, mentions are written as emails for this long.
LOOKUP_BACKOFF = 600.0


class TransientError(NotifyError):
    """A failure worth one retry: a network error, HTTP 429 or 5xx."""


class UnknownUser(NotifyError):
    """Slack has no user with the looked-up email."""


def escape(text: str) -> str:
    """Text with the characters Slack treats as markup (& < >) written as entities, so it shows as typed."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def ref(body: dict, method: str) -> dict:
    """The `{channel, ts}` reference to a posted message, from Slack's response."""
    try:
        return {"channel": body["channel"], "ts": body["ts"]}
    except KeyError as exc:
        raise NotifyError(f"Slack {method}: the response has no {exc.args[0]}") from None


def parent_ref(parent: dict) -> tuple[str, str]:
    try:
        return parent["channel"], parent["ts"]
    except (KeyError, TypeError):
        raise NotifyError("Slack: the message reference has no channel and ts") from None


def default_post(token: str, timeout: float) -> Callable[[str, dict], dict]:
    """A `post(method, payload)` that calls the Slack Web API with a bearer token.

    Raises TransientError for a network error, HTTP 5xx and 429, and NotifyError for any other HTTP error."""
    try:
        import httpx
    except ImportError as exc:
        raise NotifierConfigError('Slack needs the slack extra: pip install "dashsmith[slack]"') from exc

    def post(method: str, payload: dict) -> dict:
        try:
            response = httpx.post(
                API + method, json=payload, headers={"Authorization": f"Bearer {token}"}, timeout=timeout
            )
        except httpx.HTTPError as exc:
            raise TransientError(f"Slack {method}: {type(exc).__name__}") from None
        if response.status_code == 429 or response.status_code >= 500:
            raise TransientError(f"Slack {method}: HTTP {response.status_code}")
        if response.status_code >= 400:
            raise NotifyError(f"Slack {method}: HTTP {response.status_code}")
        try:
            body = response.json()
        except ValueError:
            raise NotifyError(f"Slack {method}: the response is not JSON") from None
        if not isinstance(body, dict):
            raise NotifyError(f"Slack {method}: the response is not a JSON object")
        return body

    return post


class SlackNotifier(Notifier):
    """Options: token (a bot token with chat:write, and users:read.email to mention people), channel (id or name),
    timeout (seconds, 5).

    A call that fails on the network, with HTTP 429 or 5xx, is retried once after a short pause. People are
    mentioned by looking up their email; an email Slack does not know is written out as text. When a lookup fails
    on the network or with HTTP 429 or 5xx, no lookup is made for LOOKUP_BACKOFF seconds and emails are written
    out as text."""

    type = "slack"
    requires = ("httpx", "slack")

    def __init__(
        self,
        name: str,
        channel: str,
        post: Callable[[str, dict], dict],
        retry_delay: float = RETRY_DELAY,
    ):
        super().__init__(name)
        self.channel = channel
        self._post = post
        self._retry_delay = min(retry_delay, 1.0)
        self._users: dict[str, str] = {}
        self._lookups_down_until = 0.0

    @classmethod
    def from_config(cls, name: str, options: dict[str, Any]) -> SlackNotifier:
        for key in ("token", "channel"):
            if not options.get(key):
                raise NotifierConfigError(f"notifier '{name}': option '{key}' is required")
        try:
            timeout = float(options.get("timeout") or 5)
        except (TypeError, ValueError):
            raise NotifierConfigError(f"notifier '{name}': option 'timeout' is not a number") from None
        return cls(name, str(options["channel"]), default_post(str(options["token"]), timeout))

    def _call(self, method: str, payload: dict) -> dict:
        try:
            try:
                body = self._post(method, payload)
            except TransientError:
                time.sleep(self._retry_delay)
                body = self._post(method, payload)
        except NotifyError:
            raise
        except Exception as exc:
            raise NotifyError(f"Slack {method}: {type(exc).__name__}") from None
        if not isinstance(body, dict):
            raise NotifyError(f"Slack {method}: the response is not a JSON object")
        if not body.get("ok"):
            error = body.get("error", "unknown error")
            if method == "users.lookupByEmail" and error == "users_not_found":
                raise UnknownUser(f"Slack {method}: {error}")
            raise NotifyError(f"Slack {method}: {error}")
        return body

    def _mention(self, email: str) -> str:
        if email not in self._users:
            if time.monotonic() < self._lookups_down_until:
                return email
            try:
                user = self._call("users.lookupByEmail", {"email": email})["user"]["id"]
            except UnknownUser:
                self._users[email] = email
            except TransientError:
                self._lookups_down_until = time.monotonic() + LOOKUP_BACKOFF
                return email
            except (NotifyError, KeyError, TypeError):
                return email
            else:
                self._users[email] = f"<@{user}>"
        return self._users[email]

    def _text(self, message: Message) -> str:
        links = (f"<{url}|{escape(label).replace('|', '')}>" for label, url in message.links)
        lines = [escape(message.headline), *(escape(line) for line in message.lines), *links]
        if message.mentions:
            lines.append("Owners: " + ", ".join(self._mention(e) for e in message.mentions))
        return "\n".join(lines)

    def send(self, message: Message) -> dict:
        body = self._call("chat.postMessage", {"channel": self.channel, "text": self._text(message)})
        return ref(body, "chat.postMessage")

    def reply(self, parent: dict, message: Message) -> dict:
        channel, ts = parent_ref(parent)
        body = self._call("chat.postMessage", {"channel": channel, "thread_ts": ts, "text": self._text(message)})
        return ref(body, "chat.postMessage")

    def update(self, parent: dict, message: Message) -> None:
        channel, ts = parent_ref(parent)
        self._call("chat.update", {"channel": channel, "ts": ts, "text": self._text(message)})
