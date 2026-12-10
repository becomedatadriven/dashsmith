"""A store in a Postgres schema, through psycopg 3, written through an account that may write only there.

Needs the `postgres` extra: pip install "dashsmith[postgres]".
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import math
import threading
import time
from collections.abc import Iterable, Iterator
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Any

from dashsmith.sources.base import option
from dashsmith.sources.postgres import connect, connection_options
from dashsmith.sql.dialects import PostgresDialect
from dashsmith.stores.base import (
    DOCS_TABLE,
    META_TABLE,
    ROW_ORDINAL,
    STAGING_SUFFIX,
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
    from dashsmith.sql.params import ValueType

# A column whose values are all null so far has type None and is stored as text. JSON is `json`, not `jsonb`, so
# objects keep their key order.
SQL_TYPES: dict[ColumnType | None, str] = {
    "bool": "boolean",
    "int": "bigint",
    "float": "double precision",
    "string": "text",
    "date": "date",
    "json": "json",
    None: "text",
}

# Column types a row filter cannot bind its values as.
ROW_FILTER_UNFIT = frozenset({"bool", "json"})

# Result column types by type OID, as views report them to filters.
VALUE_TYPES: dict[int, ValueType] = {
    20: "int",  # int8
    21: "int",  # int2
    23: "int",  # int4
    700: "float",  # float4
    701: "float",  # float8
    1700: "float",  # numeric
    1082: "date",
    25: "string",  # text
    1043: "string",  # varchar
    1042: "string",  # bpchar
    19: "string",  # name
}

# Idle reading connections kept open for the next read.
MAX_IDLE_READERS = 4

_dialect = PostgresDialect()
#: A quoted identifier, with `%` doubled: every statement of the store is sent with parameters, even none.
quote = _dialect.quote


def _plain_quote(name: str) -> str:
    """A quoted identifier as a setting's value holds it, `%` left single."""
    return '"' + name.replace('"', '""') + '"'


def create_table_sql(table: str, columns: dict[str, ColumnType | None]) -> str:
    """The CREATE TABLE of a staging table: the row ordinal, then each column in order."""
    definitions = "".join(f", {quote(name)} {SQL_TYPES[type]}" for name, type in columns.items())
    return f"CREATE TABLE {table} ({quote(ROW_ORDINAL)} bigint NOT NULL{definitions})"


def alter_type_sql(table: str, name: str, old: ColumnType | None, new: ColumnType | None) -> str:
    """The ALTER TABLE that widens a column from `old` to `new`, converting the values it holds. A json column
    holds each value as JSON; non-finite floats have no JSON form and become null."""
    column = quote(name)
    target = SQL_TYPES[new]
    if old is None:
        using = f"NULL::{target}"
    elif new == "json" and old == "float":
        infinite = ", ".join(f"'{v}'::double precision" for v in ("NaN", "Infinity", "-Infinity"))
        using = f"CASE WHEN {column} IN ({infinite}) THEN NULL ELSE to_json({column}) END"
    elif new == "json":
        using = f"to_json({column})"
    elif old == "date":
        using = f"to_char({column}, 'YYYY-MM-DD')"
    else:
        using = f"{column}::{target}"
    return f"ALTER TABLE {table} ALTER COLUMN {column} TYPE {target} USING {using}"


def _finite(value: Any) -> Any:
    """The value with every non-finite float in it, at any depth, as null: JSON has no form for them."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {key: _finite(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_finite(item) for item in value]
    return value


def _cell(value: Any, type: ColumnType | None) -> Any:
    if value is None:
        return None
    if type == "float":
        return float(value)
    if type == "json":
        return json.dumps(_finite(value), default=str, ensure_ascii=False, allow_nan=False)
    return value


def _value_type(type_code: int) -> ValueType | None:
    return VALUE_TYPES.get(type_code)


class _Loader:
    """Writes batches into a new table with COPY, creating it at the first key and widening its columns as values
    arrive."""

    def __init__(self, cur: Any, table: str):
        self.cur = cur
        self.table = table
        self.columns: dict[str, ColumnType | None] = {}
        self.created = False
        self.row_count = 0

    def add(self, batch: list[dict]) -> None:
        if not batch:
            return
        columns = columns_of(batch, self.columns)
        if not columns:
            self.row_count += len(batch)
            return
        if not self.created:
            self.cur.execute(create_table_sql(self.table, columns), {})
            self.created = True
            if self.row_count:
                # Rows without keys that arrived before the first key.
                self.cur.execute(
                    f"INSERT INTO {self.table} ({quote(ROW_ORDINAL)}) SELECT generate_series(0, %(last)s)",
                    {"last": self.row_count - 1},
                )
        else:
            for name, type in columns.items():
                if name not in self.columns:
                    self.cur.execute(f"ALTER TABLE {self.table} ADD COLUMN {quote(name)} {SQL_TYPES[type]}", {})
                elif type != self.columns[name]:
                    self.cur.execute(alter_type_sql(self.table, name, self.columns[name], type), {})
        self.columns = columns
        names = list(columns)
        targets = ", ".join(quote(name) for name in [ROW_ORDINAL, *names])
        # COPY takes no parameters, so its text carries each `%` once.
        statement = f"COPY {self.table} ({targets}) FROM STDIN".replace("%%", "%")
        with self.cur.copy(statement) as copy:
            for i, row in enumerate(batch):
                copy.write_row((self.row_count + i, *(_cell(row.get(name), columns[name]) for name in names)))
        self.row_count += len(batch)

    def stored_columns(self) -> tuple[Column, ...]:
        return tuple(Column(name, type or "string") for name, type in self.columns.items())


class PostgresStore(Store):
    """Options: the Postgres source's connection options (dsn, or host, port, dbname, user, password, sslmode),
    schema (required), statement_timeout (900 s, for each of the store's own statements).

    The account needs USAGE and CREATE on `schema`, which must exist. Each dataset is a table there; the metadata
    of every dataset is one table, `_dashsmith_datasets`. A refresh, in one transaction, loads a staging table with
    COPY, drops the dataset's table, renames the staging table in its place and upserts the metadata, so readers
    see the previous rows and metadata until it commits. Writers of one dataset take a transaction-level advisory
    lock, so two processes never write it at once. Views run on a connection of their own, in a READ ONLY
    transaction with statement_timeout and search_path set to `schema`."""

    type = "postgres"
    requires = ("psycopg", "postgres")
    dialect = PostgresDialect()
    supports_docs = True

    def __init__(self, name: str, conninfo: str, params: dict[str, Any], *, schema: str, statement_timeout: int):
        super().__init__(name)
        try:
            import psycopg
        except ImportError as exc:  # pragma: no cover - depends on the install
            raise StoreConfigError(
                f"store '{name}': Postgres needs the postgres extra: pip install \"dashsmith[postgres]\""
            ) from exc
        self._psycopg = psycopg
        self.conninfo = conninfo
        self.params = params
        self.schema = schema
        self.statement_timeout = statement_timeout
        self._lock = threading.Lock()
        self._idle: list[Any] = []
        self._idle_lock = threading.Lock()
        self._writer: Any = None
        self._meta_table = self._qualified(META_TABLE)
        self._docs_table = self._qualified(DOCS_TABLE)
        self._docs_ready = False
        try:
            with self._lock:
                self._transaction(
                    lambda cur: cur.execute(
                        f"CREATE TABLE IF NOT EXISTS {self._meta_table} (slug text, dataset text, "
                        "attempted_at text NOT NULL, refreshed_at text, duration_ms bigint, source_hash text NOT NULL, "
                        "error text, row_count bigint, columns text NOT NULL, version bigint NOT NULL, "
                        "PRIMARY KEY (slug, dataset))",
                        {},
                    )
                )
        except psycopg.errors.UniqueViolation:
            pass  # another process created the table at the same moment
        except psycopg.Error as exc:
            self._close_writer()
            raise StoreError(f"store '{name}' could not be opened: {str(exc).strip()}") from exc

    @classmethod
    def from_config(cls, name: str, options: dict[str, Any], *, root: Path, cache_dir: Path) -> PostgresStore:
        conninfo, params = connection_options(name, options, kind="store", error=StoreConfigError)
        return cls(
            name,
            conninfo,
            params,
            schema=option(options, "schema", name, kind="store", error=StoreConfigError),
            statement_timeout=option(
                options, "statement_timeout", name, default=900, cast=int, kind="store", error=StoreConfigError
            ),
        )

    def _qualified(self, table: str) -> str:
        return f"{quote(self.schema)}.{quote(table)}"

    # Connections

    def _settings(self, cur: Any, label: str, timeout_ms: int, **extra: str) -> None:
        """application_name, statement_timeout and the `extra` settings for the current transaction only."""
        settings = {"application_name": f"dashsmith:{label}"[:63], "statement_timeout": str(timeout_ms), **extra}
        for key, value in settings.items():
            cur.execute("SELECT set_config(%s, %s, true)", (key, value))

    def _transaction(self, work, may_retry=lambda: True) -> Any:
        """`work(cursor)` in one transaction on the writer connection, committed when it returns and rolled back
        when it raises. A connection the server has closed (a restart, a failover, a pooler's idle timeout) is
        opened again and `work` run once more, when `may_retry()` says it can be and the COMMIT was not sent: a
        connection lost during COMMIT leaves unknown whether it committed. The transaction never times out while
        idle, so a source pausing between batches does not end it. Called with the writer lock held."""
        for attempt in range(2):
            committing = False
            if self._writer is None or self._writer.closed:
                self._writer = self._connect()
            conn = self._writer
            try:
                with conn.cursor() as cur:
                    self._settings(
                        cur,
                        f"store/{self.name}",
                        self.statement_timeout * 1000,
                        idle_in_transaction_session_timeout="0",
                    )
                    result = work(cur)
                committing = True
                conn.commit()
                return result
            except BaseException as exc:
                with contextlib.suppress(Exception):
                    conn.rollback()
                broken = conn.broken
                if broken:
                    self._close_writer()
                retry = attempt == 0 and broken and not committing and may_retry()
                if retry and isinstance(exc, self._psycopg.OperationalError):
                    continue
                raise
        raise AssertionError("unreachable")  # pragma: no cover

    def _connect(self) -> Any:
        """A new connection of the store's own, named `dashsmith:store/<name>` in pg_stat_activity."""
        return connect(self.conninfo, self.params, application_name=f"dashsmith:store/{self.name}"[:63])

    def _close_writer(self) -> None:
        if self._writer is not None:
            with contextlib.suppress(Exception):
                self._writer.close()
            self._writer = None

    @contextlib.contextmanager
    def _reader(self) -> Iterator[Any]:
        """A read-only connection from the idle ones, or a new one; it goes back to them unless it broke."""
        with self._idle_lock:
            conn = self._idle.pop() if self._idle else None
        if conn is None or conn.closed:
            conn = self._connect()
            conn.read_only = True
        try:
            yield conn
        finally:
            with contextlib.suppress(Exception):
                conn.rollback()
            if conn.closed or conn.broken:
                conn.close()
            else:
                with self._idle_lock:
                    keep = len(self._idle) < MAX_IDLE_READERS
                    if keep:
                        self._idle.append(conn)
                if not keep:
                    conn.close()

    # Reads

    def _meta(self, cur: Any, slug: str, dataset: str) -> DatasetMeta | None:
        cur.execute(
            "SELECT attempted_at, source_hash, refreshed_at, duration_ms, error, row_count, columns, version "
            f"FROM {self._meta_table} WHERE slug = %(slug)s AND dataset = %(dataset)s",
            {"slug": slug, "dataset": dataset},
        )
        row = cur.fetchone()
        if row is None:
            return None
        attempted_at, source_hash, refreshed_at, duration_ms, error, row_count, columns, version = row
        return DatasetMeta(
            attempted_at=attempted_at,
            source_hash=source_hash,
            refreshed_at=refreshed_at,
            duration_ms=duration_ms,
            error=error,
            row_count=row_count,
            columns=tuple(Column(n, t) for n, t in json.loads(columns or "[]")),
            version=version,
        )

    def _rows(self, cur: Any, slug: str, dataset: str, columns: tuple[Column, ...]) -> list[dict]:
        ordinal = quote(ROW_ORDINAL)
        # json columns read as their text, which decode parses: psycopg would parse a JSON string to a str first.
        selects = ", ".join(f"{quote(c.name)}::text" if c.type == "json" else quote(c.name) for c in columns)
        cur.execute(f"SELECT {selects} FROM {self._qualified(table_name(slug, dataset))} ORDER BY {ordinal}", {})
        return [
            {c.name: decode(value, c.type) for c, value in zip(columns, record, strict=True)}
            for record in cur.fetchall()
        ]

    def _snapshot(self, slug: str, dataset: str, *, with_rows: bool) -> tuple[DatasetMeta | None, list[dict] | None]:
        """The metadata and, with `with_rows`, the rows of one data version."""
        for attempt in range(2):
            conn = None
            try:
                with self._reader() as conn:
                    return self._snapshot_on(conn, slug, dataset, with_rows=with_rows)
            except self._psycopg.OperationalError as exc:
                # A pooled connection the server has closed fails its first statement. The other idle ones were
                # most likely closed with it (a restart, a failover): drop them all and read again, once, on a new
                # connection.
                if attempt == 0 and conn is not None and conn.broken:
                    self._drop_idle()
                    continue
                raise StoreError(f"dataset '{slug}/{dataset}' could not be read: {str(exc).strip()}") from exc
            except self._psycopg.Error as exc:
                raise StoreError(f"dataset '{slug}/{dataset}' could not be read: {str(exc).strip()}") from exc
        raise AssertionError("unreachable")  # pragma: no cover

    def _snapshot_on(
        self, conn: Any, slug: str, dataset: str, *, with_rows: bool
    ) -> tuple[DatasetMeta | None, list[dict] | None]:
        """The snapshot read on one connection. Each statement reads the latest commit, so the rows count when the
        metadata read after them still has the version read before them."""
        for _ in range(3):
            with conn.cursor() as cur:
                self._settings(cur, f"store/{self.name}", self.statement_timeout * 1000)
                meta = self._meta(cur, slug, dataset)
                if not with_rows or meta is None or meta.row_count is None:
                    return meta, None
                if not meta.columns:
                    return meta, [{} for _ in range(meta.row_count)]
                try:
                    rows = self._rows(cur, slug, dataset, meta.columns)
                except self._psycopg.Error:
                    conn.rollback()
                    self._settings(cur, f"store/{self.name}", self.statement_timeout * 1000)
                    after = self._meta(cur, slug, dataset)
                    if after is not None and after.version == meta.version:
                        raise
                    conn.rollback()
                    continue
                after = self._meta(cur, slug, dataset)
            conn.rollback()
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

    def run_view(self, sql: str, params: Any, *, max_rows: int, timeout_s: float, label: str) -> ViewRows:
        """The view on a connection opened for it and closed after, in a READ ONLY transaction with
        statement_timeout = `timeout_s` and search_path = the store's schema, reading at most `max_rows + 1` rows.
        It goes through the extended protocol, which takes one statement. `params` is always passed, so a `%%` in
        the text reads as `%`."""
        psycopg = self._psycopg
        try:
            conn = connect(self.conninfo, self.params)
        except psycopg.Error as exc:
            raise StoreError(str(exc).strip()) from exc
        conn.read_only = True
        try:
            with conn.cursor() as cur:
                self._settings(cur, label, max(1, int(timeout_s * 1000)), search_path=_plain_quote(self.schema))
                records: list[tuple] = []
                for record in cur.stream(
                    f"/* dashsmith:{_dialect.escape_text(label)} */\n{sql}", params or {}, binary=True
                ):
                    records.append(record)
                    if len(records) > max_rows:
                        break
                description = cur.description or []
        except psycopg.errors.QueryCanceled as exc:
            raise ViewTimeoutError(f"view timed out after {timeout_s:g} s") from exc
        except psycopg.Error as exc:
            raise StoreError(str(exc).strip()) from exc
        finally:
            conn.close()
        names = [d.name for d in description]
        rows = [dict(zip(names, record, strict=True)) for record in records[:max_rows]]
        return ViewRows(rows, len(records) > max_rows, tuple(_value_type(d.type_code) for d in description))

    # Writes

    def _lock_dataset(self, cur: Any, table: str) -> None:
        """Hold the dataset's advisory lock until the transaction ends."""
        key = int.from_bytes(sha256(f"dashsmith/{self.schema}/{table}".encode()).digest()[:8], "big", signed=True)
        cur.execute("SELECT pg_advisory_xact_lock(%(key)s)", {"key": key})

    def _put_meta(self, cur: Any, slug: str, dataset: str, meta: DatasetMeta) -> None:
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
        updates = ", ".join(f"{key} = EXCLUDED.{key}" for key in row if key not in ("slug", "dataset"))
        cur.execute(
            f"INSERT INTO {self._meta_table} ({', '.join(row)}) VALUES ({', '.join(f'%({k})s' for k in row)}) "
            f"ON CONFLICT (slug, dataset) DO UPDATE SET {updates}",
            row,
        )

    def _write(self, slug: str, dataset: str, rows: Iterable[list[dict]] | None, finish) -> DatasetMeta:
        """In one transaction: load `rows` (when given) into the staging table, swap it in and store the metadata
        that `finish(previous, loader)` returns. Any exception rolls it all back and propagates; a Postgres error,
        or a value that cannot be encoded, propagates as a StoreError. A closed connection is retried only while
        nothing has been read from `rows`, which a source streams once."""
        table = table_name(slug, dataset)
        live = self._qualified(table)
        staging = self._qualified(table + STAGING_SUFFIX)
        started = False

        def tracked() -> Iterator[list[dict]]:
            nonlocal started
            started = True
            yield from rows or ()

        batches = tracked()

        def work(cur: Any) -> DatasetMeta:
            self._lock_dataset(cur, table)
            loader = None
            if rows is not None:
                cur.execute(f"DROP TABLE IF EXISTS {staging}", {})
                loader = _Loader(cur, staging)
                for batch in batches:
                    loader.add(batch)
            meta = finish(self._meta(cur, slug, dataset), loader)
            if loader is not None:
                cur.execute(f"DROP TABLE IF EXISTS {live}", {})
                if loader.created:
                    cur.execute(f"ALTER TABLE {staging} RENAME TO {quote(table)}", {})
            self._put_meta(cur, slug, dataset, meta)
            return meta

        with self._lock:
            try:
                return self._transaction(work, may_retry=lambda: not started)
            except (self._psycopg.Error, UnicodeError) as exc:
                raise StoreError(f"dataset '{slug}/{dataset}' could not be stored: {str(exc).strip()}") from exc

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
                version=(previous.version if previous else 0) + 1,
            )

        return self._write(slug, dataset, batches, finish)

    def record_failure(self, slug: str, dataset: str, *, attempted_at: str, error: str) -> None:
        def finish(previous: DatasetMeta | None, loader: None) -> DatasetMeta:
            if previous is None:
                return DatasetMeta(attempted_at=attempted_at, error=error)
            return dataclasses.replace(previous, attempted_at=attempted_at, error=error)

        self._write(slug, dataset, None, finish)

    def restore(self, slug: str, dataset: str, meta: DatasetMeta, rows: list[dict] | None) -> None:
        def finish(previous: DatasetMeta | None, loader: _Loader | None) -> DatasetMeta:
            restored = dataclasses.replace(meta, version=(previous.version if previous else 0) + 1)
            if loader is None:
                return restored
            return dataclasses.replace(restored, row_count=loader.row_count, columns=loader.stored_columns())

        self._write(slug, dataset, None if rows is None else [rows], finish)

    def drop(self, slug: str, dataset: str) -> None:
        table = table_name(slug, dataset)

        def work(cur: Any) -> None:
            self._lock_dataset(cur, table)
            cur.execute(f"DROP TABLE IF EXISTS {self._qualified(table + STAGING_SUFFIX)}", {})
            cur.execute(f"DROP TABLE IF EXISTS {self._qualified(table)}", {})
            cur.execute(
                f"DELETE FROM {self._meta_table} WHERE slug = %(slug)s AND dataset = %(dataset)s",
                {"slug": slug, "dataset": dataset},
            )

        with self._lock:
            try:
                self._transaction(work)
            except self._psycopg.Error as exc:
                raise StoreError(f"dataset '{slug}/{dataset}' could not be dropped: {str(exc).strip()}") from exc

    # Documents

    def _docs_ensure(self) -> None:
        """Create the documents table on first use. Called with the writer lock held."""
        if self._docs_ready:
            return
        try:
            self._transaction(
                lambda cur: cur.execute(
                    f"CREATE TABLE IF NOT EXISTS {self._docs_table} (kind text, key text, "
                    "updated_at text NOT NULL, body text NOT NULL, PRIMARY KEY (kind, key))",
                    {},
                )
            )
        except self._psycopg.errors.UniqueViolation:
            pass  # another process created the table at the same moment
        self._docs_ready = True

    def _docs_write(self, work, what: str) -> None:
        """`work(cursor)` in one transaction on the writer connection."""
        try:
            with self._lock:
                self._docs_ensure()
                self._transaction(work)
        except self._psycopg.Error as exc:
            raise StoreError(f"{what} could not be stored: {str(exc).strip()}") from exc

    def _docs_read(self, sql: str, params: dict[str, Any], what: str) -> list[tuple]:
        """The rows of one read of the documents table, on a reading connection."""
        if not self._docs_ready:
            try:
                with self._lock:
                    self._docs_ensure()
            except self._psycopg.Error as exc:
                raise StoreError(f"{what} could not be read: {str(exc).strip()}") from exc
        for attempt in range(2):
            conn = None
            try:
                with self._reader() as conn, conn.cursor() as cur:
                    self._settings(cur, f"store/{self.name}", self.statement_timeout * 1000)
                    cur.execute(sql, params)
                    return cur.fetchall()
            except self._psycopg.OperationalError as exc:
                if attempt == 0 and conn is not None and conn.broken:
                    self._drop_idle()
                    continue
                raise StoreError(f"{what} could not be read: {str(exc).strip()}") from exc
            except self._psycopg.Error as exc:
                raise StoreError(f"{what} could not be read: {str(exc).strip()}") from exc
        raise AssertionError("unreachable")  # pragma: no cover

    def docs_put(self, kind: str, key: str, body: dict) -> None:
        row = {"kind": kind, "key": key, "updated_at": docs_now(), "body": json.dumps(body)}
        self._docs_write(
            lambda cur: cur.execute(
                f"INSERT INTO {self._docs_table} (kind, key, updated_at, body) "
                "VALUES (%(kind)s, %(key)s, %(updated_at)s, %(body)s) "
                "ON CONFLICT (kind, key) DO UPDATE SET updated_at = EXCLUDED.updated_at, body = EXCLUDED.body",
                row,
            ),
            f"document {kind}/{key}",
        )

    def docs_get(self, kind: str, key: str) -> dict | None:
        rows = self._docs_read(
            f"SELECT body FROM {self._docs_table} WHERE kind = %(kind)s AND key = %(key)s",
            {"kind": kind, "key": key},
            f"document {kind}/{key}",
        )
        return json.loads(rows[0][0]) if rows else None

    def docs_list(self, kind: str, prefix: str = "") -> list[tuple[str, str]]:
        rows = self._docs_read(
            f"SELECT key, updated_at FROM {self._docs_table} "
            "WHERE kind = %(kind)s AND starts_with(key, %(prefix)s) ORDER BY updated_at DESC, key DESC",
            {"kind": kind, "prefix": prefix},
            f"documents of {kind}",
        )
        return [(key, updated_at) for key, updated_at in rows]

    def docs_delete(self, kind: str, key: str) -> None:
        self._docs_write(
            lambda cur: cur.execute(
                f"DELETE FROM {self._docs_table} WHERE kind = %(kind)s AND key = %(key)s", {"kind": kind, "key": key}
            ),
            f"document {kind}/{key}",
        )

    def _drop_idle(self) -> None:
        """Close every idle reading connection."""
        with self._idle_lock:
            idle, self._idle = self._idle, []
        for conn in idle:
            with contextlib.suppress(Exception):
                conn.close()

    def close(self) -> None:
        """Close the connections once a write in progress has finished."""
        with self._lock:
            self._close_writer()
        self._drop_idle()
