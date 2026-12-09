"""How stored values are typed: JSON normalisation, a column's type from its values, widening and decoding."""

from __future__ import annotations

import datetime as dt
import json
import math
import re
from decimal import Decimal
from typing import Any
from uuid import UUID

from dashsmith.stores.base import ROW_ORDINAL, ColumnType, StoreError

INT64_MIN, INT64_MAX = -(2**63), 2**63 - 1
# The range every store can hold as a date (ClickHouse Date32 is the narrowest).
DATE_YEARS = range(1900, 2300)
ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def normalise_rows(rows: list[dict]) -> list[dict]:
    """The rows as a JSON file holds them: dates and times as ISO strings, Decimals as strings, tuples as lists."""
    return json.loads(json.dumps(rows, default=str))


def _is_date(value: str) -> bool:
    if not ISO_DATE.fullmatch(value):
        return False
    try:
        return dt.date.fromisoformat(value).year in DATE_YEARS
    except ValueError:
        return False


def column_type(value: Any) -> ColumnType | None:
    """The narrowest stored type that holds the value exactly; None for null."""
    if value is None:
        return None
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int" if INT64_MIN <= value <= INT64_MAX else "json"
    if isinstance(value, float):
        return "float"
    if isinstance(value, str):
        return "date" if _is_date(value) else "string"
    return "json"


def widen(a: ColumnType | None, b: ColumnType | None) -> ColumnType | None:
    """The narrowest type that holds values of both types: ints and floats are float, dates and strings are string,
    any other mix is json."""
    if a is None or a == b:
        return b
    if b is None:
        return a
    if {a, b} == {"int", "float"}:
        return "float"
    if {a, b} == {"date", "string"}:
        return "string"
    return "json"


def columns_of(batch: list[dict], known: dict[str, ColumnType | None]) -> dict[str, ColumnType | None]:
    """The columns after this batch: the known ones widened by the batch's values, then new keys in the order first
    seen. Two keys equal apart from case raise StoreError, as stores compare column names without case, and so does
    a key equal to the hidden row-ordinal column apart from case."""
    columns = dict(known)
    lower = {name.lower(): name for name in columns}
    for row in batch:
        for key, value in row.items():
            if key not in columns:
                if key.lower() == ROW_ORDINAL:
                    raise StoreError(
                        f"the result has a column {key!r}: dashsmith keeps the name {ROW_ORDINAL!r} for the row order"
                    )
                other = lower.get(key.lower())
                if other is not None:
                    raise StoreError(f"the result has columns {other!r} and {key!r}, which differ only in case")
                lower[key.lower()] = key
                columns[key] = None
            columns[key] = widen(columns[key], column_type(value))
    return columns


def decode(value: Any, type: ColumnType) -> Any:
    """A value read from a stored column of this type, as the JSON value it was written as."""
    if value is None:
        return None
    if type == "date":
        return value.isoformat() if isinstance(value, dt.date) else value
    if type == "json":
        return json.loads(value) if isinstance(value, str) else value
    return value


def to_json(value: Any) -> Any:
    """One cell as a JSON value: numerics as numbers (NaN and infinities as null), times as ISO strings,
    intervals as seconds, arrays and json as lists and objects of the same."""
    if value is None or isinstance(value, bool | int | str):
        return value
    if isinstance(value, float | Decimal):
        number = float(value)
        return number if math.isfinite(number) else None
    if isinstance(value, dt.datetime | dt.date | dt.time):
        return value.isoformat()
    if isinstance(value, dt.timedelta):
        return value.total_seconds()
    if isinstance(value, list | tuple):
        return [to_json(item) for item in value]
    if isinstance(value, dict):
        return {str(key): to_json(item) for key, item in value.items()}
    if isinstance(value, bytes | bytearray | memoryview):
        return bytes(value).hex()
    if isinstance(value, UUID):
        return str(value)
    return str(value)
