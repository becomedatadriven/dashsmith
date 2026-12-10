"""Runs each dataset on its cron schedule, one at a time, and stores the results.

A query runs on its data source; a Python transform runs here on the stored rows of its inputs, after them.
After a pass, the alerts that read a dataset of the pass are evaluated; the evaluation counts toward an alert's
fire_after and resolve_after only when one of its inputs ran for a scheduled refresh (queued by the scheduler,
not by "Refresh now" or the start-up refresh). Every scheduler tick lets the alert engine retry deliveries and
send due reminders. With the scheduler on, once the start-up refresh is done, the
alerts never evaluated before are evaluated on the stored rows.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from croniter import CroniterBadDateError, croniter

from dashsmith.registry import Alert, Dashboard, Dataset
from dashsmith.sources import QueryError, Source
from dashsmith.stores import StoreError, Stores
from dashsmith.stores.values import normalise_rows

if TYPE_CHECKING:
    from dashsmith.alerting.engine import AlertEngine

log = logging.getLogger("dashsmith.refresher")


# The `enqueue` reason of the scheduler's refreshes: the only ones that count toward fire_after and resolve_after.
SCHEDULE = "schedule"


def now_utc() -> datetime:
    return datetime.now(UTC)


def previous_fire(cron: str, at: datetime, timezone: str = "UTC") -> datetime:
    """The cron's last fire at or before `at`, with the cron read as wall-clock time in `timezone`; in UTC."""
    return croniter(cron, at.astimezone(ZoneInfo(timezone))).get_prev(datetime).astimezone(UTC)


def next_fire(cron: str, at: datetime, timezone: str = "UTC") -> datetime:
    """The cron's first fire after `at`, with the cron read as wall-clock time in `timezone`; in UTC."""
    return croniter(cron, at.astimezone(ZoneInfo(timezone))).get_next(datetime).astimezone(UTC)


def alert_datasets(dashboard: Dashboard, alert: Alert) -> list[Dataset]:
    """The datasets whose refresh leads to the alert's evaluation: its inputs and every dataset they are built
    from, since a refresh of one runs the transforms that read it and then the alert."""
    out = []
    seen: set[str] = set()
    todo = list(alert.inputs)
    while todo:
        name = todo.pop()
        dataset = dashboard.datasets.get(name)
        if name in seen or dataset is None:
            continue
        seen.add(name)
        todo.extend(dataset.inputs)
        out.append(dataset)
    return out


def alert_due(dashboard: Dashboard, alert: Alert, at: datetime) -> datetime | None:
    """The latest fire, at or before `at`, of the crons that lead to the alert's evaluation (`alert_datasets`).
    None when none of those crons has a fire at or before `at`."""
    fires = []
    for dataset in alert_datasets(dashboard, alert):
        try:
            fires.append(previous_fire(dataset.refresh, at, dataset.timezone))
        except CroniterBadDateError:
            continue
    return max(fires, default=None)


def alert_cadence(dashboard: Dashboard, alert: Alert, at: datetime, fires: int = 50) -> timedelta | None:
    """The typical time between two scheduled evaluations of the alert: the median gap between the next `fires`
    fires, after `at`, of the crons that lead to its evaluation. None when they have fewer than two."""
    times: set[datetime] = set()
    for dataset in alert_datasets(dashboard, alert):
        current = at
        for _ in range(fires):
            try:
                current = next_fire(dataset.refresh, current, dataset.timezone)
            except CroniterBadDateError:
                break
            times.add(current)
    ordered = sorted(times)[:fires]
    gaps = sorted(b - a for a, b in zip(ordered, ordered[1:], strict=False))
    return gaps[len(gaps) // 2] if gaps else None


class Refresher:
    def __init__(
        self,
        dashboards: dict[str, Dashboard],
        store: Stores,
        sources: dict[str, Source],
        engine: AlertEngine | None = None,
        required_columns: dict[tuple[str, str], frozenset[str]] | None = None,
    ):
        self.dashboards = dashboards
        self.store = store
        self.sources = sources
        self.engine = engine
        #: Columns a dataset's result must have when it has rows, per (dashboard, dataset).
        self.required_columns = required_columns or {}
        self.running: tuple[str, str] | None = None
        # Datasets waiting to run, per dashboard; the queue holds each dashboard at most once.
        self._pending: dict[str, set[str]] = {}
        # The datasets among them that the scheduler queued, per dashboard.
        self._scheduled: dict[str, set[str]] = {}
        self._queue: asyncio.Queue[str] = asyncio.Queue()
        self._next: dict[tuple[str, str], datetime] = {}
        #: True once `first_evaluations` has evaluated the alerts never evaluated before.
        self.first_evaluations_done = False
        # Refreshes and alert work run on these threads, which nothing else uses: a request waiting on a view can
        # never hold the thread a refresh needs.
        self._executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="dashsmith-refresh")

    async def _in_thread(self, fn: Callable[..., Any], *args: Any) -> Any:
        return await asyncio.get_running_loop().run_in_executor(self._executor, fn, *args)

    def close(self) -> None:
        """Drop the work queued on the refresh threads and return once the work running there has finished, so the
        stores can close under no write. Blocks: call it off the event loop."""
        self._executor.shutdown(wait=True, cancel_futures=True)

    @property
    def queued(self) -> set[str]:
        return set(self._pending)

    def outdated(self, dashboard: Dashboard, at: datetime) -> list[str]:
        """Datasets with no result, a result from other source, one older than their last scheduled run,
        or a transform older than one of its inputs."""
        names = []
        metas = {name: self.store.meta(dashboard.slug, name) for name in dashboard.datasets}

        def refreshed_at(name: str) -> str:
            meta = metas[name]
            return (meta.refreshed_at if meta else None) or ""

        for name, dataset in dashboard.datasets.items():
            meta = metas[name]
            if (
                meta is None
                or meta.source_hash != dataset.source_hash
                or datetime.fromisoformat(meta.attempted_at) < previous_fire(dataset.refresh, at, dataset.timezone)
                or any(refreshed_at(i) > meta.attempted_at for i in dataset.inputs)
            ):
                names.append(name)
        return names

    def batches(self, dashboard: Dashboard, name: str) -> Iterable[list[dict]]:
        """Rows of one dataset, in batches: its query streamed from its source, or its transform on the stored
        rows of its inputs as one batch."""
        dataset = dashboard.datasets[name]
        if dataset.kind == "query":
            source = self.sources.get(dataset.source_name)
            if source is None:
                raise QueryError(f"source '{dataset.source_name}' is not configured")
            return source.stream(dataset.sql, f"{dashboard.slug}/{name}")
        inputs = {}
        for i in dataset.inputs:
            rows = self.store.rows(dashboard.slug, i)
            if rows is None:
                raise QueryError(f"input {i} has no rows yet")
            inputs[i] = rows
        try:
            rows = dataset.build(**inputs)
        except Exception as exc:
            log.exception("%s/%s transform failed", dashboard.slug, name)
            raise QueryError(f"transform failed: {type(exc).__name__}: {exc}") from exc
        if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
            raise QueryError(f"transform returned {type(rows).__name__}, not a list of dicts")
        return [normalise_rows(rows)]

    def enqueue(self, slug: str, datasets: list[str] | None = None, reason: str = "manual") -> bool:
        """Queue datasets (default: all) of a dashboard; False if they were all queued already."""
        names = set(datasets or self.dashboards[slug].datasets)
        if reason == SCHEDULE:
            self._scheduled.setdefault(slug, set()).update(names)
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
        started = time.monotonic()
        attempted_at = now_utc().isoformat()
        try:
            # A streamed query writes each batch as it arrives; an error mid-stream leaves the last good rows.
            meta = self.store.replace(
                dashboard.slug,
                name,
                self.batches(dashboard, name),
                attempted_at=attempted_at,
                source_hash=dataset.source_hash,
                started=started,
                required_columns=self.required_columns.get((dashboard.slug, name), frozenset()),
            )
        except (QueryError, StoreError) as exc:
            log.error("%s/%s failed: %s", dashboard.slug, name, exc)
            # Keep serving the last good rows, flagged with the error.
            self.store.record_failure(dashboard.slug, name, attempted_at=attempted_at, error=str(exc))
            return
        log.info("%s/%s: %d rows in %d ms", dashboard.slug, name, meta.row_count, meta.duration_ms)

    async def worker(self) -> None:
        while True:
            slug = await self._queue.get()
            dashboard = self.dashboards[slug]
            # A refreshed input makes every transform that reads it run again, after it.
            names = dashboard.downstream(self._pending.pop(slug, set()))
            scheduled = dashboard.downstream(self._scheduled.pop(slug, set()))
            ran: set[str] = set()
            try:
                for name in dashboard.datasets:
                    if name in names:
                        self.running = (slug, name)
                        await self._in_thread(self.run_dataset, dashboard, name)
                        ran.add(name)
                self.running = None
                if self.engine is not None and ran:
                    await self._in_thread(self.engine.evaluate_affected, dashboard, ran, scheduled & ran)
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
                self.enqueue(slug, due, reason=SCHEDULE)

    def startup(self, at: datetime) -> None:
        """Queue every dataset that is outdated at start-up."""
        for slug, dashboard in self.dashboards.items():
            stale = self.outdated(dashboard, at)
            if stale:
                self.enqueue(slug, stale, reason="startup")

    async def first_evaluations(self) -> None:
        """Once the queue is empty (the start-up refresh has run), evaluate the alerts that have never been
        evaluated, on their inputs' stored rows: an alert whose inputs were fresh at start-up is not left waiting
        for their next scheduled refresh."""
        await self._queue.join()
        if self.engine is not None:
            await self._in_thread(self.engine.evaluate_unevaluated)
        self.first_evaluations_done = True

    async def scheduler(self, tick_seconds: float = 30) -> None:
        """Runs each dataset on its cron, from now on, and ticks the alert engine."""
        self.schedule(now_utc())
        while True:
            await asyncio.sleep(tick_seconds)
            self.schedule(now_utc())
            if self.engine is not None:
                try:
                    await self._in_thread(self.engine.tick)
                except Exception:
                    log.exception("alert tick failed")

    def next_run(self, slug: str, name: str | None = None) -> datetime | None:
        """The next scheduled run of one dataset, or the earliest among the dashboard's."""
        if name is not None:
            return self._next.get((slug, name))
        runs = [t for (s, _), t in self._next.items() if s == slug]
        return min(runs) if runs else None
