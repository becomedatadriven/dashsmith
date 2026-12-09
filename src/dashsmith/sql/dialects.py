"""How each store engine binds view parameters: placeholders, typed casts, list predicates and driver params."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from typing import Any, ClassVar, Literal, Protocol

from dashsmith.sql.params import ValueType

Types = Mapping[str, tuple[ValueType, bool]]


class Dialect(Protocol):
    """The SQL a store engine runs view parameters with. Every value travels as a driver parameter."""

    name: str
    #: The lexing rules of the engine's SQL (see dashsmith.sql.params.lex).
    lexer: Literal["standard", "clickhouse"]

    def quote(self, ident: str) -> str:
        """`ident` as a quoted name, safe to put in the SQL text as is."""

    def scalar(self, name: str, type: ValueType) -> str:
        """The single value `name`, typed."""

    def in_list(self, expr: str, name: str, type: ValueType, negated: bool) -> str:
        """`expr IN :name` (`NOT IN` when negated) as a predicate that is TRUE when the list is empty."""

    def in_values_strict(self, expr: str, name: str, type: ValueType) -> str:
        """`expr` is one of the list `name`; an empty list matches no row."""

    def bind(self, values: Mapping[str, Any], types: Types) -> Any:
        """The driver params for `values`; an unset multi-select binds an empty list."""

    def escape_text(self, text: str) -> str:
        """SQL text made safe for the driver's placeholder syntax."""


def _multi(value: Any) -> list:
    if value is None:
        return []
    if isinstance(value, (list, tuple, set, frozenset)):
        return list(value)
    return [value]


def _is_multi(types: Types, name: str) -> bool:
    return name in types and types[name][1]


class DuckDBDialect:
    """`$name` placeholders, typed with CAST."""

    name = "duckdb"
    lexer: Literal["standard", "clickhouse"] = "standard"
    TYPES: ClassVar[dict[str, str]] = {"int": "BIGINT", "float": "DOUBLE", "string": "VARCHAR", "date": "DATE"}

    def quote(self, ident: str) -> str:
        return '"' + ident.replace('"', '""') + '"'

    def scalar(self, name: str, type: ValueType) -> str:
        return f"CAST(${name} AS {self.TYPES[type]})"

    def _array(self, name: str, type: ValueType) -> str:
        return f"CAST(${name} AS {self.TYPES[type]}[])"

    def in_list(self, expr: str, name: str, type: ValueType, negated: bool) -> str:
        array = self._array(name, type)
        op = "NOT IN" if negated else "IN"
        return f"(len({array}) = 0 OR {expr} {op} (SELECT unnest({array})))"

    def in_values_strict(self, expr: str, name: str, type: ValueType) -> str:
        return f"{expr} IN (SELECT unnest({self._array(name, type)}))"

    def bind(self, values: Mapping[str, Any], types: Types) -> dict[str, Any]:
        return {name: _multi(value) if _is_multi(types, name) else value for name, value in values.items()}

    def escape_text(self, text: str) -> str:
        return text


class PostgresDialect:
    """psycopg `%(name)s` placeholders, typed with CAST; a literal `%` in the SQL text is written `%%`."""

    name = "postgres"
    lexer: Literal["standard", "clickhouse"] = "standard"
    TYPES: ClassVar[dict[str, str]] = {"int": "bigint", "float": "double precision", "string": "text", "date": "date"}

    def quote(self, ident: str) -> str:
        return self.escape_text('"' + ident.replace('"', '""') + '"')

    def scalar(self, name: str, type: ValueType) -> str:
        return f"CAST(%({name})s AS {self.TYPES[type]})"

    def _array(self, name: str, type: ValueType) -> str:
        return f"CAST(%({name})s AS {self.TYPES[type]}[])"

    def in_list(self, expr: str, name: str, type: ValueType, negated: bool) -> str:
        array = self._array(name, type)
        match = f"{expr} = ANY({array})"
        if negated:
            match = f"NOT ({match})"
        return f"(cardinality({array}) = 0 OR {match})"

    def in_values_strict(self, expr: str, name: str, type: ValueType) -> str:
        return f"{expr} = ANY({self._array(name, type)})"

    def bind(self, values: Mapping[str, Any], types: Types) -> dict[str, Any]:
        return {name: _multi(value) if _is_multi(types, name) else value for name, value in values.items()}

    def escape_text(self, text: str) -> str:
        return text.replace("%", "%%")


def _clickhouse_text(value: Any) -> str:
    return value.isoformat() if isinstance(value, date) else str(value)


def _clickhouse_escaped(text: str) -> str:
    """Text in ClickHouse's escaped format, as a query parameter value is parsed."""
    return text.replace("\\", "\\\\").replace("\t", "\\t").replace("\n", "\\n").replace("\r", "\\r")


def _clickhouse_element(value: Any) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return "'" + _clickhouse_escaped(_clickhouse_text(value)).replace("'", "\\'") + "'"


class ClickHouseDialect:
    """`{name:Type}` query parameters, bound as `param_<name>` text: arrays as `['a','b']`, dates as ISO text and
    null as `\\N`."""

    name = "clickhouse"
    lexer: Literal["standard", "clickhouse"] = "clickhouse"
    # Dates bind as Date32, which holds every Date value and also years outside Date's 1970-2149.
    TYPES: ClassVar[dict[str, str]] = {"int": "Int64", "float": "Float64", "string": "String", "date": "Date32"}

    def quote(self, ident: str) -> str:
        return "`" + ident.replace("\\", "\\\\").replace("`", "\\`") + "`"

    def scalar(self, name: str, type: ValueType) -> str:
        return f"{{{name}:Nullable({self.TYPES[type]})}}"

    def _array(self, name: str, type: ValueType) -> str:
        return f"{{{name}:Array({self.TYPES[type]})}}"

    def in_list(self, expr: str, name: str, type: ValueType, negated: bool) -> str:
        array = self._array(name, type)
        has = f"has({array}, {expr})"
        return f"(empty({array}) OR {'NOT ' if negated else ''}{has})"

    def in_values_strict(self, expr: str, name: str, type: ValueType) -> str:
        return f"has({self._array(name, type)}, {expr})"

    def bind(self, values: Mapping[str, Any], types: Types) -> dict[str, str]:
        params = {}
        for name, value in values.items():
            if _is_multi(types, name):
                text = "[" + ",".join(_clickhouse_element(v) for v in _multi(value)) + "]"
            elif value is None:
                text = "\\N"
            else:
                text = _clickhouse_escaped(_clickhouse_text(value))
            params[f"param_{name}"] = text
        return params

    def escape_text(self, text: str) -> str:
        return text
