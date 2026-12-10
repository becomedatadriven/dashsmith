"""Documents live in a DuckDB file of their own, never in a dataset store that views can read."""

import threading
from pathlib import Path

import pytest

from dashsmith.config import Settings
from dashsmith.docs import DocStore


@pytest.fixture
def docs(tmp_path):
    store = DocStore(tmp_path / "docs.duckdb")
    yield store
    store.close()


def test_round_trip_and_upsert(docs):
    docs.put("conversation", "a1", {"messages": [{"role": "user", "text": "hi"}]})
    assert docs.get("conversation", "a1") == {"messages": [{"role": "user", "text": "hi"}]}
    docs.put("conversation", "a1", {"messages": []})
    assert docs.get("conversation", "a1") == {"messages": []}


def test_missing_and_other_kind(docs):
    docs.put("conversation", "a1", {})
    assert docs.get("conversation", "missing") is None
    assert docs.get("other", "a1") is None


def test_any_json_and_any_key(docs):
    body = {"text": 'café ☃ "q" \\', "n": [1, 2.5, None, True]}
    docs.put("k", 'it\'s/a "key"', body)
    assert docs.get("k", 'it\'s/a "key"') == body


def test_prefix_is_literal(docs):
    for key in ("a_b", "axb", "a%", "ab"):
        docs.put("k", key, {})
    assert [key for key, _ in docs.list("k", "a_")] == ["a_b"]
    assert [key for key, _ in docs.list("k", "a%")] == ["a%"]


def test_list_is_newest_first_by_order_of_writes(docs):
    docs.put("k", "x/2", {})
    docs.put("k", "x/1", {})
    docs.put("k", "y/1", {})
    docs.put("other", "x/3", {})
    assert [key for key, _ in docs.list("k", "x/")] == ["x/1", "x/2"]
    assert [key for key, _ in docs.list("k")] == ["y/1", "x/1", "x/2"]
    docs.put("k", "x/2", {"again": True})
    assert [key for key, _ in docs.list("k", "x/")] == ["x/2", "x/1"]
    assert docs.list("k", "z") == []


def test_updated_at_is_utc_iso_with_microseconds(docs):
    docs.put("k", "a", {})
    ((_, stamp),) = docs.list("k")
    assert stamp.endswith("+00:00") and len(stamp) == len("2026-12-10T12:00:00.123456+00:00")


def test_delete(docs):
    docs.put("k", "a", {})
    docs.put("k", "b", {})
    docs.delete("k", "a")
    docs.delete("k", "missing")
    assert docs.get("k", "a") is None
    assert [key for key, _ in docs.list("k")] == ["b"]


def test_survives_reopen_and_creates_missing_folders(tmp_path):
    path = tmp_path / "deep" / "docs.duckdb"
    first = DocStore(path)
    first.put("k", "a", {"x": 1})
    first.close()
    second = DocStore(path)
    try:
        assert second.get("k", "a") == {"x": 1}
    finally:
        second.close()


def test_concurrent_puts_from_threads(docs):
    def write(n: int) -> None:
        for i in range(20):
            docs.put("k", f"t{n}/{i}", {"n": n, "i": i})

    threads = [threading.Thread(target=write, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(docs.list("k")) == 160
    assert docs.get("k", "t3/7") == {"n": 3, "i": 7}


def test_for_settings_uses_the_cache_folder(tmp_path):
    settings = Settings(root=tmp_path, dashboards_dir=tmp_path / "d", cache_dir=tmp_path / "cache")
    store = DocStore.for_settings(settings)
    try:
        assert store.path == tmp_path / "cache" / "dashsmith-docs.duckdb"
        assert isinstance(store.path, Path) and store.path.exists()
    finally:
        store.close()
