"""Notifiers: the built-in `log` and Slack, and plugins under the `dashsmith.notifiers` group."""

from __future__ import annotations

from importlib.metadata import entry_points
from typing import Any

from dashsmith.notifiers.base import (
    Message,
    Notifier,
    NotifierConfigError,
    NotifyError,
    TransientError,
    deliver_in_thread,
)

ENTRY_POINT_GROUP = "dashsmith.notifiers"

__all__ = [
    "Message",
    "Notifier",
    "NotifierConfigError",
    "NotifyError",
    "TransientError",
    "available",
    "deliver_in_thread",
    "build_notifiers",
]


def available() -> dict[str, type[Notifier]]:
    """Notifier classes by `type`: the built-ins, then plugins, which may replace a built-in of the same type."""
    from dashsmith.notifiers.log import LogNotifier
    from dashsmith.notifiers.slack import SlackNotifier

    types: dict[str, type[Notifier]] = {LogNotifier.type: LogNotifier, SlackNotifier.type: SlackNotifier}
    for ep in entry_points(group=ENTRY_POINT_GROUP):
        cls = ep.load()
        if not (isinstance(cls, type) and issubclass(cls, Notifier)):
            raise NotifierConfigError(f"entry point {ep.name} = {ep.value} is not a dashsmith Notifier subclass")
        types[getattr(cls, "type", ep.name)] = cls
    return types


def build_notifiers(config: dict[str, dict], strict: bool = True) -> dict[str, Notifier]:
    """One Notifier per entry of dashsmith.yml's `notifiers`, built from its options.

    With strict=False a notifier that cannot be built (a missing option or extra) is left out and the rest are
    built. An unknown type always raises."""
    types = available()
    notifiers: dict[str, Notifier] = {}
    for name, options in config.items():
        kind = options["type"]
        if kind not in types:
            raise NotifierConfigError(
                f"notifier '{name}': unknown type '{kind}'; installed types are {sorted(types)}. "
                f"A plugin package registers more under the '{ENTRY_POINT_GROUP}' entry points."
            )
        extra = types[kind].missing_extra()
        try:
            if extra:
                raise NotifierConfigError(
                    f"notifier '{name}' needs the {extra} extra: pip install \"dashsmith[{extra}]\""
                )
            opts: dict[str, Any] = {k: v for k, v in options.items() if k != "type"}
            notifiers[name] = types[kind].from_config(name, opts)
        except Exception:
            if strict:
                raise
    return notifiers
