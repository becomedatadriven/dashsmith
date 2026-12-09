"""Filter values: parsed from the URL query, checked against the filter's type and allowed options, and defaulted
when a value fails. Nothing a person sends reaches a view's SQL unless it passed here."""

from __future__ import annotations

import calendar
import datetime as dt
import json
import math
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import TYPE_CHECKING, Any

from dashsmith.sql.params import ValueType
from dashsmith.stores.values import INT64_MAX, INT64_MIN, column_type

if TYPE_CHECKING:
    from dashsmith.registry import FilterDecl

MAX_VALUES = 1000
MAX_TEXT = 200
PRESETS = (
    "last_7_days",
    "last_30_days",
    "last_90_days",
    "last_12_months",
    "this_month",
    "last_month",
    "this_year",
    "last_year",
    "year_to_date",
)
# Defaults a select resolves against its options.
OPTION_DEFAULTS = ("latest", "first")
_ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_MAX_NUMBER_TEXT = 64


@dataclass(frozen=True)
class Option:
    value: Any
    label: str


class OptionList(list):
    """The options of a select; `value_type` is the type of the options view's first result column, which types the
    filter even when the list is empty."""

    def __init__(self, options: Any = (), value_type: ValueType | None = None) -> None:
        super().__init__(options)
        self.value_type = value_type


class SoFar(dict):
    """The values and binds of the filters before one, as its options view sees them; `types` maps each bound name to
    (type, multiple)."""

    def __init__(self, values: dict[str, Any], types: dict[str, tuple[ValueType, bool]]) -> None:
        super().__init__(values)
        self.types = types


# (filter name, values so far) -> the options, or None when the options view failed.
OptionsFn = Callable[[str, dict[str, Any]], list[Option] | None]


def _add_months(day: date, months: int) -> date:
    index = day.year * 12 + day.month - 1 + months
    year, month = divmod(index, 12)
    return date(year, month + 1, min(day.day, calendar.monthrange(year, month + 1)[1]))


def _month(year: int, month: int) -> tuple[date, date]:
    return date(year, month, 1), date(year, month, calendar.monthrange(year, month)[1])


def preset_range(name: str, today: date) -> tuple[date, date]:
    """The inclusive (from, to) dates of a preset as of `today`."""
    if name == "last_7_days":
        return today - timedelta(days=6), today
    if name == "last_30_days":
        return today - timedelta(days=29), today
    if name == "last_90_days":
        return today - timedelta(days=89), today
    if name == "last_12_months":
        return _add_months(today, -12) + timedelta(days=1), today
    if name == "this_month":
        return _month(today.year, today.month)
    if name == "last_month":
        first = _add_months(today.replace(day=1), -1)
        return _month(first.year, first.month)
    if name == "this_year":
        return date(today.year, 1, 1), date(today.year, 12, 31)
    if name == "last_year":
        return date(today.year - 1, 1, 1), date(today.year - 1, 12, 31)
    if name == "year_to_date":
        return date(today.year, 1, 1), today
    raise ValueError(f"unknown preset {name!r}")


def coerce(vtype: ValueType, raw: Any) -> Any:
    """`raw` (query text or a YAML/result value) as a Python value of `vtype`; ValueError when it is not one."""
    if raw is None or isinstance(raw, (bool, list, tuple, dict, set)):
        raise ValueError(f"{raw!r} is not a {vtype}")
    if vtype == "string":
        if isinstance(raw, dt.datetime):
            return raw.isoformat()
        if isinstance(raw, date):
            return raw.isoformat()
        if isinstance(raw, (str, int, float)):
            return str(raw)
        raise ValueError(f"{raw!r} is not a string")
    if vtype == "date":
        if isinstance(raw, dt.datetime):
            return raw.date()
        if isinstance(raw, date):
            return raw
        if isinstance(raw, str) and _ISO_DATE.fullmatch(raw):
            return date.fromisoformat(raw)
        raise ValueError(f"{raw!r} is not a date")
    if isinstance(raw, str):
        text = raw.strip()
        if not text or len(text) > _MAX_NUMBER_TEXT:
            raise ValueError(f"{raw!r} is not a number")
        raw = text
    if vtype == "int":
        if isinstance(raw, float):
            if not raw.is_integer():
                raise ValueError(f"{raw!r} is not an int")
            raw = int(raw)
        value = int(raw)
        if not INT64_MIN <= value <= INT64_MAX:
            raise ValueError(f"{raw!r} is out of range")
        return value
    if vtype == "float":
        if not isinstance(raw, (str, int, float)):
            raise ValueError(f"{raw!r} is not a float")
        number = float(raw)
        if not math.isfinite(number):
            raise ValueError(f"{raw!r} is not a finite number")
        return number
    raise ValueError(f"unknown type {vtype!r}")


def parse_range(text: Any, today: date) -> tuple[date, date, str]:
    """A date-range value: a preset name or `<from>..<to>` (ISO dates, from <= to). Returns the two dates and the
    value in its canonical text."""
    if not isinstance(text, str):
        raise ValueError(f"{text!r} is not a date range")
    if text in PRESETS:
        start, end = preset_range(text, today)
        return start, end, text
    start_text, sep, end_text = text.partition("..")
    if not sep:
        raise ValueError(f"{text!r} is not a date range")
    start, end = coerce("date", start_text), coerce("date", end_text)
    if start > end:
        raise ValueError(f"{text!r} ends before it starts")
    return start, end, f"{start.isoformat()}..{end.isoformat()}"


def _option_type(options: list[Option] | None) -> ValueType | None:
    """The type of an options list: its result column type, else the type of its first value."""
    if options is None:
        return None
    declared = getattr(options, "value_type", None)
    if declared:
        return declared
    if not options:
        return None
    first = options[0].value
    if isinstance(first, date):
        return "date"
    kind = column_type(first)
    return kind if kind in ("int", "float", "date") else "string"


def value_type(decl: FilterDecl, options: list[Option] | None = None) -> ValueType:
    """The type a filter's values bind as."""
    if decl.type == "number":
        return "int" if decl.value == "int" else "float"
    if decl.type in ("date", "date-range"):
        return "date"
    if decl.type == "text":
        return "string"
    return decl.value or _option_type(options) or "string"  # type: ignore[return-value]


def _default_items(decl: FilterDecl) -> list[Any]:
    default = decl.default
    if default is None:
        return []
    if decl.multiple and decl.type != "date-range":
        return list(default) if isinstance(default, list) else [default]
    return [default]


def check_declaration(decl: FilterDecl) -> str | None:
    """The problem with a filter's static `values` or `default`, or None. A select over an options view with no
    declared `value` has no type to check against until the view runs."""
    vtype = value_type(decl)
    typed = decl.type != "select" or decl.value is not None or decl.values is not None
    for v in decl.values or ():
        try:
            coerce(vtype, v)
        except ValueError:
            return f"values of filter {decl.name}: {v!r} is not a {vtype}"
    if decl.default is not None and isinstance(decl.default, list) and not decl.multiple:
        return f"default of filter {decl.name} must be a single value"
    for item in _default_items(decl):
        try:
            if decl.type == "date-range":
                parse_range(item, date(2000, 1, 1))
            elif decl.type == "select" and item in OPTION_DEFAULTS:
                continue
            elif typed:
                coerce(vtype, item)
            elif isinstance(item, (list, tuple, dict, set, bool)):
                raise ValueError("not a value")
        except ValueError:
            kind = "date range" if decl.type == "date-range" else vtype
            return f"default of filter {decl.name}: {item!r} is not a {kind}"
    return None


@dataclass(frozen=True)
class FilterValues:
    values: dict[str, Any]
    # What views bind: a date range expands to <name>_from and <name>_to.
    binds: dict[str, Any]
    # The type and multiplicity of each bound name.
    types: dict[str, tuple[ValueType, bool]]
    decls: dict[str, FilterDecl] = field(default_factory=dict, compare=False)
    options: dict[str, list[Option] | None] = field(default_factory=dict, compare=False)

    def key(self) -> str:
        """Canonical JSON of the bound values, for the cache: dates are the resolved ones and a multi-select's
        order does not matter."""
        flat = {}
        for name, value in self.binds.items():
            if isinstance(value, list):
                value = sorted(value)
            flat[name] = value
        return json.dumps(flat, sort_keys=True, default=_json_default, separators=(",", ":"))

    def public(self) -> list[dict]:
        """What the filter endpoint returns for each filter, in declaration order. Values and option values are
        text, as the URL carries them, so an id beyond a JavaScript number's precision reaches the page intact; an
        option whose value is null is left out."""
        out = []
        for name, decl in self.decls.items():
            options = self.options.get(name)
            value = self.values[name]
            out.append(
                {
                    "name": name,
                    "type": decl.type,
                    "multiple": decl.multiple,
                    "label": decl.label or name,
                    "value": [_text(v) for v in value] if isinstance(value, list) else _text(value),
                    "options": None
                    if options is None
                    else [{"value": _text(o.value), "label": o.label} for o in options if o.value is not None],
                }
            )
        return out


def _text(value: Any) -> str | None:
    """A value as the URL query writes it."""
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def _json_default(value: Any) -> str:
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def resolve(
    decls: dict[str, FilterDecl], query: list[tuple[str, str]], options: OptionsFn, today: date
) -> FilterValues:
    """The value of every filter, in declaration order. Anything invalid (wrong type, unknown preset, too long,
    too many, outside the options, a repeated key on a single value) becomes the filter's default."""
    raw: dict[str, list[str]] = {}
    for key, text in query:
        if key in decls:
            raw.setdefault(key, []).append(text)
    values: dict[str, Any] = {}
    binds: dict[str, Any] = {}
    types: dict[str, tuple[ValueType, bool]] = {}
    option_lists: dict[str, list[Option] | None] = {}
    for name, decl in decls.items():
        given = raw.get(name, [])
        if decl.type == "date-range":
            text = _range_value(given, decl, today)
            values[name] = text
            start, end = (None, None) if text is None else parse_range(text, today)[:2]
            binds[f"{name}_from"], binds[f"{name}_to"] = start, end
            types[f"{name}_from"] = types[f"{name}_to"] = ("date", False)
            continue
        if decl.type == "select":
            opts = (
                _static_options(decl)
                if decl.values is not None
                else options(name, SoFar({**values, **binds}, dict(types)))
            )
            option_lists[name] = opts
        else:
            opts = None
        vtype = value_type(decl, opts)
        allowed = None if opts is None else _allowed(opts, vtype)
        if decl.type == "select" and opts is None:
            parsed = None
        else:
            parsed = _parse(given, decl, vtype, allowed)
        if parsed is None:
            parsed = _default(decl, vtype, opts, allowed)
        values[name] = binds[name] = parsed
        types[name] = (vtype, decl.multiple)
    return FilterValues(values, binds, types, decls, option_lists)


def _static_options(decl: FilterDecl) -> list[Option]:
    vtype = decl.value or "string"
    out = []
    for v in decl.values or ():
        try:
            out.append(Option(coerce(vtype, v), str(v)))  # type: ignore[arg-type]
        except ValueError:
            continue
    return out


def _allowed(options: list[Option], vtype: ValueType) -> list[Any]:
    out = []
    for o in options:
        try:
            out.append(coerce(vtype, o.value))
        except ValueError:
            continue
    return out


def _range_value(given: list[str], decl: FilterDecl, today: date) -> str | None:
    if len(given) == 1:
        try:
            return parse_range(given[0], today)[2]
        except ValueError:
            pass
    if decl.default is None:
        return None
    try:
        return parse_range(decl.default, today)[2]
    except ValueError:
        return None


def _parse(given: list[str], decl: FilterDecl, vtype: ValueType, allowed: list[Any] | None) -> Any:
    """The value from the query, or None when there is none or it is invalid."""
    if not given:
        return None
    if decl.multiple:
        # The key present with only empty values (`state=`) is an explicit empty selection: everything.
        if all(text == "" for text in given):
            return []
        if len(given) > MAX_VALUES:
            return None
        out: list[Any] = []
        for text in given:
            value = _one(text, vtype, allowed)
            if value is not None and value not in out:
                out.append(value)
        return out or None
    if len(given) != 1:
        return None
    return _one(given[0], vtype, allowed)


def _one(text: str, vtype: ValueType, allowed: list[Any] | None) -> Any:
    if len(text) > MAX_TEXT:
        return None
    try:
        value = coerce(vtype, text)
    except ValueError:
        return None
    if vtype == "string" and allowed is None and not text:
        return None
    if allowed is not None and value not in allowed:
        return None
    return value


def _default(decl: FilterDecl, vtype: ValueType, opts: list[Option] | None, allowed: list[Any] | None) -> Any:
    items: list[Any] = []
    for item in _default_items(decl):
        if decl.type == "select" and item in OPTION_DEFAULTS:
            if not allowed:
                continue
            item = allowed[0] if item == "first" else _latest(allowed)
        try:
            value = coerce(vtype, item)
        except ValueError:
            continue
        if allowed is not None and value not in allowed:
            continue
        items.append(value)
    if decl.multiple:
        return items
    return items[0] if items else None


def _latest(values: list[Any]) -> Any:
    try:
        return max(values)
    except TypeError:
        return values[-1]
