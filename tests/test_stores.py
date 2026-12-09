from importlib.metadata import EntryPoint

import pytest

from dashsmith import stores
from dashsmith.config import Settings
from dashsmith.stores import StoreConfigError, Stores, available, build_stores, effective_stores
from dashsmith.stores.duckdb import DuckDBStore
from tests.conftest import load_root, write_dashboard


def test_default_store_is_duckdb_in_cache_dir(tmp_path):
    p = tmp_path
    assert effective_stores(Settings(root=p, cache_dir=p / ".c")) == (
        {"local": {"type": "duckdb", "path": str(p / ".c" / "dashsmith.duckdb")}},
        "local",
    )


def test_configured_stores_and_default_are_kept(tmp_path):
    configured = {"a": {"type": "duckdb", "path": "a.duckdb"}, "b": {"type": "duckdb"}}
    settings = Settings(root=tmp_path, stores=configured, default_store="b")
    assert effective_stores(settings) == (configured, "b")


def test_unknown_store_type_names_the_installed_ones(tmp_path):
    with pytest.raises(StoreConfigError, match="unknown type 'snowflake'") as info:
        build_stores({"wh": {"type": "snowflake"}}, root=tmp_path, cache_dir=tmp_path / ".c")
    assert "dashsmith.stores" in str(info.value)
    assert "duckdb" in str(info.value)


class MemoStore(DuckDBStore):
    """An in-memory DuckDB store, registered by a plugin."""

    type = "memo"

    @classmethod
    def from_config(cls, name, options, *, root, cache_dir):
        return cls.open(None, name=name)


def fake_entry_point(monkeypatch, cls):
    ep = EntryPoint("memo", "x:y", stores.ENTRY_POINT_GROUP)
    monkeypatch.setattr(EntryPoint, "load", lambda self: cls)
    monkeypatch.setattr(stores, "entry_points", lambda group: [ep])


def test_plugin_store_from_entry_point(monkeypatch, tmp_path):
    fake_entry_point(monkeypatch, MemoStore)
    assert "memo" in available()
    built = build_stores({"m": {"type": "memo"}}, root=tmp_path, cache_dir=tmp_path / ".c")
    assert isinstance(built["m"], MemoStore) and built["m"].name == "m"
    built["m"].close()


def test_entry_point_that_is_not_a_store_fails(monkeypatch):
    class NotAStore:
        pass

    fake_entry_point(monkeypatch, NotAStore)
    with pytest.raises(StoreConfigError, match="is not a dashsmith Store subclass"):
        available()


def test_stores_route_each_dataset_to_its_store(tmp_path):
    write_dashboard(tmp_path, queries={"a": "SELECT 1", "b": "SELECT 2"}, datasets={"b": {"store": "other"}})
    dashboards = load_root(tmp_path)
    local, other = DuckDBStore.open(None, name="local"), DuckDBStore.open(None, name="other")
    routed = Stores.for_dashboards({"local": local, "other": other}, dashboards, "local")
    assert routed.of("demo", "a") is local
    assert routed.of("demo", "b") is other
    routed.write("demo", "b", {"rows": [{"x": 1}], "attempted_at": "2026-01-01T00:00:00+00:00", "source_hash": "h"})
    assert other.rows("demo", "b") == [{"x": 1}]
    assert local.meta("demo", "b") is None
    assert routed.read("demo", "b")["rows"] == [{"x": 1}]
    assert routed.meta("demo", "b").row_count == 1
    routed.close()


def test_a_dataset_no_dashboard_places_is_on_the_default_store():
    store = DuckDBStore.open(None)
    routed = Stores.single(store)
    assert routed.of("any", "thing") is store
    routed.close()
