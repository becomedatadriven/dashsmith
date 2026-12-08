"""Runs each dataset on its cron schedule, one at a time, and stores the results.

A query runs on its data source; a Python transform runs here on the stored rows of its inputs, after them.
After a pass, the alerts that read a dataset of the pass are evaluated; every scheduler tick lets the alert
engine retry deliveries and send due reminders.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from croniter import croniter

from dashsmith.registry import Dashboard
from dashsmith.sources import QueryError, Source
from dashsmith.store import Store

if TYPE_CHECKING:
    from dashsmith.alerting.engine import AlertEngine

log = logging.getLogger("dashsmith.refresher")


def now_utc() -> datetime:
    return datetime.now(UTC)


def previous_fire(cron: str, at: datetime, timezone: str = "UTC") -> datetime:
    """The cron's last fire at or before `at`, with the cron read as wall-clock time in `timezone`; in UTC."""
    return croniter(cron, at.astimezone(ZoneInfo(timezone))).get_prev(datetime).astimezone(UTC)


def next_fire(cron: str, at: datetime, timezone: str = "UTC") -> datetime:
    """The cron's first fire after `at`, with the cron read as wall-clock time in `timezone`; in UTC."""
    return croniter(cron, at.astimezone(ZoneInfo(timezone))).get_next(datetime).astimezone(UTC)


class Refresher:
    def __init__(
        self,
        dashboards: dict[str, Dashboard],
        store: Store,
        sources: dict[str, Source],
        engine: AlertEngine | None = None,
    ):
        self.dashboards = dashboards
        self.store = store
        self.sources = sources
        self.engine = engine
        self.running: tuple[str, str] | None = None
        # Datasets waiting to run, per dashboard; the queue holds each dashboard at most once.
        self._pending: dict[str, set[str]] = {}
        self._queue: asyncio.Queue[str] = asyncio.Queue()
        self._next: dict[tuple[str, str], datetime] = {}

    @property
    def queued(self) -> set[str]:
        return set(self._pending)

    def outdated(self, dashboard: Dashboard, at: datetime) -> list[str]:
        """Datasets with no result, a result from other source, one older than their last scheduled run,
        or a transform older than one of its inputs."""
        names = []
        entries = {name: self.store.read(dashboard.slug, name) for name in dashboard.datasets}
        for name, dataset in dashboard.datasets.items():
            entry = entries[name]
            if (
                entry is None
                or entry.get("source_hash") != dataset.source_hash
                or datetime.fromisoformat(entry["attempted_at"]) < previous_fire(dataset.refresh, at, dataset.timezone)
                or any((entries[i] or {}).get("refreshed_at", "") > entry["attempted_at"] for i in dataset.inputs)
            ):
                names.append(name)
        return names

    def compute(self, dashboard: Dashboard, name: str) -> list[dict]:
        """Rows of one dataset: its query on its source, or its transform on the stored rows of its inputs."""
        dataset = dashboard.datasets[name]
        if dataset.kind == "query":
            source = self.sources.get(dataset.source_name)
            if source is None:
                raise QueryError(f"source '{dataset.source_name}' is not configured")
            return source.query(dataset.sql, f"{dashboard.slug}/{name}")
        inputs = {}
        for i in dataset.inputs:
            entry = self.store.read(dashboard.slug, i) or {}
            if "rows" not in entry:
                raise QueryError(f"input {i} has no rows yet")
            inputs[i] = entry["rows"]
        try:
            rows = dataset.build(**inputs)
        except Exception as exc:
            log.exception("%s/%s transform failed", dashboard.slug, name)
            raise QueryError(f"transform failed: {type(exc).__name__}: {exc}") from exc
        if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
            raise QueryError(f"transform returned {type(rows).__name__}, not a list of dicts")
        return rows

    def enqueue(self, slug: str, datasets: list[str] | None = None, reason: str = "manual") -> bool:
        """Queue datasets (default: all) of a dashboard; False if they were all queued already."""
        names = set(datasets or self.dashboards[slug].datasets)
        pending = self._pending.get(slug)
        if pending is not None:
            added = names - pending
            pending |= names
            return bool(added)
        self._pending[slug] = names
        self._queue.put_nowait(slug)
        log.info("queued %s (%s): %s", slug, reason, ", ".join(sorted(names)))
        return True

    def run_dataset(self, dashboard: Dashboard, name: str) -> None:
        dataset = dashboard.datasets[name]
        previous = self.store.read(dashboard.slug, name) or {}
        started = time.monotonic()
        attempted_at = now_utc().isoformat()
        try:
            rows = self.compute(dashboard, name)
        except QueryError as exc:
            log.error("%s/%s failed: %s", dashboard.slug, name, exc)
            # Keep serving the last good rows, flagged with the error.
            self.store.write(
                dashboard.slug,
                name,
                {
                    **previous,
                    "source_hash": previous.get("source_hash", ""),
                    "attempted_at": attempted_at,
                    "error": str(exc),
                },
            )
            return
        duration_ms = int((time.monotonic() - started) * 1000)
        self.store.write(
            dashboard.slug,
            name,
            {
                "rows": rows,
                "refreshed_at": attempted_at,
                "attempted_at": attempted_at,
                "duration_ms": duration_ms,
                "source_hash": dataset.source_hash,
                "error": None,
            },
        )
        log.info("%s/%s: %d rows in %d ms", dashboard.slug, name, len(rows), duration_ms)

    async def worker(self) -> None:
        while True:
            slug = await self._queue.get()
            dashboard = self.dashboards[slug]
            # A refreshed input makes every transform that reads it run again, after it.
            names = dashboard.downstream(self._pending.pop(slug, set()))
            ran: set[str] = set()
            try:
                for name in dashboard.datasets:
                    if name in names:
                        self.running = (slug, name)
                        await asyncio.to_thread(self.run_dataset, dashboard, name)
                        ran.add(name)
                self.running = None
                if self.engine is not None and ran:
                    await asyncio.to_thread(self.engine.evaluate_affected, dashboard, ran)
            except Exception:
                log.exception("refresh of %s stopped", slug)
            finally:
                self.running = None
                self._queue.task_done()

    def schedule(self, at: datetime) -> None:
        """Queue every dataset whose next run is due, and work out the one after."""
        for slug, dashboard in self.dashboards.items():
            due = []
            for name, dataset in dashboard.datasets.items():
                key = (slug, name)
                if key not in self._next:
                    self._next[key] = next_fire(dataset.refresh, at, dataset.timezone)
                elif at >= self._next[key]:
                    due.append(name)
                    self._next[key] = next_fire(dataset.refresh, at, dataset.timezone)
            if due:
                self.enqueue(slug, due, reason="schedule")

    def startup(self, at: datetime) -> None:
        """Queue every dataset that is outdated at start-up."""
        for slug, dashboard in self.dashboards.items():
            stale = self.outdated(dashboard, at)
            if stale:
                self.enqueue(slug, stale, reason="startup")

    async def scheduler(self, tick_seconds: float = 30) -> None:
        """Runs each dataset on its cron, from now on, and ticks the alert engine."""
        self.schedule(now_utc())
        while True:
            await asyncio.sleep(tick_seconds)
            self.schedule(now_utc())
            if self.engine is not None:
                try:
                    await asyncio.to_thread(self.engine.tick)
                except Exception:
                    log.exception("alert tick failed")

    def next_run(self, slug: str, name: str | None = None) -> datetime | None:
        """The next scheduled run of one dataset, or the earliest among the dashboard's."""
        if name is not None:
            return self._next.get((slug, name))
        runs = [t for (s, _), t in self._next.items() if s == slug]
        return min(runs) if runs else None
