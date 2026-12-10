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

Transition table (`prev` None counts as normal), with `fire_after` F and
`resolve_after` R at their default of 1:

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

With F or R above 1, `streak` counts consecutive observations in the current
direction, and two more states hold an instance on its way:

    prev        fired  condition          ->  new         message
    normal      yes    F > 1                  pending     nothing, streak 1, pending_since = now
    pending     yes    streak + 1 < F         pending     nothing, streak + 1
    pending     yes    streak + 1 >= F        firing      FIRE, firing_since = now
    pending     no     -                      normal      nothing
    firing      no     R > 1                  recovering  nothing, streak 1
    recovering  no     streak + 1 < R         recovering  nothing, streak + 1
    recovering  no     streak + 1 >= R        normal      RESOLVED, keeps ack and refs
    recovering  yes    -                      firing      nothing, streak 0, same episode

A pending instance is not in an episode: it has no thread and no ack. A
recovering one is: its ack holds, and it gets no reminders. `hold` treats
pending like normal and recovering like firing.

An observation with `counts=False` moves no streak: it does not start, advance
or end pending or recovering. It still fires when F is 1 and resolves when R is
1, so with the defaults every observation behaves the same.

While firing, a changed payload with no message is returned as a Transition
with `notify=None` so the caller can persist it silently. So is the payload of
a breaching observation while pending, which is kept to show what breaches.

Ack rule: an `Ack` belongs to one episode, identified by the `firing_since` it
was given for. It holds reminders only; FIRE and RESOLVED are always sent. A
resolve ends the episode, and the next FIRE starts with no ack.
`acknowledge` raises `NotFiring` unless the instance is firing or recovering.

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
PENDING = "pending"
RECOVERING = "recovering"
# The states of an instance in an episode: it has fired and not resolved yet.
EPISODE_STATES = frozenset({FIRING, RECOVERING})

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
        return state.state in EPISODE_STATES and state.firing_since == self.episode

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
    # Consecutive observations in the current direction: breaching while pending, clear while recovering; 0 in
    # any other state.
    streak: int = 0
    # The first observation of the current pending run; None unless pending.
    pending_since: datetime | None = None

    def to_dict(self) -> dict:
        return {
            "state": self.state,
            "firing_since": _dt(self.firing_since),
            "last_notified_at": _dt(self.last_notified_at),
            "last_payload": self.last_payload,
            "refs": self.refs,
            "ack": self.ack.to_dict() if self.ack else None,
            "streak": self.streak,
            "pending_since": _dt(self.pending_since),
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
            streak=int(d.get("streak") or 0),
            pending_since=_parse_dt(d.get("pending_since")),
        )


@dataclass(frozen=True)
class Observation:
    fired: bool
    action: str = DELIVER
    payload: dict = field(default_factory=dict)
    # False for an observation that moves no streak (see the module docstring).
    counts: bool = True

    def to_dict(self) -> dict:
        return {"fired": self.fired, "action": self.action, "payload": self.payload, "counts": self.counts}

    @classmethod
    def from_dict(cls, d: dict) -> Observation:
        return cls(
            fired=d["fired"],
            action=d.get("action", DELIVER),
            payload=d.get("payload") or {},
            counts=d.get("counts", True),
        )


@dataclass(frozen=True)
class Transition:
    new_state: InstanceState
    notify: str | None
    firing_for: timedelta = timedelta(0)
    # For FIRE: the breaching observations that led to it, and when the first of them was made. For RESOLVED: the
    # clear observations that led to it. 0 and None otherwise.
    evaluations: int = 0
    breaching_since: datetime | None = None

    def to_dict(self) -> dict:
        return {
            "new_state": self.new_state.to_dict(),
            "notify": self.notify,
            "firing_for": self.firing_for.total_seconds(),
            "evaluations": self.evaluations,
            "breaching_since": _dt(self.breaching_since),
        }

    @classmethod
    def from_dict(cls, d: dict) -> Transition:
        return cls(
            new_state=InstanceState.from_dict(d["new_state"]),
            notify=d.get("notify"),
            firing_for=timedelta(seconds=d.get("firing_for", 0)),
            evaluations=d.get("evaluations", 0),
            breaching_since=_parse_dt(d.get("breaching_since")),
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
    fire_after: int = 1,
    resolve_after: int = 1,
) -> Transition | None:
    """Decide the transition for one observation. Pure: no I/O."""
    prev = prev or InstanceState()
    if prev.state in (NORMAL, PENDING):
        return _plan_quiet(prev, obs, now, fire_after)
    if prev.state == HELD:
        if not obs.fired:
            return Transition(InstanceState(), None)
        if obs.action == HOLD:
            return None
        return _fire(obs, now, 1, now)
    return _plan_episode(prev, obs, now, remind_every, resolve_after)


def _plan_quiet(prev: InstanceState, obs: Observation, now: datetime, fire_after: int) -> Transition | None:
    """An instance outside an episode: normal or pending."""
    streak = prev.streak if prev.state == PENDING else 0
    if not obs.fired:
        if prev.state == NORMAL or not obs.counts:
            return None
        return Transition(_replace_state(prev, state=NORMAL, streak=0, pending_since=None), None)
    if obs.action == HOLD:
        return Transition(
            InstanceState(state=HELD, last_notified_at=now, last_payload=obs.payload),
            HOLD_NOTE,
        )
    since = prev.pending_since if prev.state == PENDING and prev.pending_since else now
    if fire_after <= 1 or (obs.counts and streak + 1 >= fire_after):
        return _fire(obs, now, streak + 1, since)
    if not obs.counts:
        if prev.state == PENDING and obs.payload != prev.last_payload:
            return Transition(_replace_state(prev, last_payload=obs.payload), None)
        return None
    new = _replace_state(prev, state=PENDING, streak=streak + 1, pending_since=since, last_payload=obs.payload)
    return Transition(new, None)


def _plan_episode(
    prev: InstanceState, obs: Observation, now: datetime, remind_every: timedelta | None, resolve_after: int
) -> Transition | None:
    """An instance in an episode: firing or recovering."""
    streak = prev.streak if prev.state == RECOVERING else 0
    if not obs.fired:
        if resolve_after <= 1 or (obs.counts and streak + 1 >= resolve_after):
            new = InstanceState(
                state=NORMAL,
                firing_since=prev.firing_since,
                last_notified_at=now,
                last_payload=prev.last_payload,
                refs=prev.refs,
                ack=prev.ack,
            )
            return Transition(new, RESOLVED, _firing_for(prev, now), evaluations=streak + 1)
        if not obs.counts:
            return None
        return Transition(_replace_state(prev, state=RECOVERING, streak=streak + 1), None)
    if prev.state == RECOVERING:
        if obs.counts:
            return Transition(_replace_state(prev, state=FIRING, streak=0, last_payload=obs.payload), None)
        if obs.payload != prev.last_payload:
            return Transition(_replace_state(prev, last_payload=obs.payload), None)
        return None
    if obs.action != HOLD and reminder_due(prev, now=now, remind_every=remind_every):
        new = _replace_state(prev, last_notified_at=now, last_payload=obs.payload)
        return Transition(new, REMINDER, _firing_for(prev, now))
    if obs.payload != prev.last_payload:
        return Transition(_replace_state(prev, last_payload=obs.payload), None)
    return None


def _firing_for(state: InstanceState, now: datetime) -> timedelta:
    return now - state.firing_since if state.firing_since else timedelta(0)


def _fire(obs: Observation, now: datetime, evaluations: int, breaching_since: datetime) -> Transition:
    return Transition(
        InstanceState(
            state=FIRING,
            firing_since=now,
            last_notified_at=now,
            last_payload=obs.payload,
        ),
        FIRE,
        evaluations=evaluations,
        breaching_since=breaching_since,
    )


def _replace_state(current: InstanceState, **changes) -> InstanceState:
    """A copy of `current` with the given fields replaced."""
    return replace(current, **changes)


class NotFiring(Exception):
    """The instance is not firing, so there is nothing to acknowledge."""


def acknowledge(state: InstanceState, *, at: datetime, by: str, reason: str) -> InstanceState:
    """Ack the current episode. Raises `NotFiring` unless the instance is firing or recovering."""
    if state.state not in EPISODE_STATES or state.firing_since is None:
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
