"""`:name` parameters in view SQL: found by a scanner that skips literals, quoted names and comments, and
translated into the bind syntax of a store's dialect. Filter values are never written into the SQL text."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from dashsmith.sql.dialects import Dialect

ValueType = Literal["int", "float", "string", "date"]

_PARAM_NAME = re.compile(r"[a-z_][a-z0-9_]*")
_DOLLAR_TAG = re.compile(r"\$(?:[A-Za-z_][A-Za-z0-9_]*)?\$")
_SKIPPED = ("ws", "comment")
# Words that end a clause; one of them before `IN` or `(` is not a column or a function name.
_KEYWORDS = frozenset(
    "ALL AND ANY AS BETWEEN BY CASE ELSE EXISTS FROM HAVING IN IS JOIN LIKE NOT ON OR RETURNING SELECT SOME "
    "THEN USING VALUES WHEN WHERE WITH".split()
)

_OPENS_CONDITION = frozenset({"AND", "OR", "WHERE", "WHEN", "ON", "HAVING", "SELECT"})


class ParamError(ValueError):
    """View SQL whose `:name` parameters cannot be translated; the message names the parameter."""


@dataclass(frozen=True)
class Token:
    # ws, comment, string, ident (a quoted name), word, number, param or punct
    kind: str
    start: int
    end: int
    text: str


@dataclass(frozen=True)
class ParamUse:
    """One `:name` in view SQL. For an `IN` use, start is the start of `<expr>` and expr its text."""

    name: str
    start: int
    end: int
    in_list: bool
    negated: bool
    expr: str
    # Written `IN (:name)`.
    parenthesised: bool = False


@dataclass(frozen=True)
class Translated:
    sql: str
    # The parameters the SQL binds, each once, in order of first use.
    names: tuple[str, ...]


def _is_ident(ch: str) -> bool:
    return ch.isalnum() or ch in "_$"


def _quoted_end(sql: str, i: int, quote: str, backslash: bool) -> int:
    """The end of the quoted text opening at i: a doubled quote stays inside, and so does a backslash-escaped
    character when `backslash`. Unterminated text runs to the end."""
    j, n = i + 1, len(sql)
    while j < n:
        ch = sql[j]
        if backslash and ch == "\\":
            j += 2
        elif ch == quote:
            if j + 1 < n and sql[j + 1] == quote:
                j += 2
            else:
                return j + 1
        else:
            j += 1
    return n


def _block_comment_end(sql: str, i: int) -> int:
    """The end of the block comment opening at i; comments nest. Unterminated, it runs to the end."""
    depth, j, n = 0, i, len(sql)
    while j < n:
        if sql.startswith("/*", j):
            depth, j = depth + 1, j + 2
        elif sql.startswith("*/", j):
            depth, j = depth - 1, j + 2
            if depth == 0:
                return j
        else:
            j += 1
    return n


def _uses_clickhouse_lexing(dialect: Dialect | None) -> bool:
    return dialect is not None and dialect.lexer == "clickhouse"


def lex(sql: str, dialect: Dialect | None = None) -> list[Token]:
    """The tokens of `sql`, left to right, covering every character.

    Strings are `'…'` (with `''`), `E'…'` (with backslash escapes) and `$tag$…$tag$`; quoted names are `"…"`;
    comments are `-- …` and `/* … */`, which nest. With ClickHouse lexing, strings and quoted names also take backslash
    escapes, backticks quote names, and `# ` and `#!` start comments. `::` is a cast; `:name` is a parameter
    unless an identifier character touches it on either side (`a[1:n]`, `{x:String}`).
    """
    clickhouse = _uses_clickhouse_lexing(dialect)
    out: list[Token] = []
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        kind = "punct"
        j = i + 1
        if ch.isspace():
            kind = "ws"
            while j < n and sql[j].isspace():
                j += 1
        elif sql.startswith("--", i) or (clickhouse and ch == "#" and (j == n or sql[j] in " !")):
            kind = "comment"
            j = sql.find("\n", i)
            j = n if j < 0 else j
        elif sql.startswith("/*", i):
            kind, j = "comment", _block_comment_end(sql, i)
        elif ch == "'":
            prev = out[-1] if out else None
            escaped = prev is not None and prev.kind == "word" and prev.end == i and prev.text in ("e", "E")
            kind, j = "string", _quoted_end(sql, i, "'", clickhouse or escaped)
        elif ch == '"':
            kind, j = "ident", _quoted_end(sql, i, '"', clickhouse)
        elif ch == "`" and clickhouse:
            kind, j = "ident", _quoted_end(sql, i, "`", True)
        elif ch == "$" and (tag := _DOLLAR_TAG.match(sql, i)) and not (i and _is_ident(sql[i - 1])):
            kind = "string"
            j = sql.find(tag.group(), tag.end())
            j = n if j < 0 else j + len(tag.group())
        elif ch == ":":
            name = _PARAM_NAME.match(sql, j)
            if sql.startswith("::", i):
                j = i + 2
            elif name and not (i and _is_ident(sql[i - 1])) and not (name.end() < n and _is_ident(sql[name.end()])):
                kind, j = "param", name.end()
        elif ch.isalpha() or ch == "_":
            kind = "word"
            while j < n and _is_ident(sql[j]):
                j += 1
        elif ch.isdigit():
            kind = "number"
            while j < n and (_is_ident(sql[j]) or sql[j] == "."):
                j += 1
        out.append(Token(kind, i, j, sql[i:j]))
        i = j
    return out


def _is_word(token: Token, word: str) -> bool:
    return token.kind == "word" and token.text.upper() == word


def _is_punct(token: Token, text: str) -> bool:
    return token.kind == "punct" and token.text == text


def _is_name(token: Token) -> bool:
    return token.kind == "ident" or (token.kind == "word" and token.text.upper() not in _KEYWORDS)


def _chain_start(code: list[Token], k: int) -> int:
    """The first token of the dotted name ending at code[k] (`a.b."C"`), its parts touching their dots."""
    while (
        k >= 2
        and _is_punct(code[k - 1], ".")
        and _is_name(code[k - 2])
        and code[k - 2].end == code[k - 1].start
        and code[k - 1].end == code[k].start
    ):
        k -= 2
    return k


def _expr_start(code: list[Token], k: int) -> int | None:
    """The first token of the expression ending at code[k]: a dotted name, or a balanced `( … )` with an
    optional function name touching it, each optionally cast with `::type`. None when code[k] ends neither."""
    start = _operand_start(code, k)
    while start is not None and start >= 2 and _is_punct(code[start - 1], "::"):
        start = _operand_start(code, start - 2)
    return start


def _operand_start(code: list[Token], k: int) -> int | None:
    if _is_punct(code[k], ")"):
        depth = 0
        for p in range(k, -1, -1):
            if _is_punct(code[p], ")"):
                depth += 1
            elif _is_punct(code[p], "("):
                depth -= 1
                if depth == 0:
                    break
        else:
            return None
        if p and _is_name(code[p - 1]) and code[p - 1].end == code[p].start:
            return _chain_start(code, p - 1)
        return p
    if _is_name(code[k]):
        return _chain_start(code, k)
    return None


def _opens_condition(code: list[Token], k: int) -> bool:
    """Whether a condition may start at code[k]: at the start of the SQL, or after `(`, `,` or a word that
    introduces one. Anything else (`NOT`, an operator, a value) would bind to the rewritten predicate."""
    if k == 0:
        return True
    before = code[k - 1]
    if before.kind == "punct":
        return before.text in ("(", ",")
    return before.kind == "word" and before.text.upper() in _OPENS_CONDITION


def scan(sql: str, dialect: Dialect | None = None) -> list[ParamUse]:
    """Every `:name` parameter of `sql` outside literals, quoted names and comments, in order. `dialect` picks
    the lexing rules (see lex); None lexes standard SQL.

    An `IN` use whose `<expr>` is not a whole condition (it follows `NOT` or an operator) has an empty expr.
    Raises ParamError for a parameter inside the `<expr>` of an `IN` use."""
    code = [t for t in lex(sql, dialect) if t.kind not in _SKIPPED]
    uses = []
    for k, token in enumerate(code):
        if token.kind != "param":
            continue
        name = token.text[1:]
        if k and _is_word(code[k - 1], "IN"):
            at = k - 1
            negated = at > 0 and _is_word(code[at - 1], "NOT")
            if negated:
                at -= 1
            first = _expr_start(code, at - 1) if at else None
            if first is not None and not _opens_condition(code, first):
                first = None
            if first is None:
                uses.append(ParamUse(name, code[at].start, token.end, True, negated, ""))
            else:
                for inner in code[first:at]:
                    if inner.kind == "param":
                        raise ParamError(f"{inner.text} cannot be used inside the expression before IN :{name}")
                start, end = code[first].start, code[at - 1].end
                uses.append(ParamUse(name, start, token.end, True, negated, sql[start:end]))
            continue
        parenthesised = (
            k >= 2
            and _is_punct(code[k - 1], "(")
            and _is_word(code[k - 2], "IN")
            and k + 1 < len(code)
            and _is_punct(code[k + 1], ")")
        )
        uses.append(ParamUse(name, token.start, token.end, False, False, "", parenthesised))
    return uses


def translate(sql: str, types: dict[str, tuple[ValueType, bool]], dialect: Dialect) -> Translated:
    """`sql` with each `:name` written in the dialect's bind syntax. `types` maps a name to (type, multiple).

    A single value becomes a typed scalar. A multi-select is written `<expr> IN :name` or `<expr> NOT IN :name`
    and becomes a predicate that is TRUE when the bound list is empty. The text around the parameters passes
    through the dialect's escape_text. Raises ParamError for an undeclared name, a multi-select outside `IN`, in
    `IN (:name)` or after `NOT <expr>` or an operator, and a single value after `IN`.
    """
    parts: list[str] = []
    names: dict[str, None] = {}
    pos = 0
    for use in scan(sql, dialect):
        name = use.name
        if name not in types:
            raise ParamError(f"':{name}' is not a declared filter")
        value_type, multiple = types[name]
        if multiple:
            if use.parenthesised:
                raise ParamError(f"write IN :{name} without parentheses")
            if not use.in_list or not use.expr:
                raise ParamError(f"multi-select :{name} must be written <column> IN :{name}")
            rendered = dialect.in_list(dialect.escape_text(use.expr), name, value_type, use.negated)
        else:
            if use.in_list:
                raise ParamError(f":{name} is a single value; write = :{name}")
            rendered = dialect.scalar(name, value_type)
        parts.append(dialect.escape_text(sql[pos : use.start]))
        parts.append(rendered)
        names[name] = None
        pos = use.end
    parts.append(dialect.escape_text(sql[pos:]))
    return Translated("".join(parts), tuple(names))
