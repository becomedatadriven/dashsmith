"""The alert-state contract.

This module is self-contained: standard library only, no import from the rest
of dashsmith. It knows nothing about dashboards, datasets, files or chat
systems, and other alerting systems reuse it unchanged. With
`dashsmith.notifiers.base` (messages, notifiers, the thread rule) and
`dashsmith.notifiers.slack` it makes up the alert contract.

An alert instance is identified by an `InstanceKey` `(source, check, key)`.
Each evaluation of an instance is an `Observation`; `plan` turns the previous
`InstanceState` and an observation into a `Transition` (or None when there is
nothing to write and nothing to send).

Transition table (`prev` None counts as normal):

    prev     fired  action   ack on episode  ->  new      message
    normal   yes    deliver  -                   firing   FIRE, firing_since = now
    normal   yes    hold     -                   held     HOLD_NOTE
    held     yes    hold     -                   held     nothing
    held     yes    deliver  -                   firing   FIRE, firing_since = now
    held     no     -        -                   normal   nothing (state written)
    firing   yes    deliver  no                  firing   REMINDER when remind_every
                                                          has elapsed since the last
                                                          message, else nothing
    firing   yes    deliver  yes                 firing   nothing
    firing   yes    hold     -                   firing   nothing
    firing   no     -        -                   normal   RESOLVED, keeps ack and refs
    normal   no     -        -                   normal   nothing

While firing, a changed payload with no message is returned as a Transition
with `notify=None` so the caller can persist it silently.

Ack rule: an `Ack` belongs to one episode, identified by the `firing_since` it
was given for. It holds reminders only; FIRE and RESOLVED are always sent. A
resolve ends the episode, and the next FIRE starts with no ack.
`acknowledge` raises `NotFiring` unless the instance is firing.

Delivery rule, followed by every caller: send first, persist after. The new
state is written only when every pending notifier accepted the message (or
there was no message). A failed send leaves the previous state so the next
evaluation retries. `deliver` tracks per-notifier outcomes: the refs of the
notifiers that accepted, and the names of those that failed, so a retry sends
only to the failed ones.

Dataclass fields that hold dicts (`last_payload`, `refs`, payloads) are shared
by reference between states and transitions, not copied. Callers must treat
them as read-only and build a new dict to change one.

Storage is behind the `StateStore` protocol.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Protocol

InstanceKey = tuple[str, str, str]

NORMAL = "normal"
HELD = "held"
FIRING = "firing"

DELIVER = "deliver"
HOLD = "hold"

FIRE = "fire"
REMINDER = "reminder"
RESOLVED = "resolved"
HOLD_NOTE = "hold"


def _dt(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _parse_dt(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value is not None else None


@dataclass(frozen=True)
class Ack:
    episode: datetime
    at: datetime
    by: str
    reason: str

    def covers(self, state: InstanceState) -> bool:
        return state.state == FIRING and state.firing_since == self.episode

    def to_dict(self) -> dict:
        return {
            "episode": _dt(self.episode),
            "at": _dt(self.at),
            "by": self.by,
            "reason": self.reason,
        }

    @classmethod
    def from_dict(cls, d: dict) -> Ack:
        return cls(
            episode=_parse_dt(d["episode"]),
            at=_parse_dt(d["at"]),
            by=d["by"],
            reason=d["reason"],
        )


@dataclass(frozen=True)
class InstanceState:
    state: str = NORMAL
    firing_since: datetime | None = None
    last_notified_at: datetime | None = None
    last_payload: dict = field(default_factory=dict)
    refs: dict[str, dict] = field(default_factory=dict)
    ack: Ack | None = None

    def to_dict(self) -> dict:
        return {
            "state": self.state,
            "firing_since": _dt(self.firing_since),
            "last_notified_at": _dt(self.last_notified_at),
            "last_payload": self.last_payload,
            "refs": self.refs,
            "ack": self.ack.to_dict() if self.ack else None,
        }

    @classmethod
    def from_dict(cls, d: dict) -> InstanceState:
        return cls(
            state=d.get("state", NORMAL),
            firing_since=_parse_dt(d.get("firing_since")),
            last_notified_at=_parse_dt(d.get("last_notified_at")),
            last_payload=d.get("last_payload") or {},
            refs=d.get("refs") or {},
            ack=Ack.from_dict(d["ack"]) if d.get("ack") else None,
        )


@dataclass(frozen=True)
class Observation:
    fired: bool
    action: str = DELIVER
    payload: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {"fired": self.fired, "action": self.action, "payload": self.payload}

    @classmethod
    def from_dict(cls, d: dict) -> Observation:
        return cls(
            fired=d["fired"],
            action=d.get("action", DELIVER),
            payload=d.get("payload") or {},
        )


@dataclass(frozen=True)
class Transition:
    new_state: InstanceState
    notify: str | None
    firing_for: timedelta = timedelta(0)

    def to_dict(self) -> dict:
        return {
            "new_state": self.new_state.to_dict(),
            "notify": self.notify,
            "firing_for": self.firing_for.total_seconds(),
        }

    @classmethod
    def from_dict(cls, d: dict) -> Transition:
        return cls(
            new_state=InstanceState.from_dict(d["new_state"]),
            notify=d.get("notify"),
            firing_for=timedelta(seconds=d.get("firing_for", 0)),
        )


_INTERVAL = re.compile(r"([0-9]+)([mhd])")
_UNITS = {"m": "minutes", "h": "hours", "d": "days"}


def parse_interval(text: str) -> timedelta | None:
    """Parse `30m`, `4h` or `1d`; `never` gives None; anything else is a ValueError."""
    text = text.strip().lower()
    if text == "never":
        return None
    m = _INTERVAL.fullmatch(text)
    if not m:
        raise ValueError(f"invalid interval {text!r}: use e.g. 30m, 4h, 1d or never")
    amount = int(m.group(1))
    if amount == 0:
        raise ValueError(f"invalid interval {text!r}: must be greater than zero")
    return timedelta(**{_UNITS[m.group(2)]: amount})


def reminder_due(state: InstanceState, *, now: datetime, remind_every: timedelta | None) -> bool:
    """True when the instance is firing, not acked for this episode, and
    `remind_every` has elapsed since the last message."""
    if state.state != FIRING or remind_every is None:
        return False
    if state.ack is not None and state.ack.covers(state):
        return False
    if state.last_notified_at is None:
        return True
    return now - state.last_notified_at >= remind_every


def plan(
    prev: InstanceState | None,
    obs: Observation,
    *,
    now: datetime,
    remind_every: timedelta | None,
) -> Transition | None:
    """Decide the transition for one observation. Pure: no I/O."""
    prev = prev or InstanceState()
    hold = obs.action == HOLD

    if prev.state == NORMAL:
        if not obs.fired:
            return None
        if hold:
            return Transition(
                InstanceState(state=HELD, last_notified_at=now, last_payload=obs.payload),
                HOLD_NOTE,
            )
        return _fire(obs, now)

    if prev.state == HELD:
        if not obs.fired:
            return Transition(InstanceState(), None)
        if hold:
            return None
        return _fire(obs, now)

    # firing
    if not obs.fired:
        new = InstanceState(
            state=NORMAL,
            firing_since=prev.firing_since,
            last_notified_at=now,
            last_payload=prev.last_payload,
            refs=prev.refs,
            ack=prev.ack,
        )
        return Transition(new, RESOLVED, _firing_for(prev, now))
    if not hold and reminder_due(prev, now=now, remind_every=remind_every):
        new = _replace_state(prev, last_notified_at=now, last_payload=obs.payload)
        return Transition(new, REMINDER, _firing_for(prev, now))
    if obs.payload != prev.last_payload:
        return Transition(_replace_state(prev, last_payload=obs.payload), None)
    return None


def _firing_for(state: InstanceState, now: datetime) -> timedelta:
    return now - state.firing_since if state.firing_since else timedelta(0)


def _fire(obs: Observation, now: datetime) -> Transition:
    return Transition(
        InstanceState(
            state=FIRING,
            firing_since=now,
            last_notified_at=now,
            last_payload=obs.payload,
        ),
        FIRE,
    )


def _replace_state(state: InstanceState, **changes) -> InstanceState:
    """A copy of `state` with the given fields replaced."""
    return replace(state, **changes)


class NotFiring(Exception):
    """The instance is not firing, so there is nothing to acknowledge."""


def acknowledge(state: InstanceState, *, at: datetime, by: str, reason: str) -> InstanceState:
    """Ack the current episode. Raises `NotFiring` unless the instance is firing."""
    if state.state != FIRING or state.firing_since is None:
        raise NotFiring("instance is not firing")
    return _replace_state(state, ack=Ack(episode=state.firing_since, at=at, by=by, reason=reason))


def deliver(pending: list[str], send: Callable[[str], dict | None]) -> tuple[dict[str, dict], list[str]]:
    """Call `send(name)` for each pending notifier name.

    Returns `(refs, failed)`: refs of the notifiers that returned a dict, and
    the names of those that raised or returned None. Never raises.
    """
    refs: dict[str, dict] = {}
    failed: list[str] = []
    for name in pending:
        try:
            ref = send(name)
        except Exception:
            failed.append(name)
            continue
        if isinstance(ref, dict):
            refs[name] = ref
        else:
            failed.append(name)
    return refs, failed


class StateStore(Protocol):
    def load(self, key: InstanceKey) -> InstanceState | None: ...

    def load_all(self, source: str | None = None, check: str | None = None) -> dict[InstanceKey, InstanceState]: ...

    def save(self, key: InstanceKey, state: InstanceState) -> None: ...
