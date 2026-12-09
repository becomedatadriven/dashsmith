import subprocess
import sys
import threading
import time

import duckdb
import pytest

from dashsmith.sources import QueryError
from dashsmith.stores.base import DatasetMeta, StoreError
from dashsmith.stores.duckdb import DuckDBStore


def test_meta_and_version_bump_on_each_replace(tmp_path):
    store = DuckDBStore.open(tmp_path / "s.duckdb")
    m1 = store.replace("demo", "a", [[{"x": 1}]], attempted_at="t1", source_hash="h", started=time.monotonic())
    m2 = store.replace("demo", "a", [[{"x": 2}]], attempted_at="t2", source_hash="h", started=time.monotonic())
    assert (m1.version, m2.version) == (1, 2)
    assert store.meta("demo", "a").refreshed_at == "t2" and store.meta("demo", "a").row_count == 1
    assert store.meta("demo", "a") == m2


def test_replace_measures_duration_from_started(tmp_path):
    store = DuckDBStore.open(tmp_path / "s.duckdb")
    meta = store.replace("demo", "a", [[{"x": 1}]], attempted_at="t", source_hash="h", started=time.monotonic() - 2)
    assert 2000 <= meta.duration_ms < 10_000
    assert (meta.source_hash, meta.error, meta.attempted_at) == ("h", None, "t")


def test_unknown_dataset_has_no_meta_and_no_rows(tmp_path):
    store = DuckDBStore.open(tmp_path / "s.duckdb")
    assert store.meta("demo", "a") is None
    assert store.rows("demo", "a") is None
    assert store.read("demo", "a") is None


def test_reader_sees_previous_rows_until_the_swap(tmp_path):
    store = DuckDBStore.open(tmp_path / "s.duckdb")
    store.replace("demo", "a", [[{"x": 1}]], attempted_at="t1", source_hash="h", started=0.0)
    first_written, release = threading.Event(), threading.Event()

    def batches():
        yield [{"x": 2}]
        first_written.set()
        release.wait(5)
        yield [{"x": 3}]

    writer = threading.Thread(
        target=store.replace,
        args=("demo", "a", batches()),
        kwargs=dict(attempted_at="t2", source_hash="h", started=0.0),
    )
    writer.start()
    assert first_written.wait(5)
    assert store.rows("demo", "a") == [{"x": 1}]
    release.set()
    writer.join(5)
    assert store.rows("demo", "a") == [{"x": 2}, {"x": 3}]


def test_failed_replace_keeps_previous_rows_and_drops_staging(tmp_path):
    store = DuckDBStore.open(tmp_path / "s.duckdb")
    store.replace("demo", "a", [[{"x": 1}]], attempted_at="t1", source_hash="h", started=0.0)

    def batches():
        yield [{"x": 2}]
        raise QueryError("Code: 241. MEMORY_LIMIT_EXCEEDED")

    with pytest.raises(QueryError):
        store.replace("demo", "a", batches(), attempted_at="t2", source_hash="h", started=0.0)
    assert store.rows("demo", "a") == [{"x": 1}] and store.meta("demo", "a").version == 1
    tables = [r[0] for r in store.connection().execute("SELECT table_name FROM duckdb_tables()").fetchall()]
    assert not any(t.endswith("__staging") for t in tables)


def test_missing_required_column_fails_before_the_swap(tmp_path):
    store = DuckDBStore.open(tmp_path / "s.duckdb")
    with pytest.raises(StoreError, match="has no column 'route'"):
        store.replace(
            "demo",
            "a",
            [[{"x": 1}]],
            attempted_at="t",
            source_hash="h",
            started=0.0,
            required_columns=frozenset({"route"}),
        )
    assert store.meta("demo", "a") is None


def test_required_columns_are_not_checked_on_an_empty_result(tmp_path):
    store = DuckDBStore.open(tmp_path / "s.duckdb")
    meta = store.replace(
        "demo", "a", [[]], attempted_at="t", source_hash="h", started=0.0, required_columns=frozenset({"route"})
    )
    assert (meta.row_count, meta.columns) == (0, ())


@pytest.mark.parametrize(
    "sql",
    [
        "ATTACH 'other.duckdb' AS o",
        "COPY (SELECT 1) TO 'out.csv'",
        "SELECT * FROM read_csv('/etc/hosts')",
        "SET enable_external_access = true",
        "INSTALL httpfs",
    ],
)
def test_connection_is_hardened(tmp_path, sql):
    store = DuckDBStore.open(tmp_path / "s.duckdb")
    with pytest.raises(duckdb.Error):
        store.connection().execute(sql)


def test_second_process_gets_a_clear_error(tmp_path):
    path = tmp_path / "s.duckdb"
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import duckdb, sys, time; db = duckdb.connect(sys.argv[1]); print('ready', flush=True); time.sleep(30)",
            str(path),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout.readline().strip() == "ready"
        with pytest.raises(StoreError, match="is in use by another dashsmith process"):
            DuckDBStore.open(path)
    finally:
        holder.kill()
        holder.wait()


def test_failure_keeps_rows_and_records_error(tmp_path):
    store = DuckDBStore.open(tmp_path / "s.duckdb")
    store.replace("demo", "a", [[{"x": 1}]], attempted_at="t1", source_hash="h", started=0.0)
    store.record_failure("demo", "a", attempted_at="t2", error="boom")
    entry = store.read("demo", "a")
    assert entry["rows"] == [{"x": 1}]
    assert entry["error"] == "boom"
    assert entry["refreshed_at"] == "t1"
    assert entry["attempted_at"] == "t2"
    assert store.meta("demo", "a").version == 1


def test_failure_without_data_records_an_unloaded_dataset(tmp_path):
    store = DuckDBStore.open(tmp_path / "s.duckdb")
    store.record_failure("demo", "a", attempted_at="t1", error="boom")
    meta = store.meta("demo", "a")
    assert (meta.loaded, meta.error, meta.source_hash, meta.version) == (False, "boom", "", 0)
    assert store.read("demo", "a") == {
        "refreshed_at": None,
        "attempted_at": "t1",
        "duration_ms": None,
        "source_hash": "",
        "error": "boom",
    }


def test_write_and_read_keep_todays_entry_shape(tmp_path):
    store = DuckDBStore.open(tmp_path / "s.duckdb")
    entry = {
        "rows": [{"day": "2026-01-02", "n": 3, "amount": 1.5}, {"day": "2026-01-03", "n": None, "amount": 2.0}],
        "refreshed_at": "2026-12-09T00:00:00+00:00",
        "attempted_at": "2026-12-09T01:00:00+00:00",
        "duration_ms": 12,
        "source_hash": "abc",
        "error": "late",
    }
    store.write("demo", "a", entry)
    assert store.read("demo", "a") == entry
    assert store.meta("demo", "a").version == 1
    store.write("demo", "a", entry)
    assert store.meta("demo", "a").version == 2


def test_meta_entry_round_trips():
    entry = {"refreshed_at": "r", "attempted_at": "a", "duration_ms": 5, "source_hash": "h", "error": None}
    meta = DatasetMeta.from_entry({**entry, "rows": [{"x": 1}]})
    assert meta.entry() == entry
    assert (meta.loaded, meta.row_count) == (True, 1)
    assert DatasetMeta.from_entry(entry).loaded is False


def test_two_opens_of_one_file_share_data(tmp_path):
    first = DuckDBStore.open(tmp_path / "s.duckdb")
    second = DuckDBStore.open(tmp_path / "s.duckdb")
    first.replace("demo", "a", [[{"x": 1}]], attempted_at="t", source_hash="h", started=0.0)
    assert second.rows("demo", "a") == [{"x": 1}]
    assert second.replace("demo", "a", [[{"x": 2}]], attempted_at="t", source_hash="h", started=0.0).version == 2


def test_two_opens_of_one_file_share_the_writer_lock(tmp_path):
    first = DuckDBStore.open(tmp_path / "s.duckdb")
    second = DuckDBStore.open(tmp_path / "s.duckdb")
    started, release = threading.Event(), threading.Event()

    def batches():
        yield [{"x": 1}]
        started.set()
        release.wait(5)

    writer = threading.Thread(
        target=first.replace, args=("demo", "a", batches()), kwargs=dict(attempted_at="t", source_hash="h", started=0.0)
    )
    writer.start()
    assert started.wait(5)
    done = threading.Event()
    other = threading.Thread(
        target=lambda: (second.record_failure("demo", "b", attempted_at="t", error="e"), done.set())
    )
    other.start()
    assert not done.wait(0.3)
    release.set()
    writer.join(5)
    other.join(5)
    assert done.is_set()


def test_data_survives_reopening_the_file(tmp_path):
    path = tmp_path / "s.duckdb"
    store = DuckDBStore.open(path)
    store.replace("demo", "a", [[{"d": "2026-01-02", "j": {"k": [1]}}]], attempted_at="t", source_hash="h", started=0.0)
    store.close()
    again = DuckDBStore.open(path)
    assert again.rows("demo", "a") == [{"d": "2026-01-02", "j": {"k": [1]}}]
    assert again.meta("demo", "a").version == 1


def test_from_config_resolves_the_path_against_the_root(tmp_path):
    store = DuckDBStore.from_config("local", {"path": "data/s.duckdb"}, root=tmp_path, cache_dir=tmp_path / ".cache")
    assert store.path == tmp_path / "data" / "s.duckdb"
    default = DuckDBStore.from_config("local", {}, root=tmp_path, cache_dir=tmp_path / ".cache")
    assert default.path == tmp_path / ".cache" / "dashsmith.duckdb"


def test_a_value_duckdb_cannot_store_is_a_store_error_and_keeps_previous_rows(tmp_path):
    store = DuckDBStore.open(tmp_path / "s.duckdb")
    store.replace("demo", "a", [[{"x": "ok"}]], attempted_at="t1", source_hash="h", started=time.monotonic())
    with pytest.raises(StoreError, match="dataset 'demo/a' could not be stored") as info:
        store.replace("demo", "a", [[{"x": "a\ud800b"}]], attempted_at="t2", source_hash="h", started=time.monotonic())
    assert isinstance(info.value.__cause__, duckdb.Error | UnicodeError)
    assert store.rows("demo", "a") == [{"x": "ok"}]
    assert store.meta("demo", "a").version == 1
    tables = store.connection().execute("SELECT table_name FROM duckdb_tables()").fetchall()
    assert ("demo__a__staging",) not in tables
