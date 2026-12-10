"""A store in a ClickHouse database, over the HTTP interface, written through an account that may write only there.

Needs the `clickhouse` extra: pip install "dashsmith[clickhouse]".
"""

from __future__ import annotations

import contextlib
import dataclasses
import itertools
import json
import logging
import secrets
import threading
import time
from collections.abc import Iterable, Iterator
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Any

from dashsmith.sources.clickhouse import error_text
from dashsmith.sql.dialects import ClickHouseDialect
from dashsmith.stores.base import (
    DOCS_TABLE,
    META_TABLE,
    ROW_ORDINAL,
    STAGING_PREFIX,
    Column,
    ColumnType,
    DatasetMeta,
    Store,
    StoreConfigError,
    StoreError,
    ViewRows,
    ViewTimeoutError,
    docs_now,
    table_name,
)
from dashsmith.stores.values import columns_of, decode

if TYPE_CHECKING:
    import httpx

    from dashsmith.sql.params import ValueType

log = logging.getLogger(__name__)

# A column whose values are all null so far has type None and is stored as String. JSON is stored as its text.
# Dates are Date32, which holds every date the store types as one (1900-2299); Date holds only 1970-2149.
SQL_TYPES: dict[ColumnType | None, str] = {
    "bool": "Bool",
    "int": "Int64",
    "float": "Float64",
    "string": "String",
    "date": "Date32",
    "json": "String",
    None: "String",
}

# Column types a row filter cannot bind its values as.
ROW_FILTER_UNFIT = frozenset({"bool", "json"})

# Result-format settings of every request: 64-bit integers and decimals are JSON numbers.
JSON_NUMBERS = {"output_format_json_quote_64bit_integers": "0", "output_format_json_quote_decimals": "0"}

TIMEOUT_CODE = "159"

_dialect = ClickHouseDialect()
quote = _dialect.quote


class _ServerError(StoreError):
    """ClickHouse refused a request or could not be reached; `code` is its exception code when it sent one."""

    def __init__(self, message: str, code: str | None = None):
        super().__init__(message)
        self.code = code


def _server_text(body: str) -> str:
    """The server's message: plain text, a JSON {"exception": ...} row or a ["<message>"] row."""
    lines = body.strip().splitlines()
    if lines:
        with contextlib.suppress(json.JSONDecodeError):
            last = json.loads(lines[-1])
            if isinstance(last, list) and len(last) == 1 and isinstance(last[0], str):
                return last[0][:2000]
    return error_text(body)


def _base_type(text: str) -> str:
    for wrapper in ("Nullable(", "LowCardinality("):
        while text.startswith(wrapper) and text.endswith(")"):
            text = text[len(wrapper) : -1]
    return text


def _value_type(type_name: str) -> ValueType | None:
    """The filter value type of a ClickHouse result column type, or None."""
    base = _base_type(type_name)
    if base.startswith(("Int", "UInt")) and base[-1].isdigit():
        return "int"
    if base.startswith(("Float", "Decimal")):
        return "float"
    if base in ("Date", "Date32"):
        return "date"
    if base == "String" or base.startswith("FixedString("):
        return "string"
    return None


def _cell(value: Any, type: ColumnType | None) -> Any:
    if value is None:
        return None
    if type == "float":
        return float(value)
    if type == "json":
        return json.dumps(value, default=str, ensure_ascii=False)
    return value


def _read(value: Any, type: ColumnType) -> Any:
    """A stored value as the JSON value it was written as; a float column's whole numbers read back as floats."""
    if type == "float" and isinstance(value, int) and not isinstance(value, bool):
        return float(value)
    return decode(value, type)


class _Loader:
    """Writes batches into a new table, creating it at the first key and widening its columns as values arrive."""

    def __init__(self, store: ClickHouseStore, table: str):
        self.store = store
        self.table = table
        self.columns: dict[str, ColumnType | None] = {}
        self.created = False
        self.row_count = 0

    def _alter(self, action: str) -> None:
        self.store._execute(f"ALTER TABLE {self.table} {action}", {"mutations_sync": "2"})

    def _insert(self, names: list[str], lines: Iterable[dict]) -> None:
        targets = ", ".join(quote(name) for name in [ROW_ORDINAL, *names])
        body = "".join(json.dumps(line, ensure_ascii=False) + "\n" for line in lines).encode()
        self.store._execute(f"INSERT INTO {self.table} ({targets}) FORMAT JSONEachRow", {"async_insert": "0"}, body)

    def _widen(self, name: str, old: ColumnType | None, new: ColumnType | None) -> None:
        column = quote(name)
        self._alter(f"MODIFY COLUMN {column} Nullable({SQL_TYPES[new]})")
        if new != "json":
            return
        # The column now holds each value's text; strings and dates still need JSON quotes, and non-finite floats
        # have no JSON form.
        if old in ("string", "date"):
            self._alter(f"UPDATE {column} = toJSONString({column}) WHERE {column} IS NOT NULL")
        elif old == "float":
            self._alter(f"UPDATE {column} = NULL WHERE {column} IN ('nan', '-nan', 'inf', '-inf')")

    def add(self, batch: list[dict]) -> None:
        if not batch:
            return
        columns = columns_of(batch, self.columns)
        if not columns:
            self.row_count += len(batch)
            return
        if not self.created:
            definitions = ", ".join(f"{quote(name)} Nullable({SQL_TYPES[type]})" for name, type in columns.items())
            ordinal = quote(ROW_ORDINAL)
            self.store._execute(
                f"CREATE TABLE {self.table} ({ordinal} UInt64, {definitions}) ENGINE = MergeTree ORDER BY {ordinal}"
            )
            self.created = True
            if self.row_count:
                # Rows without keys that arrived before the first key.
                self._insert([], ({ROW_ORDINAL: i} for i in range(self.row_count)))
        else:
            for name, type in columns.items():
                if name not in self.columns:
                    self._alter(f"ADD COLUMN {quote(name)} Nullable({SQL_TYPES[type]})")
                elif type != self.columns[name]:
                    self._widen(name, self.columns[name], type)
        self.columns = columns
        names = list(columns)
        self._insert(
            names,
            (
                {ROW_ORDINAL: self.row_count + i, **{name: _cell(row.get(name), columns[name]) for name in names}}
                for i, row in enumerate(batch)
            ),
        )
        self.row_count += len(batch)

    def stored_columns(self) -> tuple[Column, ...]:
        return tuple(Column(name, type or "string") for name, type in self.columns.items())


class ClickHouseStore(Store):
    """Options: host, database (both required), port (8123, or 8443 when secure), secure (false), user (default),
    password, max_execution_time (900 s, for each of the store's own requests).

    The account needs to create, alter, exchange, rename, drop, insert into and select from tables in `database`,
    which must exist. Each dataset is a MergeTree table there; the metadata of every dataset is one
    ReplacingMergeTree table, `_dashsmith_datasets`, read with FINAL. A refresh loads a staging table of its own
    (see _staging_table), then EXCHANGE TABLES (or RENAME TABLE for a new dataset) swaps it in at once, and the new
    metadata follows. Views run with readonly=2, so they read and may change their own settings but never write.

    Writes within one process take turns. Two processes writing one store each load their own staging table, and
    each write's version is unique (see _next_version), so a version never names two row sets; one writing process
    per store is still the setup to aim for, since the metadata of the last swap can lose to the other process's."""

    type = "clickhouse"
    requires = ("httpx", "clickhouse")
    dialect = ClickHouseDialect()
    supports_docs = True

    def __init__(
        self,
        name: str,
        url: str,
        *,
        user: str,
        password: str,
        database: str,
        max_execution_time: int = 900,
        transport: httpx.BaseTransport | None = None,
    ):
        super().__init__(name)
        try:
            import httpx
        except ImportError as exc:
            raise StoreConfigError(
                f"store '{name}': ClickHouse needs the clickhouse extra: pip install \"dashsmith[clickhouse]\""
            ) from exc
        self._httpx = httpx
        self.url = url
        self.database = database
        self.max_execution_time = max_execution_time
        self._client = httpx.Client(
            auth=(user, password), timeout=httpx.Timeout(max_execution_time + 60, connect=10), transport=transport
        )
        self._lock = threading.Lock()
        self._last_version = 0
        self._meta_table = self._qualified(META_TABLE)
        self._docs_table = self._qualified(DOCS_TABLE)
        self._docs_ready = False
        try:
            self._execute(
                f"CREATE TABLE IF NOT EXISTS {self._meta_table} (slug String, dataset String, attempted_at String, "
                "refreshed_at Nullable(String), duration_ms Nullable(Int64), source_hash String, "
                "error Nullable(String), row_count Nullable(Int64), columns String, version UInt64) "
                "ENGINE = ReplacingMergeTree(version) ORDER BY (slug, dataset)"
            )
        except StoreError as exc:
            self._client.close()
            raise StoreError(f"store '{name}' could not be opened: {exc}") from exc

    @classmethod
    def from_config(cls, name: str, options: dict[str, Any], *, root: Path, cache_dir: Path) -> ClickHouseStore:
        def text(key: str, default: str | None = None) -> str:
            value = options.get(key, default)
            if value is None or value == "":
                raise StoreConfigError(f"store '{name}': option '{key}' is required")
            if not isinstance(value, str):
                raise StoreConfigError(f"store '{name}': option '{key}' must be text")
            return value

        def number(key: str, default: int) -> int:
            value = options.get(key, default)
            if isinstance(value, bool) or not isinstance(value, int | str):
                raise StoreConfigError(f"store '{name}': option '{key}' must be a whole number")
            try:
                return int(value)
            except ValueError as exc:
                raise StoreConfigError(f"store '{name}': option '{key}' must be a whole number") from exc

        secure = options.get("secure", False)
        if not isinstance(secure, bool):
            raise StoreConfigError(f"store '{name}': option 'secure' must be true or false")
        host = text("host")
        database = text("database")
        port = number("port", 8443 if secure else 8123)
        return cls(
            name,
            f"{'https' if secure else 'http'}://{host}:{port}/",
            user=text("user", "default"),
            password=str(options.get("password") or ""),
            database=database,
            max_execution_time=number("max_execution_time", 900),
        )

    def _qualified(self, table: str) -> str:
        return f"{quote(self.database)}.{quote(table)}"

    # Requests

    def _send(
        self,
        sql: str,
        settings: dict[str, str] | None = None,
        body: bytes | None = None,
        *,
        stream: bool = False,
        timeout_s: float | None = None,
    ) -> httpx.Response:
        """The response to one statement; with `body`, the statement goes in the URL and `body` is its data. A
        refusal, or an error sent before the first row, raises _ServerError."""
        params = {"database": self.database, "max_execution_time": str(self.max_execution_time), **JSON_NUMBERS}
        params.update(settings or {})
        if body is None:
            content = sql.encode()
        else:
            params["query"] = sql
            content = body
        extra = {} if timeout_s is None else {"timeout": self._httpx.Timeout(timeout_s, connect=10)}
        request = self._client.build_request("POST", self.url, params=params, content=content, **extra)
        try:
            response = self._client.send(request, stream=stream)
        except self._httpx.TimeoutException as exc:
            raise _ServerError(f"ClickHouse did not answer in time: {exc}", TIMEOUT_CODE) from exc
        except self._httpx.HTTPError as exc:
            raise _ServerError(f"ClickHouse unreachable: {exc}") from exc
        code = response.headers.get("X-ClickHouse-Exception-Code")
        if response.status_code != 200 or code is not None:
            try:
                message = _server_text(response.read().decode(errors="replace"))
            finally:
                response.close()
            raise _ServerError(message or f"HTTP {response.status_code}", code)
        return response

    def _execute(self, sql: str, settings: dict[str, str] | None = None, body: bytes | None = None) -> None:
        self._send(sql, settings, body).close()

    def _query(self, sql: str, params: dict[str, Any] | None = None) -> list[dict]:
        """The rows of a small result, with `params` bound as `{name:Type}` query parameters."""
        settings = {"default_format": "JSONEachRow", **_dialect.bind(params or {}, {})}
        text = self._send(sql, settings).text
        return [json.loads(line) for line in text.splitlines() if line.strip()]

    def _lines(self, sql: str, settings: dict[str, str]) -> Iterator[Any]:
        """The JSON lines of a streamed result; the response closes when the iteration ends."""
        response = self._send(sql, settings, stream=True)
        try:
            for line in response.iter_lines():
                if not line:
                    continue
                try:
                    yield json.loads(line)
                except json.JSONDecodeError as exc:
                    raise _ServerError(f"unreadable response: {line[:2000]}") from exc
        except self._httpx.HTTPError as exc:
            raise _ServerError(f"ClickHouse unreachable: {exc}") from exc
        finally:
            response.close()

    # Reads

    def _meta(self, slug: str, dataset: str) -> DatasetMeta | None:
        found = self._query(
            "SELECT attempted_at, source_hash, refreshed_at, duration_ms, error, row_count, columns, version "
            f"FROM {self._meta_table} FINAL WHERE slug = {{slug:String}} AND dataset = {{dataset:String}}",
            {"slug": slug, "dataset": dataset},
        )
        if not found:
            return None
        row = found[0]
        return DatasetMeta(
            attempted_at=row["attempted_at"],
            source_hash=row["source_hash"],
            refreshed_at=row["refreshed_at"],
            duration_ms=row["duration_ms"],
            error=row["error"],
            row_count=row["row_count"],
            columns=tuple(Column(n, t) for n, t in json.loads(row["columns"] or "[]")),
            version=int(row["version"]),
        )

    def _rows(self, slug: str, dataset: str, columns: tuple[Column, ...]) -> list[dict]:
        """The stored rows in order. Each result row starts with its ordinal, so the one-element row ClickHouse
        writes for an error after the first rows never reads as data."""
        ordinal = quote(ROW_ORDINAL)
        selects = ", ".join([ordinal, *(quote(c.name) for c in columns)])
        sql = f"SELECT {selects} FROM {self._qualified(table_name(slug, dataset))} ORDER BY {ordinal}"
        rows = []
        settings = {"default_format": "JSONCompactEachRow", "http_write_exception_in_output_format": "1"}
        for record in self._lines(sql, settings):
            if not isinstance(record, list) or len(record) != len(columns) + 1:
                raise _ServerError(_server_text(json.dumps(record)))
            rows.append({c.name: _read(value, c.type) for c, value in zip(columns, record[1:], strict=True)})
        return rows

    def _snapshot(self, slug: str, dataset: str, *, with_rows: bool) -> tuple[DatasetMeta | None, list[dict] | None]:
        """The metadata and, with `with_rows`, the rows of one data version: the rows count when the metadata read
        after them still has the version read before them."""
        for _ in range(3):
            meta = self._meta(slug, dataset)
            if not with_rows or meta is None or meta.row_count is None:
                return meta, None
            if not meta.columns:
                return meta, [{} for _ in range(meta.row_count)]
            try:
                rows = self._rows(slug, dataset, meta.columns)
            except StoreError:
                after = self._meta(slug, dataset)
                if after is not None and after.version == meta.version:
                    raise
                continue
            after = self._meta(slug, dataset)
            if after is not None and after.version == meta.version:
                return meta, rows
        raise StoreError(f"dataset '{slug}/{dataset}' changed during each of three reads")

    def meta(self, slug: str, dataset: str) -> DatasetMeta | None:
        return self._snapshot(slug, dataset, with_rows=False)[0]

    def rows(self, slug: str, dataset: str) -> list[dict] | None:
        return self._snapshot(slug, dataset, with_rows=True)[1]

    def read(self, slug: str, dataset: str) -> dict[str, Any] | None:
        meta, rows = self._snapshot(slug, dataset, with_rows=True)
        if meta is None:
            return None
        entry = meta.entry()
        if rows is not None:
            entry["rows"] = rows
        return entry

    def shadowing_probes(self, name: str) -> list[str]:
        """The common probes, and WITH lists that mix ClickHouse's expression aliases with the shadowing CTE."""
        return [
            *super().shadowing_probes(name),
            f"WITH (SELECT 1) AS one SELECT count(*) AS n FROM {name} WHERE x >= one",
            f"WITH (SELECT count(*) FROM {name}) AS c SELECT c AS n",
        ]

    def run_view(self, sql: str, params: Any, *, max_rows: int, timeout_s: float, label: str) -> ViewRows:
        """The view with readonly=2, its `param_<name>` values, max_execution_time=`timeout_s` and at most
        `max_rows + 1` rows read (the server stops there too, with result_overflow_mode=break). The server holds the
        result until the query ends (wait_end_of_query), so an error arrives as an error, never after rows."""
        settings = {
            **(params or {}),
            "default_format": "JSONCompactEachRowWithNamesAndTypes",
            "readonly": "2",
            "max_execution_time": str(timeout_s if timeout_s % 1 else int(timeout_s)),
            "max_result_rows": str(max_rows + 1),
            "result_overflow_mode": "break",
            "log_comment": f"dashsmith:{label}",
            "wait_end_of_query": "1",
        }
        try:
            with contextlib.closing(self._lines(f"/* dashsmith:{label} */\n{sql}", settings)) as lines:
                head = list(itertools.islice(lines, 2))
                records = list(itertools.islice(lines, max_rows + 1))
        except _ServerError as exc:
            if exc.code == TIMEOUT_CODE:
                raise ViewTimeoutError(f"view timed out after {timeout_s:g} s") from exc
            raise
        if len(head) != 2:
            raise StoreError("unreadable response: no column names and types")
        names, types = head
        rows = [dict(zip(names, record, strict=True)) for record in records[:max_rows]]
        return ViewRows(rows, len(records) > max_rows, tuple(_value_type(t) for t in types))

    # Writes

    def _exists(self, table: str) -> bool:
        found = self._query(f"EXISTS TABLE {self._qualified(table)}")
        return bool(found and found[0].get("result"))

    def _put_meta(self, slug: str, dataset: str, meta: DatasetMeta) -> None:
        row = {
            "slug": slug,
            "dataset": dataset,
            "attempted_at": meta.attempted_at,
            "refreshed_at": meta.refreshed_at,
            "duration_ms": meta.duration_ms,
            "source_hash": meta.source_hash,
            "error": meta.error,
            "row_count": meta.row_count,
            "columns": json.dumps([[c.name, c.type] for c in meta.columns]),
            "version": meta.version,
        }
        self._execute(
            f"INSERT INTO {self._meta_table} ({', '.join(row)}) FORMAT JSONEachRow",
            {"async_insert": "0"},
            (json.dumps(row, ensure_ascii=False) + "\n").encode(),
        )

    @staticmethod
    def _staging_prefix(slug: str, dataset: str) -> str:
        """The start of every staging table name of the dataset: STAGING_PREFIX and a hash of its slug and name."""
        return f"{STAGING_PREFIX}{sha256(f'{slug}/{dataset}'.encode()).hexdigest()[:10]}_"

    def _staging_table(self, slug: str, dataset: str) -> str:
        """A staging table name of one write: the dataset's prefix and a random part, 38 bytes in all, so two
        processes writing the same dataset never load into one table."""
        return self._staging_prefix(slug, dataset) + secrets.token_hex(4)

    def _next_version(self, previous: DatasetMeta | None) -> int:
        """A version for a write, after `previous`'s and after every version this store gave before: the clock in
        microseconds, shifted left 10 bits with 10 random bits below, so two processes do not draw the same one."""
        stamp = (time.time_ns() // 1000) << 10 | secrets.randbelow(1024)
        version = max(stamp, (previous.version if previous else 0) + 1, self._last_version + 1)
        self._last_version = version
        return version

    def _write(
        self, slug: str, dataset: str, rows: Iterable[list[dict]] | None, finish, *, bump: bool = True
    ) -> DatasetMeta:
        """Load `rows` (when given) into a staging table of this write, swap it in, then store the metadata that
        `finish(previous, loader)` returns, with a new version when `bump`, drawn after the swap. Any exception
        undoes the swap, drops the staging table and propagates; a ClickHouse error, or a value that cannot be
        encoded, propagates as a StoreError."""
        live = self._qualified(table_name(slug, dataset))
        staging = self._qualified(self._staging_table(slug, dataset))
        with self._lock:
            undo: str | None = None
            try:
                loader = None
                if rows is not None:
                    loader = _Loader(self, staging)
                    for batch in rows:
                        loader.add(batch)
                previous = self._meta(slug, dataset)
                meta = finish(previous, loader)
                if loader is not None:
                    exists = self._exists(table_name(slug, dataset))
                    if loader.created and exists:
                        self._execute(f"EXCHANGE TABLES {staging} AND {live}")
                        undo = f"EXCHANGE TABLES {staging} AND {live}"
                    elif loader.created:
                        self._execute(f"RENAME TABLE {staging} TO {live}")
                        undo = f"RENAME TABLE {live} TO {staging}"
                    elif exists:
                        # No rows and no columns: the dataset has no table. The old one waits as staging until
                        # the metadata is stored.
                        self._execute(f"RENAME TABLE {live} TO {staging}")
                        undo = f"RENAME TABLE {staging} TO {live}"
                if bump:
                    meta = dataclasses.replace(meta, version=self._next_version(previous))
                self._put_meta(slug, dataset, meta)
            except BaseException as exc:
                if undo is not None:
                    with contextlib.suppress(Exception):
                        self._execute(undo)
                if rows is not None:
                    with contextlib.suppress(Exception):
                        self._execute(f"DROP TABLE IF EXISTS {staging}")
                if isinstance(exc, _ServerError | UnicodeError):
                    raise StoreError(f"dataset '{slug}/{dataset}' could not be stored: {exc}") from exc
                raise
            if rows is not None:
                try:
                    self._execute(f"DROP TABLE IF EXISTS {staging}")
                except StoreError as exc:
                    log.warning("dataset '%s/%s': the previous rows stay in its staging table: %s", slug, dataset, exc)
            return meta

    def replace(
        self,
        slug: str,
        dataset: str,
        batches: Iterable[list[dict]],
        *,
        attempted_at: str,
        source_hash: str,
        started: float,
        required_columns: frozenset[str] = frozenset(),
    ) -> DatasetMeta:
        def finish(previous: DatasetMeta | None, loader: _Loader) -> DatasetMeta:
            if loader.row_count:
                missing = sorted(required_columns - loader.columns.keys())
                if missing:
                    raise StoreError(f"dataset '{slug}/{dataset}' has no column {missing[0]!r}")
                for name in sorted(required_columns):
                    if loader.columns[name] in ROW_FILTER_UNFIT:
                        raise StoreError(
                            f"dataset '{slug}/{dataset}' stores column {name!r} as {loader.columns[name]}; "
                            "a row-filtered column holds ints, floats, strings or dates"
                        )
            return DatasetMeta(
                attempted_at=attempted_at,
                source_hash=source_hash,
                refreshed_at=attempted_at,
                duration_ms=int((time.monotonic() - started) * 1000),
                error=None,
                row_count=loader.row_count,
                columns=loader.stored_columns(),
            )

        return self._write(slug, dataset, batches, finish)

    def record_failure(self, slug: str, dataset: str, *, attempted_at: str, error: str) -> None:
        def finish(previous: DatasetMeta | None, loader: None) -> DatasetMeta:
            if previous is None:
                return DatasetMeta(attempted_at=attempted_at, error=error)
            return dataclasses.replace(previous, attempted_at=attempted_at, error=error)

        self._write(slug, dataset, None, finish, bump=False)

    def restore(self, slug: str, dataset: str, meta: DatasetMeta, rows: list[dict] | None) -> None:
        def finish(previous: DatasetMeta | None, loader: _Loader | None) -> DatasetMeta:
            if loader is None:
                return meta
            return dataclasses.replace(meta, row_count=loader.row_count, columns=loader.stored_columns())

        self._write(slug, dataset, None if rows is None else [rows], finish)

    def drop(self, slug: str, dataset: str) -> None:
        """Remove the dataset's table, its metadata and any staging table of it a stopped write left behind."""
        table = table_name(slug, dataset)
        with self._lock:
            left = self._query(
                "SELECT name FROM system.tables "
                "WHERE database = {database:String} AND startsWith(name, {prefix:String})",
                {"database": self.database, "prefix": self._staging_prefix(slug, dataset)},
            )
            for found in left:
                self._execute(f"DROP TABLE IF EXISTS {self._qualified(found['name'])}")
            self._execute(f"DROP TABLE IF EXISTS {self._qualified(table)}")
            self._execute(
                f"ALTER TABLE {self._meta_table} DELETE WHERE slug = {{slug:String}} AND dataset = {{dataset:String}}",
                {"mutations_sync": "2", **_dialect.bind({"slug": slug, "dataset": dataset}, {})},
            )

    # Documents

    def _docs_ensure(self) -> None:
        """Create the documents table on first use. Called with the lock held."""
        if not self._docs_ready:
            self._execute(
                f"CREATE TABLE IF NOT EXISTS {self._docs_table} (kind String, key String, "
                "updated_at DateTime64(6, 'UTC'), body String) "
                "ENGINE = ReplacingMergeTree(updated_at) ORDER BY (kind, key)"
            )
            self._docs_ready = True

    def docs_put(self, kind: str, key: str, body: dict) -> None:
        stamp = docs_now().replace("T", " ").removesuffix("+00:00")
        row = {"kind": kind, "key": key, "updated_at": stamp, "body": json.dumps(body)}
        with self._lock:
            self._docs_ensure()
            self._execute(
                f"INSERT INTO {self._docs_table} (kind, key, updated_at, body) FORMAT JSONEachRow",
                {"async_insert": "0"},
                (json.dumps(row, ensure_ascii=False) + "\n").encode(),
            )

    def docs_get(self, kind: str, key: str) -> dict | None:
        with self._lock:
            self._docs_ensure()
        found = self._query(
            f"SELECT body FROM {self._docs_table} FINAL WHERE kind = {{kind:String}} AND key = {{key:String}}",
            {"kind": kind, "key": key},
        )
        return json.loads(found[0]["body"]) if found else None

    def docs_list(self, kind: str, prefix: str = "") -> list[tuple[str, str]]:
        with self._lock:
            self._docs_ensure()
        found = self._query(
            f"SELECT key, toString(updated_at) AS updated_at FROM {self._docs_table} FINAL "
            "WHERE kind = {kind:String} AND startsWith(key, {prefix:String}) ORDER BY updated_at DESC, key DESC",
            {"kind": kind, "prefix": prefix},
        )
        return [(row["key"], row["updated_at"].replace(" ", "T") + "+00:00") for row in found]

    def docs_delete(self, kind: str, key: str) -> None:
        with self._lock:
            self._docs_ensure()
            self._execute(
                f"DELETE FROM {self._docs_table} WHERE kind = {{kind:String}} AND key = {{key:String}}",
                {"mutations_sync": "2", **_dialect.bind({"kind": kind, "key": key}, {})},
            )

    def close(self) -> None:
        """Close the HTTP client once a write in progress has finished."""
        with self._lock:
            self._client.close()
