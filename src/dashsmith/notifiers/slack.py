"""Slack through its Web API: a message per alert, replies in its thread, edits in place.

Standard library only: part of the alert contract with `dashsmith.notifiers.base`.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any

from dashsmith.notifiers.base import Message, Notifier, NotifierConfigError, NotifyError, TransientError

API = "https://slack.com/api/"
RETRY_DELAY = 0.5
# After a lookup fails on the network or with a transient error, mentions are written as emails for this long.
LOOKUP_BACKOFF = 600.0
# The color bar of a message, by its kind: red while it burns, grey once someone acknowledged it, amber when the
# alert can't evaluate, green when it is over. Other kinds are light grey.
COLORS = {
    "fire": "#d63232",
    "reminder": "#d63232",
    "acked": "#6b7280",
    "error": "#d69632",
    "resolved": "#36a64f",
    "error_cleared": "#36a64f",
}
DEFAULT_COLOR = "#cccccc"


class UnknownUser(NotifyError):
    """Slack names no user for the looked-up email: none has it, or the token may not look emails up."""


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
    """A `post(method, payload)` that calls the Slack Web API with a bearer token, through urllib.

    Raises TransientError for a network error, HTTP 5xx and 429, and NotifyError for any other HTTP error."""

    def post(method: str, payload: dict) -> dict:
        request = urllib.request.Request(
            API + method,
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json; charset=utf-8", "Authorization": f"Bearer {token}"},
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - fixed https host
                raw = response.read()
        except urllib.error.HTTPError as exc:
            if exc.code == 429 or exc.code >= 500:
                raise TransientError(f"Slack {method}: HTTP {exc.code}") from None
            raise NotifyError(f"Slack {method}: HTTP {exc.code}") from None
        except (urllib.error.URLError, OSError) as exc:
            raise TransientError(f"Slack {method}: {type(exc).__name__}") from None
        try:
            body = json.loads(raw)
        except ValueError:
            raise NotifyError(f"Slack {method}: the response is not JSON") from None
        if not isinstance(body, dict):
            raise NotifyError(f"Slack {method}: the response is not a JSON object")
        return body

    return post


class SlackNotifier(Notifier):
    """Options: token (a bot token with chat:write), channel (id or name), members (email -> Slack member id, for
    mentions), timeout (seconds, 5).

    Each message is one attachment whose color bar follows its kind (COLORS). A call that fails on the network,
    with HTTP 429 or 5xx, is retried once after a short pause.

    An owner is mentioned through `members` when it lists their email. Any other email is looked up in Slack,
    which needs the users:read.email scope; an email Slack does not know, or a lookup the token may not make, is
    written out as text. When a lookup fails on the network or with HTTP 429 or 5xx, no lookup is made for
    LOOKUP_BACKOFF seconds and emails are written out as text."""

    type = "slack"
    threads = True

    def __init__(
        self,
        name: str,
        channel: str,
        post: Callable[[str, dict], dict],
        retry_delay: float = RETRY_DELAY,
        members: dict[str, str] | None = None,
    ):
        super().__init__(name)
        self.channel = channel
        self._post = post
        self._retry_delay = min(retry_delay, 1.0)
        # Email -> what a mention writes: `<@id>`, or the email itself once Slack said it has no such user.
        self._users: dict[str, str] = {email: f"<@{member}>" for email, member in (members or {}).items()}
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
        members = options.get("members") or {}
        if not isinstance(members, dict) or not all(
            isinstance(k, str) and isinstance(v, str) and v for k, v in members.items()
        ):
            raise NotifierConfigError(f"notifier '{name}': option 'members' maps emails to Slack member ids")
        return cls(
            name,
            str(options["channel"]),
            default_post(str(options["token"]), timeout),
            members={k.strip().lower(): v.strip() for k, v in members.items()},
        )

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
            if method == "users.lookupByEmail" and error in ("users_not_found", "missing_scope"):
                raise UnknownUser(f"Slack {method}: {error}")
            raise NotifyError(f"Slack {method}: {error}")
        return body

    def _mention(self, owner: str) -> str:
        email = owner.strip().lower()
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

    def _body(self, message: Message) -> dict:
        """The message as one attachment with a color bar by kind; `fallback` is what notifications show."""
        return {
            "attachments": [
                {
                    "color": COLORS.get(message.kind, DEFAULT_COLOR),
                    "text": self._text(message),
                    "mrkdwn_in": ["text"],
                    "fallback": escape(message.headline),
                }
            ]
        }

    def send(self, message: Message) -> dict:
        body = self._call("chat.postMessage", {"channel": self.channel, **self._body(message)})
        return ref(body, "chat.postMessage")

    def reply(self, parent: dict, message: Message) -> dict:
        channel, ts = parent_ref(parent)
        body = self._call("chat.postMessage", {"channel": channel, "thread_ts": ts, **self._body(message)})
        return ref(body, "chat.postMessage")

    def update(self, parent: dict, message: Message) -> None:
        channel, ts = parent_ref(parent)
        self._call("chat.update", {"channel": channel, "ts": ts, **self._body(message)})
