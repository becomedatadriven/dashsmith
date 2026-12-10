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

#: Lower-case functions that run SQL given as a string, or read files, settings or other databases, by dialect name:
#: (exact names, name prefixes). View SQL may call none of them anywhere, schema-qualified or not.
QUERY_ESCAPES: dict[str, tuple[frozenset[str], tuple[str, ...]]] = {
    "postgres": (
        frozenset(
            {
                "query_to_xml",
                "query_to_xml_and_xmlschema",
                "query_to_xmlschema",
                "table_to_xml",
                "table_to_xml_and_xmlschema",
                "table_to_xmlschema",
                "cursor_to_xml",
                "cursor_to_xmlschema",
                "pg_read_file",
                "pg_read_binary_file",
                "pg_ls_dir",
                "pg_stat_file",
                "lo_import",
                "lo_export",
                "lo_get",
                "lo_open",
                "current_setting",
                "set_config",
                "ts_stat",
                "ts_rewrite",
            }
        ),
        ("schema_to_xml", "database_to_xml", "dblink"),
    ),
}

_FROM_ENDS = frozenset(
    "SELECT WHERE GROUP HAVING ORDER LIMIT OFFSET UNION INTERSECT EXCEPT WINDOW QUALIFY SETTINGS FORMAT "
    "PREWHERE FETCH FOR".split()
)
_QUERY_STARTS = frozenset({"SELECT", "WITH", "FROM", "TABLE", "VALUES"})
_TABLE_MODIFIERS = frozenset({"LATERAL", "ONLY"})
_WRITES = frozenset("INTO INSERT UPDATE DELETE MERGE CREATE DROP ALTER TRUNCATE COPY GRANT".split())
_STATEMENTS = frozenset(
    "PIVOT PIVOT_WIDER UNPIVOT PIVOT_LONGER SUMMARIZE DESCRIBE SHOW PRAGMA CALL EXPORT IMPORT LOAD INSTALL ATTACH "
    "DETACH USE".split()
)
_SET_OPS = frozenset({"UNION", "INTERSECT", "EXCEPT"})
#: Words after which a `(` always opens a query.
_QUERY_BEFORE = frozenset({"EXISTS", "LATERAL"})
#: Words after which a `(` opens either a query or an expression: a list, a scalar subquery, a grouping, or the
#: arguments of ARRAY, which is a subquery in Postgres and DuckDB and a function in ClickHouse.
_EITHER_BEFORE = frozenset(
    "ARRAY IN ANY ALL SOME FROM JOIN SELECT WHERE HAVING QUALIFY PREWHERE AND OR NOT THEN WHEN ELSE CASE ON BY "
    "DISTINCT RETURNING LIMIT OFFSET IS LIKE ILIKE GLOB SIMILAR TO BETWEEN INTERVAL ESCAPE".split()
)
#: Words that start an expression and may be followed by a name or a string: `(NOT a)`, `(DATE '2026-01-01')`.
_EXPRESSION_STARTS = frozenset(
    "CASE CAST TRY_CAST NOT INTERVAL DATE TIME TIMESTAMP TIMESTAMPTZ LAMBDA EXISTS ARRAY ROW".split()
)
#: Words that may follow an expression's first name: `(a AND b)`, `(x IS NULL)`.
_OPERATORS = frozenset(
    "AND OR IS ISNULL NOTNULL NOT IN GLOBAL LIKE ILIKE GLOB SIMILAR REGEXP RLIKE BETWEEN COLLATE AT ESCAPE MOD DIV "
    "XOR OVERLAPS".split()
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
    query: bool = False  # this scope's `(` is in a query position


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


def _after_set_op(code: list[Token], i: int) -> bool:
    """`code[i]` directly follows UNION, INTERSECT or EXCEPT, with ALL or DISTINCT and BY NAME between."""
    j = i - 1
    if j >= 1 and _is(code[j], "NAME") and _is(code[j - 1], "BY"):
        j -= 2
    if j >= 0 and (_is(code[j], "ALL") or _is(code[j], "DISTINCT")):
        j -= 1
    return j >= 0 and code[j].kind == "word" and code[j].text.upper() in _SET_OPS


def _opens_cte_body(code: list[Token], i: int) -> bool:
    """`code[i]` is the `(` after a CTE head's AS [NOT] [MATERIALIZED]."""
    j = i - 1
    if j >= 0 and _is(code[j], "MATERIALIZED"):
        j -= 1
        if j >= 0 and _is(code[j], "NOT"):
            j -= 1
    return j >= 0 and _is(code[j], "AS") and _declares_cte(code, j)


def _paren_position(code: list[Token], i: int, scope: _Scope) -> str:
    """Where the `(` at `code[i]` stands: "query" where only a query may follow, "either" where a query or an
    expression may, "call" after a function name, type or other word that takes arguments."""
    prev = code[i - 1] if i else None
    if prev is None:
        return "query"
    if _punct(prev, "("):
        return "query" if scope.query else "either"
    if _opens_cte_body(code, i) or _after_set_op(code, i):
        return "query"
    if _punct(prev, ",") and scope.active and scope.in_from:
        return "query"
    if prev.kind == "word":
        upper = prev.text.upper()
        if upper in _QUERY_BEFORE:
            return "query"
        if upper in ("FROM", "JOIN") and scope.active and not (i >= 2 and _is(code[i - 2], "DISTINCT")):
            return "query"
        return "either" if upper in _EITHER_BEFORE else "call"
    if prev.kind == "ident" or (prev.kind == "punct" and prev.text in (")", "]", ".")):
        return "call"
    return "either"


def _holds_query(code: list[Token], i: int) -> bool:
    """The `(` at `code[i]` is followed by SELECT, WITH, FROM, TABLE, VALUES or another `(`."""
    return _is_subquery_start(code, i)


def _holds_statement(code: list[Token], i: int) -> bool:
    """The `(` at `code[i]` starts with a word that is not a query keyword, followed by a name or a string, the shape
    of a statement such as `DESC orders`, which no expression has."""
    first = code[i + 1] if i + 1 < len(code) else None
    second = code[i + 2] if i + 2 < len(code) else None
    if first is None or second is None or first.kind != "word" or _holds_query(code, i):
        return False
    if first.text.upper() in _EXPRESSION_STARTS or second.kind not in ("word", "ident", "string"):
        return False
    return not (second.kind == "word" and second.text.upper() in _OPERATORS)


def _read(code: list[Token]) -> tuple[list[_TableRef], bool]:
    """The names read as tables: after FROM, JOIN, TABLE, IN or a `,` in a FROM list, each with whether a `(`
    follows. A string where a table is expected is a literal ref. Also whether a `(` where a query belongs holds
    something else: a `(` in a query position must open a query, and a `(` that may open a query or an expression
    must not start like a statement."""
    refs: list[_TableRef] = []
    not_query = False
    scopes = [_Scope(active=True)]
    declared = _cte_declarations(code)
    i = 0
    while i < len(code):
        scope = scopes[-1]
        scope.ctes.update(declared.get(i, ()))
        token = code[i]
        nxt = code[i + 1] if i + 1 < len(code) else None
        if _punct(token, "("):
            position = _paren_position(code, i, scope)
            if (position == "query" and not _holds_query(code, i)) or (
                position == "either" and _holds_statement(code, i)
            ):
                not_query = True
            subquery = _is_subquery_start(code, i)
            table_context = scope.expect
            scope.expect = False
            scopes.append(_Scope(active=subquery or table_context, ctes=set(scope.ctes), query=position == "query"))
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
    return refs, not_query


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
    refs, not_query = _read(code)
    if not_query:
        return "source SQL has a subquery that is not a SELECT"
    outside = TABLE_FUNCTIONS.get(dialect, frozenset())
    for i, token in enumerate(code):
        if _is_name(token) and _part(token).lower() in outside and i + 1 < len(code) and _punct(code[i + 1], "("):
            return f"{_part(token)}(...) is a table function that reaches outside the warehouse"
    for ref in refs:
        if ref.literal or (dialect == "duckdb" and ref.file_like):
            return f"{ref.name} is read as a file, which reaches outside the warehouse"
    return None


def view_sql_problem(sql: str, datasets: set[str], dialect: Dialect | None = None) -> str | None:
    """Why `sql` may not run as a view over `datasets`, or None: it is one read-only SELECT statement, and every
    table it reads is a dataset, by name and without a schema, or a CTE it declares; it calls no table function, nor
    any of the dialect's QUERY_ESCAPES. On Postgres it holds no Unicode-escaped name (U&"..."), whose escapes could
    spell any of them."""
    code = _code(sql, dialect)
    if dialect is not None and dialect.name == "postgres" and _unicode_name(code):
        return 'view SQL uses a Unicode-escaped name (U&"..."), which is not allowed here'
    if not _starts_select(code) or statement_count(sql, dialect) != 1:
        return "view SQL must be one SELECT statement"
    if (word := _writes(code)) is not None:
        return f"view SQL must only read, and it contains {word}"
    if (word := _statement_keyword(code)) is not None:
        return f"view SQL uses {word}, which is not allowed here"
    refs, not_query = _read(code)
    if not_query:
        return "view SQL has a subquery that is not a SELECT"
    allowed = {name.lower() for name in datasets}
    for ref in refs:
        if ref.call:
            return f"view calls the table function {ref.name}"
        if "." in ref.name:
            return f"view names {ref.name}; views read datasets by name, with no schema"
        if not ref.cte and ref.name.lower() not in allowed:
            return f"view reads {ref.name}, which is not a dataset of this dashboard"
    if dialect is not None and (escaping := _query_escape(code, dialect.name)) is not None:
        return f"view calls {escaping}, which reads outside the query"
    return None


def _unicode_name(code: list[Token]) -> bool:
    """`code` holds a Postgres U&"..." name: a U, an & and a quoted name with nothing between them."""
    for i in range(len(code) - 2):
        u, amp, name = code[i], code[i + 1], code[i + 2]
        if (
            _is(u, "U")
            and _punct(amp, "&")
            and name.kind == "ident"
            and name.text.startswith('"')
            and u.end == amp.start
            and amp.end == name.start
        ):
            return True
    return False


def _query_escape(code: list[Token], dialect: str) -> str | None:
    """The first function of QUERY_ESCAPES[dialect] that `code` calls, or None."""
    exact, prefixes = QUERY_ESCAPES.get(dialect, (frozenset(), ()))
    for i, token in enumerate(code[:-1]):
        if not (_is_name(token) and _punct(code[i + 1], "(")):
            continue
        name = _part(token).lower()
        if name in exact or name.startswith(prefixes):
            return _part(token)
    return None
