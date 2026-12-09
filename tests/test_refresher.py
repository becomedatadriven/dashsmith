import asyncio
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from dashsmith.refresher import Refresher
from dashsmith.sources import QueryError
from tests.conftest import FakeSource, load_root, make_stores, write_dashboard


def make(tmp_path, fake, **kw):
    write_dashboard(tmp_path / "dashboards", queries={"a": "SELECT 1", "b": "SELECT 2"}, **kw)
    dashboards = load_root(tmp_path / "dashboards")
    return Refresher(dashboards, make_stores(tmp_path), {"warehouse": fake}), dashboards["demo"]


def test_run_stores_rows(tmp_path):
    fake = FakeSource({"SELECT 1": [{"x": 1}, {"x": 2}]})
    r, d = make(tmp_path, fake)
    r.run_dataset(d, "a")
    entry = r.store.read("demo", "a")
    assert entry["rows"] == [{"x": 1}, {"x": 2}]
    assert entry["error"] is None
    assert entry["source_hash"] == d.datasets["a"].source_hash
    assert fake.calls[0][1] == "demo/a"


def test_failure_keeps_last_good_rows(tmp_path):
    fake = FakeSource({"SELECT 1": [{"x": 1}]})
    r, d = make(tmp_path, fake)
    r.run_dataset(d, "a")
    fake.results["SELECT 1"] = QueryError("Code: 241. MEMORY_LIMIT_EXCEEDED")
    r.run_dataset(d, "a")
    entry = r.store.read("demo", "a")
    assert entry["rows"] == [{"x": 1}]
    assert "MEMORY_LIMIT_EXCEEDED" in entry["error"]


def test_rows_are_stored_as_json_values(tmp_path):
    fake = FakeSource({"SELECT 1": [{"day": date(2026, 1, 2), "amount": Decimal("1.50"), "pair": (1, 2)}]})
    r, d = make(tmp_path, fake)
    r.run_dataset(d, "a")
    assert r.store.rows("demo", "a") == [{"day": "2026-01-02", "amount": "1.50", "pair": [1, 2]}]
    types = {c.name: c.type for c in r.store.meta("demo", "a").columns}
    assert types == {"day": "date", "amount": "string", "pair": "json"}


def test_rows_the_store_refuses_fail_the_refresh_and_keep_last_good_rows(tmp_path):
    fake = FakeSource({"SELECT 1": [{"x": 1}]})
    r, d = make(tmp_path, fake)
    r.run_dataset(d, "a")
    version = r.store.meta("demo", "a").version
    fake.results["SELECT 1"] = [{"x": 1, "X": 2}]
    r.run_dataset(d, "a")
    meta = r.store.meta("demo", "a")
    assert "differ only in case" in meta.error
    assert meta.version == version
    assert r.store.rows("demo", "a") == [{"x": 1}]


def test_outdated_after_sql_change_or_missed_schedule(tmp_path):
    r, d = make(tmp_path, FakeSource())
    now = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
    assert r.outdated(d, now) == ["a", "b"]
    for name in ("a", "b"):
        r.run_dataset(d, name)
    assert r.outdated(d, datetime.now(UTC)) == []

    entry = r.store.read("demo", "a")
    r.store.write("demo", "a", {**entry, "source_hash": "other"})
    assert r.outdated(d, datetime.now(UTC)) == ["a"]

    # The 06:00 run of tomorrow has not happened for b.
    assert "b" in r.outdated(d, datetime.now(UTC) + timedelta(days=2))


def test_worker_runs_queue_and_dedupes(tmp_path):
    fake = FakeSource()
    r, _ = make(tmp_path, fake)

    async def go():
        worker = asyncio.create_task(r.worker())
        assert r.enqueue("demo") is True
        assert r.enqueue("demo") is False
        await r._queue.join()
        worker.cancel()

    asyncio.run(go())
    assert [c[1] for c in fake.calls] == ["demo/a", "demo/b"]
    assert r.queued == set()


def test_a_failed_store_write_is_recorded_and_the_next_dataset_still_runs(tmp_path):
    # A lone surrogate cannot be encoded as UTF-8, so the store's write fails.
    fake = FakeSource({"SELECT 1": [{"x": "a\ud800b"}], "SELECT 2": [{"y": 1}]})
    r, _ = make(tmp_path, fake)

    async def go():
        worker = asyncio.create_task(r.worker())
        r.enqueue("demo")
        await r._queue.join()
        worker.cancel()

    asyncio.run(go())
    failed = r.store.meta("demo", "a")
    assert failed is not None and failed.error and not failed.loaded
    assert r.store.rows("demo", "b") == [{"y": 1}]


def test_schedule_queues_only_due_datasets(tmp_path):
    folder = tmp_path / "dashboards"
    write_dashboard(folder, queries={"daily": "SELECT 1", "monthly": "SELECT 2"})
    (folder / "demo" / "dashboard.yml").write_text(
        "title: x\nowner: y\nrefresh: '15 8 * * *'\ndatasets:\n  monthly:\n    refresh: '0 9 2 * *'\n"
    )
    r = Refresher(load_root(folder), make_stores(tmp_path), {"warehouse": FakeSource()})
    r.schedule(datetime(2026, 12, 3, 7, 0, tzinfo=UTC))
    assert r.queued == set()
    r.schedule(datetime(2026, 12, 3, 8, 16, tzinfo=UTC))
    assert r._pending == {"demo": {"daily"}}
    assert r.next_run("demo", "monthly") == datetime(2027, 1, 2, 9, 0, tzinfo=UTC)
    assert r.next_run("demo") == datetime(2026, 12, 4, 8, 15, tzinfo=UTC)


def test_enqueue_merges_into_pending_run(tmp_path):
    r, _ = make(tmp_path, FakeSource())

    async def go():
        assert r.enqueue("demo", ["a"]) is True
        assert r.enqueue("demo", ["a"]) is False
        assert r.enqueue("demo", ["b"]) is True
        assert r._queue.qsize() == 1

    asyncio.run(go())
    assert r._pending == {"demo": {"a", "b"}}


def test_cron_in_a_time_zone_follows_daylight_saving(tmp_path):
    folder = tmp_path / "dashboards"
    write_dashboard(folder, refresh="0 5,12 * * *", timezone="America/Los_Angeles")
    r = Refresher(load_root(folder), make_stores(tmp_path), {"warehouse": FakeSource()})
    # Winter (PST, UTC-8): 05:00 and 12:00 in Los Angeles are 13:00 and 20:00 UTC.
    r.schedule(datetime(2026, 12, 4, 12, 0, tzinfo=UTC))
    assert r.next_run("demo") == datetime(2026, 12, 4, 13, 0, tzinfo=UTC)
    r.schedule(datetime(2026, 12, 4, 13, 1, tzinfo=UTC))
    assert r._pending == {"demo": {"rows"}}
    assert r.next_run("demo") == datetime(2026, 12, 4, 20, 0, tzinfo=UTC)
    # Summer (PDT, UTC-7): 12:00 and 19:00 UTC.
    r2 = Refresher(load_root(folder), make_stores(tmp_path / "second"), {"warehouse": FakeSource()})
    r2.schedule(datetime(2027, 7, 1, 11, 0, tzinfo=UTC))
    assert r2.next_run("demo") == datetime(2027, 7, 1, 12, 0, tzinfo=UTC)


def test_previous_fire_in_a_time_zone():
    from dashsmith.refresher import previous_fire

    at = datetime(2026, 12, 4, 15, 0, tzinfo=UTC)  # 07:00 in Los Angeles
    assert previous_fire("0 5,12 * * *", at, "America/Los_Angeles") == datetime(2026, 12, 4, 13, 0, tzinfo=UTC)
    assert previous_fire("0 5,12 * * *", at) == datetime(2026, 12, 4, 12, 0, tzinfo=UTC)
