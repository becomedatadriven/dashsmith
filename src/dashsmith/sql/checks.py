"""Fixed checks on the SQL an agent writes for a source or a view."""

from __future__ import annotations

from dataclasses import dataclass

from dashsmith.sql.dialects import ClickHouseDialect, Dialect
from dashsmith.sql.params import Token, lex

#: Lower-case table functions and engines that read outside the database, by dialect name.
TABLE_FUNCTIONS: dict[str, frozenset[str]] = {
    "clickhouse": frozenset(
        {
            "url",
            "urlcluster",
            "s3",
            "s3cluster",
            "gcs",
            "remote",
            "remotesecure",
            "cluster",
            "clusterallreplicas",
            "file",
            "filecluster",
            "hdfs",
            "hdfscluster",
            "postgresql",
            "mysql",
            "mongodb",
            "redis",
            "sqlite",
            "jdbc",
            "odbc",
            "azureblobstorage",
            "azureblobstoragecluster",
            "iceberg",
            "icebergs3",
            "deltalake",
            "deltalakes3",
            "hudi",
            "executable",
            "input",
            "format",
        }
    ),  # fmt: skip
    "postgres": frozenset(
        {"dblink", "dblink_exec", "pg_read_file", "pg_read_binary_file", "pg_ls_dir", "lo_import", "lo_export"}
    ),
    "duckdb": frozenset(
        {
            "read_csv",
            "read_csv_auto",
            "read_parquet",
            "read_json",
            "read_json_auto",
            "read_ndjson",
            "read_text",
            "read_blob",
            "parquet_scan",
            "csv_scan",
            "glob",
            "sqlite_scan",
            "postgres_scan",
            "mysql_scan",
            "iceberg_scan",
            "delta_scan",
            "query",
            "query_table",
            "read_xlsx",
        }
    ),  # fmt: skip
    "bigquery": frozenset({"external_query", "external_table", "read_gcs"}),
}

_FROM_ENDS = frozenset(
    "SELECT WHERE GROUP HAVING ORDER LIMIT OFFSET ON USING UNION INTERSECT EXCEPT WINDOW QUALIFY SETTINGS FORMAT "
    "PREWHERE FETCH FOR".split()
)
_QUERY_STARTS = frozenset({"SELECT", "WITH"})
_TABLE_MODIFIERS = frozenset({"LATERAL", "ONLY"})


@dataclass
class _TableRef:
    name: str
    call: bool


@dataclass
class _Scope:
    active: bool  # a FROM here starts a table list (false inside an expression's parentheses)
    in_from: bool = False
    expect: bool = False


def _code(sql: str, dialect: Dialect | None) -> list[Token]:
    return [t for t in lex(sql, dialect) if t.kind not in ("ws", "comment")]


def _lexing(dialect: str) -> Dialect | None:
    return ClickHouseDialect() if dialect == "clickhouse" else None


def _is(token: Token, word: str) -> bool:
    return token.kind == "word" and token.text.upper() == word


def _punct(token: Token, text: str) -> bool:
    return token.kind == "punct" and token.text == text


def _part(token: Token) -> str:
    if token.kind == "ident":
        return token.text[1:-1].replace(token.text[0] * 2, token.text[0])
    return token.text


def _table_refs(code: list[Token]) -> list[_TableRef]:
    """The names read as tables: after FROM, JOIN or a `,` in a FROM list, each with whether a `(` follows."""
    refs: list[_TableRef] = []
    scopes = [_Scope(active=True)]
    i = 0
    while i < len(code):
        token, scope = code[i], scopes[-1]
        if _punct(token, "("):
            subquery = i + 1 < len(code) and (code[i + 1].text.upper() in _QUERY_STARTS or _punct(code[i + 1], "("))
            table_context = scope.expect
            scope.expect = False
            scopes.append(_Scope(active=subquery or table_context, expect=table_context and not subquery))
            scopes[-1].in_from = table_context and not subquery
        elif _punct(token, ")"):
            if len(scopes) > 1:
                scopes.pop()
        elif token.kind == "word" and scope.active:
            upper = token.text.upper()
            if upper in ("FROM", "JOIN") and not (i and _is(code[i - 1], "DISTINCT")):
                scope.in_from = scope.expect = True
            elif scope.expect and upper in _TABLE_MODIFIERS:
                pass
            elif upper in _FROM_ENDS:
                scope.in_from = scope.expect = False
            elif scope.expect:
                i = _take_name(code, i, scope, refs)
                continue
        elif _punct(token, ",") and scope.active and scope.in_from:
            scope.expect = True
        elif token.kind == "ident" and scope.active and scope.expect:
            i = _take_name(code, i, scope, refs)
            continue
        i += 1
    return refs


def _take_name(code: list[Token], i: int, scope: _Scope, refs: list[_TableRef]) -> int:
    parts = [_part(code[i])]
    i += 1
    while i + 1 < len(code) and _punct(code[i], ".") and code[i + 1].kind in ("word", "ident"):
        parts.append(_part(code[i + 1]))
        i += 2
    scope.expect = False
    refs.append(_TableRef(".".join(parts), i < len(code) and _punct(code[i], "(")))
    return i


def _cte_names(code: list[Token]) -> set[str]:
    """The names declared as `name [(columns)] AS (`."""
    names = set()
    for i, token in enumerate(code):
        if token.kind not in ("word", "ident"):
            continue
        j = i + 1
        if j < len(code) and _punct(code[j], "("):
            depth = 0
            while j < len(code):
                depth += _punct(code[j], "(") - _punct(code[j], ")")
                j += 1
                if depth == 0:
                    break
        if j + 1 < len(code) and _is(code[j], "AS") and _punct(code[j + 1], "("):
            names.add(_part(token).lower())
    return names


def statement_count(sql: str, dialect: Dialect | None = None) -> int:
    """The statements in `sql`: one plus each `;` outside literals and comments that has code after it."""
    code = _code(sql, dialect)
    count = 1
    for i, token in enumerate(code):
        if _punct(token, ";") and i + 1 < len(code):
            count += 1
    return count


def source_sql_problem(sql: str, dialect: str) -> str | None:
    """Why `sql` may not run as a source query on a `dialect` ("clickhouse", "postgres", ...), or None: it must be
    one SELECT statement, and call none of the dialect's table functions that reach outside the database."""
    lexing = _lexing(dialect)
    code = _code(sql, lexing)
    if not code or not (_is(code[0], "SELECT") or _is(code[0], "WITH")) or statement_count(sql, lexing) != 1:
        return "source SQL must be one SELECT statement"
    outside = TABLE_FUNCTIONS.get(dialect, frozenset())
    for ref in _table_refs(code):
        if ref.call and ref.name.rsplit(".", 1)[-1].lower() in outside:
            return f"{ref.name}(...) is a table function that reaches outside the warehouse"
    return None


def view_sql_problem(sql: str, datasets: set[str], dialect: Dialect | None = None) -> str | None:
    """Why `sql` may not run as a view over `datasets`, or None: every table it reads is a dataset, by name and
    without a schema, or a CTE it declares, and it calls no table function."""
    code = _code(sql, dialect)
    allowed = {name.lower() for name in datasets} | _cte_names(code)
    for ref in _table_refs(code):
        if ref.call:
            return f"view calls the table function {ref.name}"
        if "." in ref.name:
            return f"view names {ref.name}; views read datasets by name, with no schema"
        if ref.name.lower() not in allowed:
            return f"view reads {ref.name}, which is not a dataset of this dashboard"
    return None
