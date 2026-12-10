"""Fixed checks on the SQL an agent writes for a source or a view."""

from __future__ import annotations

from dataclasses import dataclass, field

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
    "SELECT WHERE GROUP HAVING ORDER LIMIT OFFSET UNION INTERSECT EXCEPT WINDOW QUALIFY SETTINGS FORMAT "
    "PREWHERE FETCH FOR".split()
)
_QUERY_STARTS = frozenset({"SELECT", "WITH", "FROM", "TABLE", "VALUES"})
_TABLE_MODIFIERS = frozenset({"LATERAL", "ONLY"})
_WRITES = frozenset("INTO INSERT UPDATE DELETE MERGE CREATE DROP ALTER TRUNCATE COPY GRANT".split())
_STATEMENTS = frozenset(
    "PIVOT UNPIVOT SUMMARIZE DESCRIBE SHOW PRAGMA CALL EXPORT IMPORT LOAD INSTALL ATTACH DETACH USE".split()
)


@dataclass
class _TableRef:
    name: str
    call: bool
    literal: bool = False
    file_like: bool = False  # a quoted part holding a path, URL or extension
    cte: bool = False  # an unqualified name declared by a WITH in scope


@dataclass
class _Scope:
    active: bool  # a FROM here starts a table list (false inside an expression's parentheses)
    in_from: bool = False
    expect: bool = False
    ctes: set[str] = field(default_factory=set)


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


def _is_name(token: Token) -> bool:
    return token.kind in ("word", "ident")


def _starts_select(code: list[Token]) -> bool:
    """The statement begins with SELECT or WITH, possibly inside parentheses."""
    i = 0
    while i < len(code) and _punct(code[i], "("):
        i += 1
    return i < len(code) and (_is(code[i], "SELECT") or _is(code[i], "WITH"))


def _is_subquery_start(code: list[Token], i: int) -> bool:
    """`code[i]` is a `(` that opens a query."""
    nxt = code[i + 1] if i + 1 < len(code) else None
    return nxt is not None and (_punct(nxt, "(") or (nxt.kind == "word" and nxt.text.upper() in _QUERY_STARTS))


def _table_refs(code: list[Token]) -> list[_TableRef]:
    """The names read as tables: after FROM, JOIN, TABLE, IN or a `,` in a FROM list, each with whether a `(`
    follows. A string where a table is expected is a literal ref."""
    refs: list[_TableRef] = []
    scopes = [_Scope(active=True)]
    declared = _cte_declarations(code)
    i = 0
    while i < len(code):
        scope = scopes[-1]
        scope.ctes.update(declared.get(i, ()))
        token = code[i]
        nxt = code[i + 1] if i + 1 < len(code) else None
        if _punct(token, "("):
            subquery = _is_subquery_start(code, i)
            table_context = scope.expect
            scope.expect = False
            scopes.append(_Scope(active=subquery or table_context, ctes=set(scope.ctes)))
            scopes[-1].in_from = scopes[-1].expect = table_context and not subquery
        elif _punct(token, ")"):
            if len(scopes) > 1:
                scopes.pop()
        elif _is(token, "IN") and nxt is not None and _is_name(nxt):
            i = _take_name(code, i + 1, scope, refs)
            continue
        elif token.kind == "word" and scope.active:
            upper = token.text.upper()
            if upper in ("FROM", "JOIN", "TABLE") and not (i and _is(code[i - 1], "DISTINCT")):
                scope.in_from = scope.expect = True
            elif upper in ("ON", "USING"):
                scope.expect = False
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
        elif token.kind == "string" and scope.active and scope.expect:
            scope.expect = False
            refs.append(_TableRef(token.text, False, literal=True))
        i += 1
    return refs


def _take_name(code: list[Token], i: int, scope: _Scope, refs: list[_TableRef]) -> int:
    tokens = [code[i]]
    i += 1
    while i + 1 < len(code) and _punct(code[i], ".") and _is_name(code[i + 1]):
        tokens.append(code[i + 1])
        i += 2
    scope.expect = False
    name = ".".join(_part(t) for t in tokens)
    file_like = any(t.kind == "ident" and any(c in _part(t) for c in "/:*.") for t in tokens)
    cte = len(tokens) == 1 and name.lower() in scope.ctes
    refs.append(_TableRef(name, i < len(code) and _punct(code[i], "("), file_like=file_like, cte=cte))
    return i


def _skip_parens(code: list[Token], j: int) -> int:
    """The index after the balanced `( … )` starting at `code[j]`."""
    depth = 0
    while j < len(code):
        depth += _punct(code[j], "(") - _punct(code[j], ")")
        j += 1
        if depth == 0:
            break
    return j


def _cte_declarations(code: list[Token]) -> dict[int, list[str]]:
    """The CTEs declared right after WITH [RECURSIVE] and after the commas between CTEs (`name [(columns)] AS (`),
    by the token index from which each name is visible: after its body, or from the body's `(` when recursive."""
    visible: dict[int, list[str]] = {}
    for i, token in enumerate(code):
        if not _is(token, "WITH"):
            continue
        j = i + 1
        recursive = j < len(code) and _is(code[j], "RECURSIVE")
        j += recursive
        while j < len(code) and _is_name(code[j]):
            name = _part(code[j]).lower()
            j += 1
            if j < len(code) and _punct(code[j], "("):
                j = _skip_parens(code, j)
            if j >= len(code) or not _is(code[j], "AS"):
                break
            j += 1
            if j < len(code) and _is(code[j], "NOT"):
                j += 1
            if j < len(code) and _is(code[j], "MATERIALIZED"):
                j += 1
            if j >= len(code) or not _punct(code[j], "("):
                break
            end = _skip_parens(code, j)
            visible.setdefault(j if recursive else end, []).append(name)
            j = end
            if j < len(code) and _punct(code[j], ","):
                j += 1
            else:
                break
    return visible


def _cte_body_not_query(code: list[Token]) -> bool:
    """A CTE body does not start with a query keyword or a `(`."""
    for i, token in enumerate(code):
        if _is(token, "AS") and i + 1 < len(code) and _punct(code[i + 1], "(") and _declares_cte(code, i):
            body = code[i + 2] if i + 2 < len(code) else None
            if body is None or not (_punct(body, "(") or (body.kind == "word" and body.text.upper() in _QUERY_STARTS)):
                return True
    return False


def _declares_cte(code: list[Token], as_index: int) -> bool:
    """The `AS` at `as_index` closes a CTE head: a name, or a name and column list, right after WITH, RECURSIVE or
    the `,` that ends the previous CTE."""
    j = as_index - 1
    if j >= 0 and _punct(code[j], ")"):
        depth = 0
        while j >= 0:
            depth += _punct(code[j], ")") - _punct(code[j], "(")
            j -= 1
            if depth == 0:
                break
    if j < 0 or not _is_name(code[j]):
        return False
    j -= 1
    return j >= 0 and (_is(code[j], "WITH") or _is(code[j], "RECURSIVE") or _punct(code[j], ","))


def _statement_keyword(code: list[Token]) -> str | None:
    """The first token that is a statement keyword other than SELECT, which no query may contain."""
    for token in code:
        if token.kind == "word" and token.text.upper() in _STATEMENTS:
            return token.text.upper()
    return None


def _writes(code: list[Token]) -> str | None:
    """The first token that writes: INTO or a data-changing statement keyword."""
    for token in code:
        if token.kind == "word" and token.text.upper() in _WRITES:
            return token.text.upper()
    return None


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
    one read-only SELECT statement, and call none of the dialect's table functions that reach outside the database,
    in a table position or anywhere else, nor read a string as a table."""
    lexing = _lexing(dialect)
    code = _code(sql, lexing)
    if not _starts_select(code) or statement_count(sql, lexing) != 1:
        return "source SQL must be one SELECT statement"
    if (word := _writes(code)) is not None:
        return f"source SQL must only read, and it contains {word}"
    if (word := _statement_keyword(code)) is not None:
        return f"source SQL uses {word}, which is not allowed here"
    if _cte_body_not_query(code):
        return "source SQL must be one SELECT statement"
    outside = TABLE_FUNCTIONS.get(dialect, frozenset())
    for i, token in enumerate(code):
        if _is_name(token) and _part(token).lower() in outside and i + 1 < len(code) and _punct(code[i + 1], "("):
            return f"{_part(token)}(...) is a table function that reaches outside the warehouse"
    for ref in _table_refs(code):
        if ref.literal or (dialect == "duckdb" and ref.file_like):
            return f"{ref.name} is read as a file, which reaches outside the warehouse"
    return None


def view_sql_problem(sql: str, datasets: set[str], dialect: Dialect | None = None) -> str | None:
    """Why `sql` may not run as a view over `datasets`, or None: it is one read-only SELECT statement, and every
    table it reads is a dataset, by name and without a schema, or a CTE it declares; it calls no table function."""
    code = _code(sql, dialect)
    if not _starts_select(code) or statement_count(sql, dialect) != 1:
        return "view SQL must be one SELECT statement"
    if (word := _writes(code)) is not None:
        return f"view SQL must only read, and it contains {word}"
    if (word := _statement_keyword(code)) is not None:
        return f"view SQL uses {word}, which is not allowed here"
    if _cte_body_not_query(code):
        return "view SQL must be one SELECT statement"
    allowed = {name.lower() for name in datasets}
    for ref in _table_refs(code):
        if ref.call:
            return f"view calls the table function {ref.name}"
        if "." in ref.name:
            return f"view names {ref.name}; views read datasets by name, with no schema"
        if not ref.cte and ref.name.lower() not in allowed:
            return f"view reads {ref.name}, which is not a dataset of this dashboard"
    return None
