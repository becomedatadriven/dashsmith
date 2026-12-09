import json
import logging
from datetime import UTC, datetime

from dashsmith.refresher import Refresher, now_utc
from dashsmith.stores.jsonimport import import_json_cache
from tests.conftest import FakeSource, load_root, make_stores, write_dashboard
from tests.test_app import make_client


def legacy(cache, slug, name, entry):
    (cache / slug).mkdir(parents=True, exist_ok=True)
    (cache / slug / f"{name}.json").write_text(json.dumps(entry, separators=(",", ":")))


ENTRY = {
    "rows": [{"x": 1, "d": "2026-01-02"}],
    "refreshed_at": "2026-12-08T06:00:00+00:00",
    "attempted_at": "2026-12-08T06:00:00+00:00",
    "duration_ms": 42,
    "source_hash": "abc",
    "error": None,
}


def test_imports_rows_and_metadata_then_moves_the_file(tmp_path):
    write_dashboard(tmp_path / "dashboards")
    legacy(tmp_path / "cache", "demo", "rows", ENTRY)
    stores = make_stores(tmp_path)
    assert import_json_cache(tmp_path / "cache", stores, load_root(tmp_path / "dashboards")) == ["demo/rows"]
    assert stores.read("demo", "rows") == ENTRY
    assert not (tmp_path / "cache" / "demo" / "rows.json").exists()
    assert (tmp_path / "cache" / "_imported" / "demo" / "rows.json").exists()


def test_imported_dataset_is_not_outdated(tmp_path):
    write_dashboard(tmp_path / "dashboards")
    dashboards = load_root(tmp_path / "dashboards")
    entry = {**ENTRY, "source_hash": dashboards["demo"].datasets["rows"].source_hash}
    legacy(tmp_path / "cache", "demo", "rows", entry)
    stores = make_stores(tmp_path)
    import_json_cache(tmp_path / "cache", stores, dashboards)
    refresher = Refresher(dashboards, stores, {"warehouse": FakeSource()})
    assert refresher.outdated(dashboards["demo"], datetime(2026, 12, 8, 12, tzinfo=UTC)) == []


def test_error_entry_without_rows_imports_as_not_loaded(tmp_path):
    write_dashboard(tmp_path / "dashboards")
    legacy(
        tmp_path / "cache", "demo", "rows", {"error": "boom", "attempted_at": ENTRY["attempted_at"], "source_hash": "h"}
    )
    stores = make_stores(tmp_path)
    assert import_json_cache(tmp_path / "cache", stores, load_root(tmp_path / "dashboards")) == ["demo/rows"]
    meta = stores.meta("demo", "rows")
    assert meta.loaded is False and meta.error == "boom"
    assert stores.rows("demo", "rows") is None


def test_store_with_data_wins_and_the_file_stays(tmp_path):
    write_dashboard(tmp_path / "dashboards")
    dashboards = load_root(tmp_path / "dashboards")
    stores = make_stores(tmp_path)
    stores.write("demo", "rows", {**ENTRY, "rows": [{"x": 9}]})
    legacy(tmp_path / "cache", "demo", "rows", ENTRY)
    assert import_json_cache(tmp_path / "cache", stores, dashboards) == []
    assert stores.rows("demo", "rows") == [{"x": 9}]
    assert (tmp_path / "cache" / "demo" / "rows.json").exists()


def test_unreadable_file_is_logged_and_left_in_place(tmp_path, caplog):
    write_dashboard(tmp_path / "dashboards")
    path = tmp_path / "cache" / "demo" / "rows.json"
    path.parent.mkdir(parents=True)
    path.write_text("{not json")
    stores = make_stores(tmp_path)
    with caplog.at_level(logging.WARNING):
        assert import_json_cache(tmp_path / "cache", stores, load_root(tmp_path / "dashboards")) == []
    assert path.exists() and stores.meta("demo", "rows") is None
    assert "could not import" in caplog.text


def test_rows_that_are_not_objects_are_left_in_place(tmp_path, caplog):
    write_dashboard(tmp_path / "dashboards")
    legacy(tmp_path / "cache", "demo", "rows", {**ENTRY, "rows": [1, 2]})
    stores = make_stores(tmp_path)
    with caplog.at_level(logging.WARNING):
        assert import_json_cache(tmp_path / "cache", stores, load_root(tmp_path / "dashboards")) == []
    assert (tmp_path / "cache" / "demo" / "rows.json").exists() and stores.meta("demo", "rows") is None
    assert "could not import" in caplog.text


def test_alert_state_and_unknown_datasets_are_left_alone(tmp_path):
    write_dashboard(tmp_path / "dashboards")
    legacy(tmp_path / "cache", "_alerts/demo", "x", {"state": "firing"})
    legacy(tmp_path / "cache", "demo", "gone", ENTRY)
    stores = make_stores(tmp_path)
    assert import_json_cache(tmp_path / "cache", stores, load_root(tmp_path / "dashboards")) == []
    assert (tmp_path / "cache" / "_alerts" / "demo" / "x.json").exists()
    assert (tmp_path / "cache" / "demo" / "gone.json").exists()


def test_app_serves_imported_rows_before_any_refresh(tmp_path):
    write_dashboard(tmp_path / "dashboards", queries={"rows": "SELECT 1 AS x"})
    entry = {
        **ENTRY,
        "source_hash": load_root(tmp_path / "dashboards")["demo"].datasets["rows"].source_hash,
        "attempted_at": now_utc().isoformat(),
        "refreshed_at": now_utc().isoformat(),
    }
    legacy(tmp_path / "cache", "demo", "rows", entry)
    fake = FakeSource()
    with make_client(tmp_path, fake) as c:
        body = c.get("/api/dashboards/demo/datasets/rows").json()
    assert body["rows"] == ENTRY["rows"] and fake.calls == []


def test_a_file_nested_too_deep_to_parse_stays_and_the_rest_import(tmp_path, caplog):
    write_dashboard(tmp_path / "dashboards", queries={"rows": "SELECT 1", "deep": "SELECT 2"})
    legacy(tmp_path / "cache", "demo", "rows", ENTRY)
    (tmp_path / "cache" / "demo" / "deep.json").write_text("[" * 200_000 + "]" * 200_000)
    stores = make_stores(tmp_path)
    with caplog.at_level(logging.WARNING, logger="dashsmith.stores"):
        imported = import_json_cache(tmp_path / "cache", stores, load_root(tmp_path / "dashboards"))
    assert imported == ["demo/rows"]
    assert (tmp_path / "cache" / "demo" / "deep.json").exists()
    assert "could not import" in caplog.text and "deep.json" in caplog.text
