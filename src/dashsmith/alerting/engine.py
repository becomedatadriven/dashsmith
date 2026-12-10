"""Evaluates dashboard alerts and delivers their messages, following the alert-state contract.

An instance is `(dashboard slug, alert name, item key)`. Two clocks drive it:

- `evaluate` runs an alert's `check` on its inputs' stored rows (after a refresh of any of them) and plans a
  transition per instance with `lifecycle.plan`, with the alert's `fire_after` and `resolve_after`. Only an
  evaluation after a scheduled refresh of one of its inputs counts toward them: one after "Refresh now", the
  start-up refresh or `evaluate_unevaluated` observes with `counts=False`, so it starts, advances and ends no
  pending or recovering run (with a count of 1 it still fires and resolves, as every evaluation does).
- `tick` (the refresher's scheduler tick) works from stored state alone: it retries deliveries that some
  notifier did not accept, sends due reminders, and retries a pending error notice.

Delivery follows the contract: send first, persist after. It goes to the alert's notifiers that were built; one
that is not (not configured, or its options are incomplete) is skipped, with an error logged once per
evaluation and per tick. A transition whose message every notifier of the
alert accepted is saved as the instance's state; otherwise it is kept as the instance's pending delivery, with
the refs of the notifiers that accepted, and only the others get it again. While a delivery is pending the
instance takes no new transition.

Threads: FIRE is a new message per notifier, whose ref is the episode's parent. REMINDER, RESOLVED and ACKED
are replies to the parent, which is then rewritten with the same message; a notifier with no parent ref for
the episode gets a new message, which becomes its parent. ERROR and ERROR CLEARED are new messages outside any
episode.

An evaluation that cannot run (an input missing or in error, `check` raising, a malformed result) is an error:
instance states stay as they are, one `[ERROR]` notice goes out when the alert enters error, and one
`[ERROR CLEARED]` when it leaves it, to the notifiers that accepted the `[ERROR]`. An input counts as in error
when it, or any dataset it is built from, failed on its last run.

Fail fast: `evaluate`, one alert's part of `tick` and `acknowledge` are each one pass. Once a notifier raises
`TransientError` in a pass (it cannot be reached or is overloaded), the rest of the pass does not call it again;
its deliveries stay pending with that error, so an outage costs one failed call per alert per pass, not one per
instance. Any other failure fails only that message. A pending delivery records the last error (at most
MAX_ERROR_LENGTH characters) of each notifier that has not accepted it.

`evaluate_affected`, `evaluate_unevaluated` and `tick` never raise: every failure is logged.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Collection, Iterator
from contextlib import contextmanager
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

from dashsmith.alerting.files import FileStateStore
from dashsmith.alerting.lifecycle import (
    EPISODE_STATES,
    FIRE,
    FIRING,
    REMINDER,
    RESOLVED,
    Ack,
    InstanceKey,
    InstanceState,
    NotFiring,
    Observation,
    Transition,
    acknowledge,
    deliver,
    plan,
)
from dashsmith.notifiers import Message, Notifier, NotifyError, TransientError, deliver_in_thread
from dashsmith.registry import Alert, Dashboard

log = logging.getLogger("dashsmith.alerts")

ACKED = "acked"
ERROR = "error"
ERROR_CLEARED = "error_cleared"
MAX_KEY_LENGTH = 200
MAX_ERROR_LENGTH = 300


def now_utc() -> datetime:
    return datetime.now(UTC)


class EvaluationError(Exception):
    """An evaluation that could not decide what is firing; its message is shown in the `[ERROR]` notice."""


def message_to_dict(message: Message) -> dict:
    return asdict(message)


def message_from_dict(d: dict) -> Message:
    return Message(
        kind=d["kind"],
        headline=d["headline"],
        lines=tuple(d.get("lines") or ()),
        links=tuple((label, url) for label, url in d.get("links") or ()),
        mentions=tuple(d.get("mentions") or ()),
    )


def _hours(delta: timedelta) -> int:
    return int(delta.total_seconds() // 3600)


def validate_items(result: Any) -> dict[str, dict]:
    """The items of a `check` result by key, each as the payload kept with its instance."""
    if not isinstance(result, list) or not all(isinstance(item, dict) for item in result):
        raise EvaluationError(f"check returned {type(result).__name__}, not a list of dicts")
    items: dict[str, dict] = {}
    for item in result:
        key, summary = item.get("key"), item.get("summary")
        if not isinstance(key, str) or not 0 < len(key) <= MAX_KEY_LENGTH:
            raise EvaluationError(f"every item needs a 'key': a string of 1 to {MAX_KEY_LENGTH} characters")
        if not isinstance(summary, str):
            raise EvaluationError(f"item {key!r} needs a 'summary' string")
        if key in items:
            raise EvaluationError(f"two items have the key {key!r}")
        payload = {"summary": summary}
        if item.get("values") is not None:
            payload["values"] = item["values"]
        if item.get("as_of") is not None:
            payload["as_of"] = str(item["as_of"])
        items[key] = payload
    return items


class AlertEngine:
    def __init__(
        self,
        dashboards: dict[str, Dashboard],
        store,
        states: FileStateStore,
        notifiers: dict[str, Notifier],
        public_url: str,
        clock: Callable[[], datetime] = now_utc,
    ):
        self.dashboards = dashboards
        # Anything with `read(slug, dataset) -> entry | None`, as `Stores`: the entry's metadata keys, and "rows"
        # once the dataset has rows.
        self.store = store
        self.states = states
        self.notifiers = notifiers
        self.public_url = public_url.rstrip("/")
        self.clock = clock
        # Per thread: the notifiers that failed in the current pass, with their error, or None outside a pass.
        self._pass = threading.local()

    @contextmanager
    def _delivery_pass(self) -> Iterator[None]:
        self._pass.failed = {}
        try:
            yield
        finally:
            self._pass.failed = None

    def _attempt(self, name: str, where: str, call: Callable[[], dict], errors: dict[str, str]) -> dict:
        """`call()` for notifier `name`, unless it raised TransientError earlier in this pass. A failure is logged,
        recorded in `errors` (and, for a TransientError, in the pass), then raised."""
        failed = getattr(self._pass, "failed", None)
        if failed is not None and name in failed:
            errors[name] = failed[name]
            raise NotifyError(failed[name])
        try:
            ref = call()
        except Exception as exc:
            text = f"{type(exc).__name__}: {exc}"
            log.error("%s: delivery to %s failed: %s", where, name, text)
            errors[name] = text[:MAX_ERROR_LENGTH]
            if failed is not None and isinstance(exc, TransientError):
                failed[name] = text[:MAX_ERROR_LENGTH]
            raise
        if not isinstance(ref, dict):
            errors[name] = "the notifier returned no message reference"
        return ref

    # Entry points

    def evaluate_affected(self, dashboard: Dashboard, refreshed: set[str], scheduled: Collection[str] = ()) -> None:
        """Evaluate every alert of the dashboard that reads one of the refreshed datasets. `scheduled` are the
        refreshed datasets that ran for a scheduled refresh; an evaluation counts toward fire_after and
        resolve_after when the alert reads one of them."""
        for alert in dashboard.alerts.values():
            if refreshed.intersection(alert.inputs):
                try:
                    self.evaluate(dashboard, alert, counts=bool(set(scheduled).intersection(alert.inputs)))
                except Exception:
                    log.exception("%s/%s: evaluation failed", dashboard.slug, alert.name)

    def evaluate_unevaluated(self) -> None:
        """Evaluate, on their inputs' stored rows, the alerts that have never been evaluated. These evaluations do
        not count toward fire_after and resolve_after."""
        for dashboard in self.dashboards.values():
            for alert in dashboard.alerts.values():
                try:
                    if self.states.read_meta(dashboard.slug, alert.name)["last_evaluated_at"] is None:
                        self.evaluate(dashboard, alert, counts=False)
                except Exception:
                    log.exception("%s/%s: evaluation failed", dashboard.slug, alert.name)

    def tick(self) -> None:
        """Retry pending deliveries and error notices and send due reminders, for every alert."""
        for dashboard in self.dashboards.values():
            for alert in dashboard.alerts.values():
                try:
                    self._tick_alert(dashboard, alert)
                except Exception:
                    log.exception("%s/%s: tick failed", dashboard.slug, alert.name)

    def evaluate(self, dashboard: Dashboard, alert: Alert, *, counts: bool = True) -> None:
        """Run the alert's check and plan each instance's transition. `counts` is False for an evaluation that
        moves no fire_after or resolve_after count."""
        with self.states.lock(dashboard.slug, alert.name), self._delivery_pass():
            now = self.clock()
            self._log_unavailable(dashboard, alert)
            try:
                items = validate_items(self._run_check(dashboard, alert, now))
            except EvaluationError as exc:
                self._enter_error(dashboard, alert, str(exc), now)
                return
            self._leave_error(dashboard, alert, now)
            known = set(self.states.load_all(dashboard.slug, alert.name))
            keys = {item for _, _, item in known}
            keys |= set(self.states.pending_keys(dashboard.slug, alert.name)) | set(items)
            for key in sorted(keys):
                obs = Observation(fired=key in items, payload=items.get(key, {}), counts=counts)
                self._observe(dashboard, alert, key, obs, now)

    def acknowledge(self, dashboard: Dashboard, alert_name: str, key: str, by: str, reason: str) -> InstanceState:
        """Ack the episode firing now. Raises `NotFiring` when the instance is not firing. The ack is saved even
        when telling the notifiers fails."""
        alert = dashboard.alerts[alert_name]
        ikey = (dashboard.slug, alert.name, key)
        with self.states.lock(dashboard.slug, alert.name), self._delivery_pass():
            now = self.clock()
            state = self.states.load(ikey)
            if state is None:
                raise NotFiring("instance is not firing")
            acked = acknowledge(state, at=now, by=by, reason=reason)
            self.states.save(ikey, acked)
            message = self.render(ACKED, dashboard, alert, key, acked, acked.last_payload, timedelta(0), acked.ack)
            self._event(dashboard, alert, key, message, now, by=by)
            where = f"{dashboard.slug}/{alert.name}/{key}"
            for name in self._targets(alert):
                try:
                    self._attempt(name, where, lambda n=name: self._send_in_thread(n, acked.refs.get(n), message), {})
                except Exception:
                    pass  # logged by _attempt; the ack stays saved
            return acked

    def orphaned(self) -> dict[tuple[str, str], list[str]]:
        """Firing or recovering instance keys per (slug, alert) whose alert is not configured."""
        out: dict[tuple[str, str], list[str]] = {}
        for (slug, name, key), state in self.states.load_all().items():
            dashboard = self.dashboards.get(slug)
            if state.state in EPISODE_STATES and (dashboard is None or name not in dashboard.alerts):
                out.setdefault((slug, name), []).append(key)
        return out

    # Evaluation

    def _read(self, dashboard: Dashboard, name: str) -> dict:
        try:
            return self.store.read(dashboard.slug, name) or {}
        except Exception as exc:
            raise EvaluationError(f"reading dataset {name} failed: {type(exc).__name__}: {exc}") from exc

    def _run_check(self, dashboard: Dashboard, alert: Alert, now: datetime) -> Any:
        """Run `check` on its inputs' stored rows. The inputs and every dataset they are built from, directly or
        through transforms, must have no error: a transform keeps computing on the last good rows of a failed
        query, so its own entry alone does not show the failure."""
        upstream_of: dict[str, str] = {}
        for name in alert.inputs:
            todo = [name]
            while todo:
                current = todo.pop()
                if current in upstream_of:
                    continue
                upstream_of[current] = name
                dataset = dashboard.datasets.get(current)
                todo.extend(dataset.inputs if dataset else ())
        entries = {}
        for name in dashboard.datasets:
            if name not in upstream_of:
                continue
            entry = entries[name] = self._read(dashboard, name)
            if entry.get("error"):
                if name in alert.inputs:
                    raise EvaluationError(f"input {name} failed: {entry['error']}")
                raise EvaluationError(f"upstream {name} of {upstream_of[name]} failed: {entry['error']}")
        inputs = {}
        for name in alert.inputs:
            entry = entries.get(name) or self._read(dashboard, name)
            if "rows" not in entry:
                raise EvaluationError(f"input {name} has no rows yet")
            inputs[name] = entry["rows"]
        keywords: dict[str, Any] = {}
        if alert.takes_now:
            keywords["now"] = now
        if alert.takes_firing:
            keywords["firing"] = self.firing_keys(dashboard, alert)
        try:
            return alert.check(**inputs, **keywords)
        except Exception as exc:
            log.exception("%s/%s: check raised", dashboard.slug, alert.name)
            raise EvaluationError(f"check failed: {type(exc).__name__}: {exc}") from exc

    def firing_keys(self, dashboard: Dashboard, alert: Alert) -> frozenset[str]:
        """The keys of the alert's instances in an episode (firing or recovering), as `check` receives them in
        `firing`. An instance with an undelivered message counts in the state that message leads to."""
        keys = set()
        for (_, _, key), state in self.states.load_all(dashboard.slug, alert.name).items():
            if state.state in EPISODE_STATES:
                keys.add(key)
        for key in self.states.pending_keys(dashboard.slug, alert.name):
            pending = self.states.load_pending((dashboard.slug, alert.name, key)) or {}
            if InstanceState.from_dict(pending.get("new_state") or {}).state in EPISODE_STATES:
                keys.add(key)
            else:
                keys.discard(key)
        return frozenset(keys)

    def _observe(self, dashboard: Dashboard, alert: Alert, key: str, obs: Observation, now: datetime) -> None:
        ikey = (dashboard.slug, alert.name, key)
        pending = self.states.load_pending(ikey)
        if pending is not None and not self._complete(dashboard, alert, ikey, pending, now):
            return
        prev = self.states.load(ikey)
        transition = plan(
            prev,
            obs,
            now=now,
            remind_every=alert.remind_every,
            fire_after=alert.fire_after,
            resolve_after=alert.resolve_after,
        )
        if transition is not None:
            self._apply(dashboard, alert, ikey, transition, now)

    def _tick_alert(self, dashboard: Dashboard, alert: Alert) -> None:
        with self.states.lock(dashboard.slug, alert.name), self._delivery_pass():
            now = self.clock()
            self._log_unavailable(dashboard, alert)
            meta = self.states.read_meta(dashboard.slug, alert.name)
            if meta["pending_error_kind"]:
                self._send_error_notice(dashboard, alert, meta, now)
            for key in self.states.pending_keys(dashboard.slug, alert.name):
                ikey = (dashboard.slug, alert.name, key)
                self._complete(dashboard, alert, ikey, self.states.load_pending(ikey), now)
            for ikey, state in self.states.load_all(dashboard.slug, alert.name).items():
                if state.state != FIRING or self.states.load_pending(ikey) is not None:
                    continue
                again = Observation(fired=True, payload=state.last_payload, counts=False)
                transition = plan(state, again, now=now, remind_every=alert.remind_every)
                if transition is not None and transition.notify == REMINDER:
                    self._apply(dashboard, alert, ikey, transition, now)

    # Delivery

    def _apply(self, dashboard: Dashboard, alert: Alert, ikey: InstanceKey, t: Transition, now: datetime) -> None:
        if t.notify not in (FIRE, REMINDER, RESOLVED):
            self.states.save(ikey, t.new_state)
            return
        key = ikey[2]
        state = t.new_state
        message = self.render(
            t.notify,
            dashboard,
            alert,
            key,
            state,
            state.last_payload,
            t.firing_for,
            state.ack,
            evaluations=t.evaluations,
            breaching_since=t.breaching_since,
        )
        pending = {
            "kind": t.notify,
            "message": message_to_dict(message),
            "new_state": state.to_dict(),
            "delivered": {},
        }
        self._complete(dashboard, alert, ikey, pending, now)

    def _complete(self, dashboard: Dashboard, alert: Alert, ikey: InstanceKey, pending: dict, now: datetime) -> bool:
        """Send a transition's message to the alert's notifiers that have not accepted it; save the new state when
        all have, else keep it pending. True when the transition is complete."""
        kind = pending["kind"]
        message = message_from_dict(pending["message"])
        new_state = InstanceState.from_dict(pending["new_state"])
        delivered: dict[str, dict] = dict(pending.get("delivered") or {})
        parents = {} if kind == FIRE else new_state.refs
        current = self.states.load(ikey)
        if kind == REMINDER and current is not None and current.ack is not None and current.ack.covers(current):
            # Acknowledged while the reminder was pending: the ack holds it.
            if current.firing_since == new_state.firing_since:
                self.states.clear_pending(ikey)
                return True
        where = "/".join((dashboard.slug, alert.name, ikey[2]))
        errors: dict[str, str] = {}

        def send(name: str) -> dict:
            return self._attempt(name, where, lambda: self._send_in_thread(name, parents.get(name), message), errors)

        names = [n for n in self._targets(alert) if n not in delivered]
        refs, failed = deliver(names, send)
        delivered.update(refs)
        if failed:
            failing = {n: errors.get(n, "delivery failed") for n in failed}
            self.states.save_pending(ikey, {**pending, "delivered": delivered, "errors": failing})
            return False
        ack = new_state.ack
        if ack is None and current is not None and current.ack is not None:
            # An ack saved while this delivery was pending belongs to the same episode.
            if current.ack.episode == new_state.firing_since:
                ack = current.ack
        refs_now = {n: delivered.get(n) or new_state.refs.get(n) for n in alert.notify}
        final = replace(new_state, refs={n: r for n, r in refs_now.items() if r}, ack=ack)
        self.states.save_and_clear_pending(ikey, final)
        self._event(dashboard, alert, ikey[2], message, now)
        return True

    def _targets(self, alert: Alert) -> list[str]:
        """The alert's notifiers that were built, in its order."""
        return [n for n in alert.notify if n in self.notifiers]

    def _log_unavailable(self, dashboard: Dashboard, alert: Alert) -> None:
        missing = [n for n in alert.notify if n not in self.notifiers]
        if missing:
            log.error(
                "%s/%s: notifiers %s are not configured or could not be built; their messages are skipped",
                dashboard.slug,
                alert.name,
                ", ".join(missing),
            )

    def _send_in_thread(self, name: str, parent: dict | None, message: Message) -> dict:
        """`deliver_in_thread` through the notifier called `name`."""
        notifier = self.notifiers.get(name)
        if notifier is None:
            raise NotifyError(f"notifier '{name}' is not configured or could not be built")
        return deliver_in_thread(notifier, parent, message)

    # Errors

    def _enter_error(self, dashboard: Dashboard, alert: Alert, error: str, now: datetime) -> None:
        log.error("%s/%s: %s", dashboard.slug, alert.name, error)
        meta = self.states.read_meta(dashboard.slug, alert.name)
        if meta["error"] is None:
            meta.update(error_notified=False, pending_error_kind=ERROR, error_refs={}, cleared_refs={})
        meta.update(error=error, last_evaluated_at=now.isoformat())
        self.states.write_meta(dashboard.slug, alert.name, meta)
        if meta["pending_error_kind"]:
            self._send_error_notice(dashboard, alert, meta, now)

    def _leave_error(self, dashboard: Dashboard, alert: Alert, now: datetime) -> None:
        meta = self.states.read_meta(dashboard.slug, alert.name)
        if meta["error"] is not None:
            # [ERROR CLEARED] goes only to the notifiers that accepted the [ERROR].
            told = bool(meta["error_refs"])
            meta.update(error=None, cleared_refs={}, pending_error_kind=ERROR_CLEARED if told else None)
            if not told:
                meta["error_notified"] = False
        meta["last_evaluated_at"] = now.isoformat()
        self.states.write_meta(dashboard.slug, alert.name, meta)
        if meta["pending_error_kind"]:
            self._send_error_notice(dashboard, alert, meta, now)

    def _send_error_notice(self, dashboard: Dashboard, alert: Alert, meta: dict, now: datetime) -> None:
        """Send the pending [ERROR] to the notifiers that have not accepted it, or the pending [ERROR CLEARED] to
        those that accepted the [ERROR] and have not accepted the [ERROR CLEARED]."""
        kind = meta["pending_error_kind"]
        message = self.render_error(kind, dashboard, alert, meta.get("error") or "")
        done = meta["error_refs"] if kind == ERROR else meta["cleared_refs"]
        names = [n for n in self._targets(alert) if n not in done and (kind == ERROR or n in meta["error_refs"])]

        def send(name: str) -> dict:
            notifier = self.notifiers.get(name)
            if notifier is None:
                raise NotifyError(f"notifier '{name}' is not configured or could not be built")
            return notifier.send(message)

        where = f"{dashboard.slug}/{alert.name}"
        refs, failed = deliver(names, lambda n: self._attempt(n, where, lambda: send(n), {}))
        if kind == ERROR:
            meta["error_refs"] = {**meta["error_refs"], **refs}
        else:
            meta["cleared_refs"] = {**meta["cleared_refs"], **refs}
        if not failed:
            if kind == ERROR:
                meta.update(error_notified=True, pending_error_kind=None)
            else:
                meta.update(error_notified=False, pending_error_kind=None, error_refs={}, cleared_refs={})
            self._event(dashboard, alert, None, message, now)
        self.states.write_meta(dashboard.slug, alert.name, meta)

    # Messages

    def _data_through(self, dashboard: Dashboard, alert: Alert, payload: dict) -> str | None:
        if payload.get("as_of"):
            return str(payload["as_of"])
        stamps = [(self.store.read(dashboard.slug, i) or {}).get("refreshed_at") for i in alert.inputs]
        stamps = [s for s in stamps if s]
        return min(stamps)[:10] if stamps else None

    def render(
        self,
        kind: str,
        dashboard: Dashboard,
        alert: Alert,
        key: str,
        state: InstanceState,
        payload: dict,
        firing_for: timedelta,
        ack: Ack | None,
        evaluations: int = 0,
        breaching_since: datetime | None = None,
    ) -> Message:
        """The message for one instance's FIRE, REMINDER, RESOLVED or ACKED. With fire_after above 1, FIRE says
        how many evaluations breached and since when; with resolve_after above 1, RESOLVED says how many were
        clear."""
        summary = str(payload.get("summary", ""))
        through = self._data_through(dashboard, alert, payload)
        context = dashboard.title + (f" · data through {through}" if through else "")
        dashboard_link = ("See the dashboard", f"{self.public_url}/d/{dashboard.slug}/")
        ack_link = ("Acknowledge", f"{self.public_url}/d/{dashboard.slug}/alerts/#{alert.name}/{quote(key, safe='')}")
        ack_line = (
            f"Acknowledged {ack.at:%Y-%m-%d %H:%M} UTC by {ack.by}: {ack.reason}"
            if ack is not None and ack.episode == state.firing_since
            else None
        )
        lines: list[str]
        links = [dashboard_link]
        mentions: tuple[str, ...] = ()
        if kind in (FIRE, REMINDER):
            headline = (
                f"[FIRING] {alert.title} — {key}"
                if kind == FIRE
                else f"[STILL FIRING {_hours(firing_for)}h] {alert.title} — {key}"
            )
            lines = [summary, context]
            if kind == FIRE and alert.fire_after > 1 and evaluations and breaching_since is not None:
                lines.append(f"Breaching for {evaluations} evaluations since {breaching_since:%Y-%m-%d %H:%M} UTC")
            mentions = alert.owners
            links.append(ack_link)
        elif kind == RESOLVED:
            headline = f"[RESOLVED] {alert.title} — {key} is back"
            fired = f"for {_hours(firing_for)}h; last: {summary}"
            if alert.resolve_after > 1 and evaluations:
                lines = [f"Clear for {evaluations} evaluations; fired {fired}", context]
            else:
                lines = [f"Fired {fired}", context]
            if ack_line:
                lines.append(ack_line)
        else:
            headline = f"[ACKED] {alert.title} — {key}"
            lines = [summary, context, *([ack_line] if ack_line else [])]
        return Message(kind=kind, headline=headline, lines=tuple(lines), links=tuple(links), mentions=mentions)

    def render_error(self, kind: str, dashboard: Dashboard, alert: Alert, error: str) -> Message:
        """The `[ERROR]` or `[ERROR CLEARED]` notice of an alert."""
        if kind == ERROR:
            headline = f"[ERROR] {alert.title} on {dashboard.title}: {error}"
        else:
            headline = f"[ERROR CLEARED] {alert.title} on {dashboard.title} evaluates again"
        link = ("See the dashboard", f"{self.public_url}/d/{dashboard.slug}/")
        return Message(kind=kind, headline=headline, links=(link,))

    def _event(
        self, dashboard: Dashboard, alert: Alert, key: str | None, message: Message, at: datetime, by: str | None = None
    ) -> None:
        event = {"at": at.isoformat(), "alert": alert.name, "key": key, "kind": message.kind, "text": message.text()}
        if by is not None:
            event["by"] = by
        try:
            self.states.append_event(dashboard.slug, event)
        except Exception:
            log.exception("%s/%s: writing the event log failed", dashboard.slug, alert.name)
