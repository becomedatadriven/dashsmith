"""CTE composition: a view reads dataset names, and a CTE per name shadows it with the dataset's stored table."""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache

from dashsmith.sql.dialects import ClickHouseDialect, Dialect, Types
from dashsmith.sql.params import ParamError, lex


@dataclass(frozen=True)
class Shadow:
    """A CTE named `name` (quoted for the dialect when composed) over `table` (already quoted), listing `columns`.
    Each predicate is (column, internal param name): the column must be one of the bound list's values."""

    name: str
    table: str
    columns: tuple[str, ...]
    predicates: tuple[tuple[str, str], ...]


def _unquote(text: str) -> str:
    quote = text[0]
    body = text[1:-1] if len(text) > 1 and text.endswith(quote) else text[1:]
    return body.replace(quote * 2, quote)


def dataset_refs(sql: str, names: set[str], dialect: Dialect | None = None) -> set[str]:
    """The names in `names` that `sql` mentions as a word or a quoted name outside literals and comments,
    compared case-insensitively. `dialect` picks the lexing rules; None lexes standard SQL."""
    wanted = {name.lower(): name for name in names}
    found = set()
    for token in lex(sql, dialect):
        if token.kind == "word":
            key = token.text.lower()
        elif token.kind == "ident":
            key = _unquote(token.text).lower()
        else:
            continue
        if key in wanted:
            found.add(wanted[key])
    return found


@lru_cache(maxsize=64)
def _names_pattern(tables: frozenset[str]) -> re.Pattern[str]:
    names = sorted(tables, key=len, reverse=True)
    return re.compile(rf"(?<![\w$])(?:{'|'.join(map(re.escape, names))})(?![\w$])", re.IGNORECASE)


def direct_tables(sql: str, tables: set[str] | frozenset[str]) -> list[str]:
    """The names in `tables` that appear in `sql`, in order of first appearance: plain, quoted or after a schema,
    in any case. The whole text is searched, literals and comments included, since a table function can read a
    table named in a string."""
    if not tables:
        return []
    by_key = {table.lower(): table for table in sorted(tables)}
    found: dict[str, None] = {}
    for match in _names_pattern(frozenset(tables)).finditer(sql):
        found[by_key[match.group().lower()]] = None
    return list(found)


#: The lexing rules view SQL may be read with: standard SQL (DuckDB, Postgres) and ClickHouse's.
LEXERS: tuple[Dialect | None, ...] = (None, ClickHouseDialect())


def qualified_tables(sql: str, names: set[str] | frozenset[str]) -> list[str]:
    """The names in `names` that `sql` writes in a form a CTE of that name does not hide, in order of first
    appearance: after a schema (`main.x`, `"main"."x"`, `` db.`x` ``) or inside a string literal, which a table
    function can read. Names compare case-insensitively; comments are skipped. The SQL is read with every lexer in
    LEXERS and a name found by any counts, so the answer holds whichever store runs the view."""
    if not names:
        return []
    wanted = {name.lower(): name for name in sorted(names)}
    pattern = _names_pattern(frozenset(names))
    found: dict[str, int] = {}
    for dialect in LEXERS:
        code = [t for t in lex(sql, dialect) if t.kind not in ("ws", "comment")]
        for k, token in enumerate(code):
            if token.kind == "string":
                for match in pattern.finditer(token.text):
                    name = wanted[match.group().lower()]
                    found[name] = min(found.get(name, token.start), token.start)
                continue
            if token.kind == "word":
                key = token.text.lower()
            elif token.kind == "ident":
                key = _unquote(token.text).lower()
            else:
                continue
            if key not in wanted:
                continue
            before = k - 1
            while before >= 0 and code[before].kind == "punct" and code[before].text == "`":
                before -= 1
            if before >= 0 and code[before].kind == "punct" and code[before].text == ".":
                found[wanted[key]] = min(found.get(wanted[key], token.start), token.start)
    return sorted(found, key=found.__getitem__)


def _shadow(shadow: Shadow, dialect: Dialect, types: Types) -> str:
    if not shadow.columns:
        raise ValueError(f"shadow {shadow.name} lists no columns")
    columns = ", ".join(dialect.quote(column) for column in shadow.columns)
    predicates = []
    for column, param in shadow.predicates:
        if param not in types:
            raise ParamError(f"row filter parameter :{param} has no type")
        predicates.append(dialect.in_values_strict(dialect.quote(column), param, types[param][0]))
    where = f" WHERE {' AND '.join(predicates)}" if predicates else ""
    # Quoted, so a dataset named with a reserved word (`order`, `user`) still names a CTE. Dataset names are
    # lowercase, so the quoted name also matches the view's unquoted references.
    return f"{dialect.quote(shadow.name)} AS (SELECT {columns} FROM {shadow.table}{where})"


def compose(view_sql: str, shadows: list[Shadow], dialect: Dialect, types: Types | None = None) -> str:
    """`view_sql` with a CTE per shadow ahead of its own. The CTEs join the view's leading `WITH` (or
    `WITH RECURSIVE`) list, or a new `WITH` placed after the view's leading comments.

    `types` maps each predicate's param name to (type, multiple), as translate and bind take them; a predicate
    without a type raises ParamError. A predicate bound to an empty list matches no row.
    """
    if not shadows:
        return view_sql
    ctes = ", ".join(_shadow(shadow, dialect, types or {}) for shadow in shadows)
    code = [t for t in lex(view_sql, dialect) if t.kind not in ("ws", "comment")]
    if code and code[0].kind == "word" and code[0].text.upper() == "WITH":
        k = 2 if len(code) > 1 and code[1].kind == "word" and code[1].text.upper() == "RECURSIVE" else 1
        if k < len(code):
            at = code[k].start
            return f"{view_sql[:at]}{ctes}, {view_sql[at:]}"
    at = code[0].start if code else len(view_sql)
    return f"{view_sql[:at]}WITH {ctes} {view_sql[at:]}"
