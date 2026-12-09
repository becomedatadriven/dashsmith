import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import UUID

import pytest

from dashsmith.stores.base import StoreError, table_name
from dashsmith.stores.duckdb import DuckDBStore
from dashsmith.stores.values import column_type, normalise_rows, to_json, widen

ROWS = [
    {
        "i": 1,
        "big": 2**62,
        "huge": 2**70,
        "f": 0.1,
        "s": "é ✓",
        "e": "",
        "b": True,
        "n": None,
        "d": "2026-01-02",
        "ts": "2026-01-02 03:04:05",
        "nested": [1, {"a": [2, None]}],
        "obj": {"z": 1, "a": 2},
    },
    {
        "i": -5,
        "big": -(2**63),
        "huge": 3,
        "f": 1e300,
        "s": "x",
        "e": "",
        "b": False,
        "n": None,
        "d": None,
        "ts": "2026-01-03T00:00:00+00:00",
        "nested": [],
        "obj": {},
    },
]


def roundtrip(*batches):
    store = DuckDBStore.open(None)
    store.replace("demo", "t", list(batches), attempted_at="2026-12-09T00:00:00+00:00", source_hash="h", started=0.0)
    return store.rows("demo", "t")


def types_of(meta):
    return {c.name: c.type for c in meta.columns}


def test_values_read_back_as_written():
    assert json.dumps(roundtrip(ROWS)) == json.dumps(ROWS)


def test_iso_date_column_is_a_date_and_reads_back_as_the_same_string():
    store = DuckDBStore.open(None)
    meta = store.replace("demo", "t", [ROWS], attempted_at="x", source_hash="h", started=0.0)
    assert types_of(meta)["d"] == "date"
    assert types_of(meta)["ts"] == "string"


def test_date_column_needs_every_value_to_be_a_date_in_range():
    store = DuckDBStore.open(None)
    rows = [
        {"bad": "2026-02-30", "old": "1800-01-01", "late": "2300-01-01", "ok": "1900-01-01"},
        {"bad": "2026-02-28", "old": "2026-01-01", "late": "2299-12-31", "ok": "2299-12-31"},
    ]
    meta = store.replace("demo", "t", [rows], attempted_at="x", source_hash="h", started=0.0)
    assert types_of(meta) == {"bad": "string", "old": "string", "late": "string", "ok": "date"}
    assert store.rows("demo", "t") == rows


def test_transform_values_read_back_as_a_json_file_held_them():
    rows = [{"day": date(2026, 1, 2), "at": datetime(2026, 1, 2, 3, 4, 5), "amount": Decimal("1.5"), "t": (1, 2)}]
    assert roundtrip(normalise_rows(rows)) == [
        {"day": "2026-01-02", "at": "2026-01-02 03:04:05", "amount": "1.5", "t": [1, 2]}
    ]


def test_mixed_int_and_float_column_reads_back_as_equal_floats():
    assert roundtrip([{"x": 1}, {"x": 2.5}]) == [{"x": 1.0}, {"x": 2.5}]


def test_mixed_scalar_types_keep_each_value():
    assert roundtrip([{"x": 1}, {"x": "a"}, {"x": True}, {"x": [1]}]) == [{"x": 1}, {"x": "a"}, {"x": True}, {"x": [1]}]


def test_missing_key_reads_back_as_null():
    assert roundtrip([{"a": 1}, {"b": 2}]) == [{"a": 1, "b": None}, {"a": None, "b": 2}]


def test_odd_column_names_are_quoted():
    rows = [{"count()": 1, 'a "quoted" name': 2, "with space": 3, "select": 4}]
    assert roundtrip(rows) == rows


def test_keys_equal_apart_from_case_fail():
    with pytest.raises(StoreError, match="'Route' and 'route'"):
        roundtrip([{"Route": 1, "route": 2}])


def test_keys_equal_apart_from_case_fail_across_batches():
    with pytest.raises(StoreError, match="'Route' and 'route'"):
        roundtrip([{"Route": 1}], [{"route": 2}])


def test_type_widens_across_batches():
    store = DuckDBStore.open(None)
    meta = store.replace(
        "demo", "t", [[{"x": 1}], [{"x": 2.5}], [{"x": "a"}]], attempted_at="x", source_hash="h", started=0.0
    )
    assert types_of(meta) == {"x": "json"}
    rows = store.rows("demo", "t")
    assert rows == [{"x": 1.0}, {"x": 2.5}, {"x": "a"}]
    assert isinstance(rows[0]["x"], float)


def test_date_column_widens_to_string():
    assert roundtrip([{"d": "2026-01-02"}], [{"d": "n/a"}]) == [{"d": "2026-01-02"}, {"d": "n/a"}]


def test_all_null_column_takes_the_first_non_null_type():
    store = DuckDBStore.open(None)
    meta = store.replace("demo", "t", [[{"x": None}], [{"x": 1}]], attempted_at="x", source_hash="h", started=0.0)
    assert types_of(meta) == {"x": "int"}
    assert store.rows("demo", "t") == [{"x": None}, {"x": 1}]
    assert roundtrip([{"x": None}, {"x": 1}]) == [{"x": None}, {"x": 1}]


def test_all_null_column_reads_back_null():
    store = DuckDBStore.open(None)
    meta = store.replace("demo", "t", [[{"x": None}]], attempted_at="x", source_hash="h", started=0.0)
    assert types_of(meta) == {"x": "string"}
    assert store.rows("demo", "t") == [{"x": None}]


def test_new_keys_in_a_later_batch_add_columns():
    assert roundtrip([{"a": 1}], [{"a": 2, "b": "x"}]) == [{"a": 1, "b": None}, {"a": 2, "b": "x"}]


def test_rows_without_keys_keep_their_count():
    assert roundtrip([{}], [{"a": 1}]) == [{"a": None}, {"a": 1}]
    assert roundtrip([{}, {}]) == [{}, {}]


def test_empty_result_has_no_table():
    store = DuckDBStore.open(None)
    meta = store.replace("demo", "t", [[]], attempted_at="x", source_hash="h", started=0.0)
    assert meta.row_count == 0
    assert meta.columns == ()
    assert store.rows("demo", "t") == []
    tables = [r[0] for r in store.connection().execute("SELECT table_name FROM duckdb_tables()").fetchall()]
    assert tables == ["_dashsmith_datasets"]


def test_column_type_and_widen():
    assert column_type(None) is None
    assert column_type(True) == "bool"
    assert column_type(2**63 - 1) == "int"
    assert column_type(2**63) == "json"
    assert column_type(-(2**63) - 1) == "json"
    assert column_type(1.5) == "float"
    assert column_type("2026-01-02") == "date"
    assert column_type("20260102") == "string"
    assert column_type({"a": 1}) == "json"
    assert widen(None, "int") == "int"
    assert widen("int", "float") == "float"
    assert widen("date", "string") == "string"
    assert widen("bool", "int") == "json"
    assert widen("string", "string") == "string"


def test_short_table_names_and_long_ones_fit_63_bytes_with_staging():
    assert table_name("demo", "by_state") == "demo__by_state"
    for slug, dataset in [("s" * 40, "d" * 40), ("é" * 30, "ü" * 30), ("a" * 26, "b" * 26)]:
        name = table_name(slug, dataset)
        assert len(f"{name}__staging".encode()) <= 63
        name.encode().decode()
    assert table_name("s" * 40, "d" * 40) != table_name("s" * 40, "d" * 41)


def test_postgres_values_as_json():
    when = datetime(2026, 12, 3, 16, 0, tzinfo=UTC)
    assert to_json(Decimal("12.50")) == 12.5
    assert to_json(Decimal("NaN")) is None
    assert to_json(float("inf")) is None
    assert to_json(when) == "2026-12-03T16:00:00+00:00"
    assert to_json(date(2026, 12, 3)) == "2026-12-03"
    assert to_json(timedelta(minutes=2)) == 120.0
    assert to_json([Decimal("1"), None, [date(2026, 1, 1)]]) == [1.0, None, ["2026-01-01"]]
    assert to_json({"a": Decimal("2")}) == {"a": 2.0}
    assert to_json(UUID(int=1)) == "00000000-0000-0000-0000-000000000001"
    assert to_json(b"\x01\xff") == "01ff"


def test_a_column_named_rowid_keeps_row_order():
    rows = [{"rowid": 3, "v": "a"}, {"rowid": 1, "v": "b"}, {"rowid": 2, "v": "c"}]
    assert roundtrip(rows) == rows


def test_a_column_named_like_the_row_ordinal_fails():
    with pytest.raises(StoreError, match="_dashsmith_row"):
        roundtrip([{"_Dashsmith_Row": 1}])
