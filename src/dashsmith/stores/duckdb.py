"""The built-in store: one DuckDB file (or an in-memory database), a table per dataset."""

from __future__ import annotations

import dataclasses
import json
import threading
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import duckdb

from dashsmith.sql.dialects import DuckDBDialect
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
    probe_shadowing,
    table_name,
)
from dashsmith.stores.values import columns_of, decode

# The same config on every open, so every open of one file in a process shares one database instance.
CONFIG = {
    "enable_external_access": False,
    "autoinstall_known_extensions": False,
    "autoload_known_extensions": False,
    "lock_configuration": True,
}

# A column whose values are all null so far has type None and is stored as VARCHAR.
SQL_TYPES: dict[ColumnType | None, str] = {
    "bool": "BOOLEAN",
    "int": "BIGINT",
    "float": "DOUBLE",
    "string": "VARCHAR",
    "date": "DATE",
    "json": "JSON",
    None: "VARCHAR",
}


# Column types a row filter cannot bind its values as.
ROW_FILTER_UNFIT = frozenset({"bool", "json"})


def _value_type(type_code: Any) -> str | None:
    """The filter value type of a DuckDB result column type, or None."""
    text = str(type_code).upper()
    if text in ("TINYINT", "SMALLINT", "INTEGER", "BIGINT", "HUGEINT", "UTINYINT", "USMALLINT", "UINTEGER", "UBIGINT"):
        return "int"
    if text in ("FLOAT", "DOUBLE", "REAL") or text.startswith("DECIMAL"):
        return "float"
    if text == "DATE":
        return "date"
    if text == "VARCHAR":
        return "string"
    return None


# One writer lock per database file, shared by every DuckDBStore open on it in this process.
_writer_locks: dict[str, threading.Lock] = {}
_writer_locks_guard = threading.Lock()


def _writer_lock(path: Path | None) -> threading.Lock:
    if path is None:
        return threading.Lock()
    with _writer_locks_guard:
        return _writer_locks.setdefault(str(path.resolve()), threading.Lock())


def quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _param(value: Any, type: ColumnType | None) -> Any:
    if value is None:
        return None
    if type == "float":
        return float(value)
    if type == "json":
        return json.dumps(value, default=str)
    return value


class _Loader:
    """Writes batches into a new table, creating it at the first key and widening its columns as values arrive."""

    def __init__(self, cur: duckdb.DuckDBPyConnection, table: str):
        self.cur = cur
        self.table = quote(table)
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
            definitions = ", ".join(f"{quote(name)} {SQL_TYPES[type]}" for name, type in columns.items())
            self.cur.execute(f"CREATE TABLE {self.table} ({quote(ROW_ORDINAL)} BIGINT, {definitions})")
            self.created = True
            if self.row_count:
                # Rows without keys that arrived before the first key.
                self.cur.execute(
                    f"INSERT INTO {self.table} ({quote(ROW_ORDINAL)}) SELECT range FROM range({self.row_count})"
                )
        else:
            for name, type in columns.items():
                if name not in self.columns:
                    self.cur.execute(f"ALTER TABLE {self.table} ADD COLUMN {quote(name)} {SQL_TYPES[type]}")
                elif type != self.columns[name]:
                    using = f"to_json({quote(name)})" if type == "json" else f"CAST({quote(name)} AS {SQL_TYPES[type]})"
                    self.cur.execute(
                        f"ALTER TABLE {self.table} ALTER COLUMN {quote(name)} TYPE {SQL_TYPES[type]} USING {using}"
                    )
        self.columns = columns
        names = list(columns)
        params = {f"c{i}": [_param(row.get(name), columns[name]) for row in batch] for i, name in enumerate(names)}
        params["ordinal"] = list(range(self.row_count, self.row_count + len(batch)))
        selects = ", ".join(
            ["unnest(CAST($ordinal AS BIGINT[]))"]
            + [
                f"unnest(CAST($c{i} AS {'VARCHAR' if columns[name] == 'json' else SQL_TYPES[columns[name]]}[]))"
                for i, name in enumerate(names)
            ]
        )
        targets = ", ".join(quote(name) for name in [ROW_ORDINAL, *names])
        self.cur.execute(f"INSERT INTO {self.table} ({targets}) SELECT {selects}", params)
        self.row_count += len(batch)

    def stored_columns(self) -> tuple[Column, ...]:
        return tuple(Column(name, type or "string") for name, type in self.columns.items())


class DuckDBStore(Store):
    """Options: path (default <cache_dir>/dashsmith.duckdb, relative to the project folder).

    One process holds a DuckDB file; a second process opening it gets a StoreError. Inside the process every
    store open on the file shares the database and one writer lock. Rows read back in the order they were
    written. Readers read a committed snapshot, so they see the previous rows until a refresh swaps its staging
    table in."""

    type = "duckdb"
    dialect = DuckDBDialect()
    supports_docs = True

    def __init__(self, name: str, conn: duckdb.DuckDBPyConnection, path: Path | None):
        super().__init__(name)
        self.path = path
        self._conn = conn
        self._lock = _writer_lock(path)
        self._docs_ready = False
        with self._lock:
            conn.execute(
                f"CREATE TABLE IF NOT EXISTS {META_TABLE} (slug VARCHAR, dataset VARCHAR, "
                "attempted_at VARCHAR NOT NULL, refreshed_at VARCHAR, duration_ms BIGINT, "
                "source_hash VARCHAR NOT NULL, error VARCHAR, row_count BIGINT, columns JSON, "
                "version BIGINT NOT NULL, PRIMARY KEY (slug, dataset))"
            )

    @classmethod
    def open(cls, path: Path | None, *, name: str = "duckdb") -> DuckDBStore:
        """The store on this file, created when missing; None opens an in-memory database."""
        if path is None:
            return cls(name, duckdb.connect(":memory:", config=CONFIG), None)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            conn = duckdb.connect(str(path.resolve()), config=CONFIG)
        except duckdb.IOException as exc:
            if "lock" in str(exc).lower():
                raise StoreError(f"{path} is in use by another dashsmith process") from exc
            raise StoreError(f"{path}: {exc}") from exc
        except (OSError, duckdb.Error) as exc:
            raise StoreError(f"{path}: {exc}") from exc
        return cls(name, conn, path)

    @classmethod
    def from_config(cls, name: str, options: dict[str, Any], *, root: Path, cache_dir: Path) -> DuckDBStore:
        raw = options.get("path")
        if raw in (None, ""):
            path = cache_dir / "dashsmith.duckdb"
        elif isinstance(raw, str | Path):
            path = Path(raw).expanduser()
            if not path.is_absolute():
                path = root / path
        else:
            raise StoreConfigError(f"store '{name}': option 'path' must be a file path")
        return cls.open(path, name=name)

    def connection(self) -> duckdb.DuckDBPyConnection:
        """A new cursor on the database, for reads."""
        return self._conn.cursor()

    # Reads

    def _meta(self, cur: duckdb.DuckDBPyConnection, slug: str, dataset: str) -> DatasetMeta | None:
        row = cur.execute(
            "SELECT attempted_at, source_hash, refreshed_at, duration_ms, error, row_count, columns, version "
            f"FROM {META_TABLE} WHERE slug = ? AND dataset = ?",
            [slug, dataset],
        ).fetchone()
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

    def _snapshot(self, slug: str, dataset: str, *, with_rows: bool) -> tuple[DatasetMeta | None, list[dict] | None]:
        cur = self.connection()
        try:
            cur.execute("BEGIN TRANSACTION")
            meta = self._meta(cur, slug, dataset)
            rows = None
            if with_rows and meta is not None and meta.row_count is not None:
                if not meta.columns:
                    rows = [{} for _ in range(meta.row_count)]
                else:
                    result = cur.execute(
                        f"SELECT * EXCLUDE ({quote(ROW_ORDINAL)}) FROM {quote(table_name(slug, dataset))} "
                        f"ORDER BY {quote(ROW_ORDINAL)}"
                    )
                    types = [c.type for c in meta.columns]
                    names = [d[0] for d in result.description]
                    rows = [
                        {name: decode(value, type) for name, type, value in zip(names, types, record, strict=True)}
                        for record in result.fetchall()
                    ]
            cur.execute("COMMIT")
            return meta, rows
        finally:
            cur.close()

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
        """The SELECT on its own cursor, which a timer interrupts after `timeout_s`. JSON columns read back as
        their values."""
        cur = self.connection()
        timer = threading.Timer(timeout_s, cur.interrupt)
        timer.daemon = True
        timer.start()
        try:
            result = cur.execute(sql, params or None)
            records = result.fetchmany(max_rows + 1)
            description = result.description or []
        except duckdb.InterruptException as exc:
            raise ViewTimeoutError(f"view timed out after {timeout_s:g} s") from exc
        except duckdb.Error as exc:
            raise StoreError(str(exc)) from exc
        finally:
            timer.cancel()
            cur.close()
        names = [d[0] for d in description]
        json_columns = {i for i, d in enumerate(description) if str(d[1]).upper() == "JSON"}
        rows = [
            {
                name: json.loads(value) if i in json_columns and isinstance(value, str) else value
                for i, (name, value) in enumerate(zip(names, record, strict=True))
            }
            for record in records[:max_rows]
        ]
        types = tuple(_value_type(d[1]) for d in description)
        return ViewRows(rows, len(records) > max_rows, types)  # type: ignore[arg-type]

    def check_shadowing(self) -> str | None:
        """The probe of probe_shadowing, run on a fresh in-memory database: DuckDB resolves names the same way
        in every database, and the store's own file is never written or opened again."""
        probe = DuckDBStore.open(None, name=f"{self.name}-shadowing-probe")
        try:
            return probe_shadowing(probe, "probe")
        finally:
            probe.close()

    # Writes

    def _put_meta(self, cur: duckdb.DuckDBPyConnection, slug: str, dataset: str, meta: DatasetMeta) -> None:
        cur.execute(
            f"INSERT OR REPLACE INTO {META_TABLE} (slug, dataset, attempted_at, refreshed_at, duration_ms, "
            "source_hash, error, row_count, columns, version) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                slug,
                dataset,
                meta.attempted_at,
                meta.refreshed_at,
                meta.duration_ms,
                meta.source_hash,
                meta.error,
                meta.row_count,
                json.dumps([[c.name, c.type] for c in meta.columns]),
                meta.version,
            ],
        )

    def _write(self, slug: str, dataset: str, rows: Iterable[list[dict]] | None, finish) -> DatasetMeta:
        """Load `rows` (when given) into the staging table, then, in one transaction, swap it in and store the
        metadata that `finish(previous, loader)` returns. Any exception drops the staging table and propagates; a
        DuckDB error, or a value DuckDB cannot encode, propagates as a StoreError."""
        table = table_name(slug, dataset)
        staging = table + STAGING_SUFFIX
        with self._lock:
            cur = self._conn.cursor()
            in_transaction = False
            try:
                loader = None
                if rows is not None:
                    cur.execute(f"DROP TABLE IF EXISTS {quote(staging)}")
                    loader = _Loader(cur, staging)
                    for batch in rows:
                        loader.add(batch)
                cur.execute("BEGIN TRANSACTION")
                in_transaction = True
                meta = finish(self._meta(cur, slug, dataset), loader)
                if loader is not None:
                    cur.execute(f"DROP TABLE IF EXISTS {quote(table)}")
                    if loader.created:
                        cur.execute(f"ALTER TABLE {quote(staging)} RENAME TO {quote(table)}")
                self._put_meta(cur, slug, dataset, meta)
                cur.execute("COMMIT")
                return meta
            except BaseException as exc:
                if in_transaction:
                    cur.execute("ROLLBACK")
                if rows is not None:
                    cur.execute(f"DROP TABLE IF EXISTS {quote(staging)}")
                if isinstance(exc, duckdb.Error | UnicodeError):
                    raise StoreError(f"dataset '{slug}/{dataset}' could not be stored: {exc}") from exc
                raise
            finally:
                cur.close()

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

    # Documents

    def _docs_cursor(self) -> duckdb.DuckDBPyConnection:
        """A cursor on the database with the documents table in place, created on first use."""
        with self._lock:
            if not self._docs_ready:
                self._conn.execute(
                    f"CREATE TABLE IF NOT EXISTS {DOCS_TABLE} (kind VARCHAR, key VARCHAR, "
                    "updated_at VARCHAR NOT NULL, body VARCHAR NOT NULL, PRIMARY KEY (kind, key))"
                )
                self._docs_ready = True
            return self._conn.cursor()

    def docs_put(self, kind: str, key: str, body: dict) -> None:
        cur = self._docs_cursor()
        try:
            with self._lock:
                cur.execute(
                    f"INSERT OR REPLACE INTO {DOCS_TABLE} (kind, key, updated_at, body) VALUES (?, ?, ?, ?)",
                    [kind, key, docs_now(), json.dumps(body)],
                )
        except duckdb.Error as exc:
            raise StoreError(f"document {kind}/{key} could not be stored: {exc}") from exc
        finally:
            cur.close()

    def docs_get(self, kind: str, key: str) -> dict | None:
        cur = self._docs_cursor()
        try:
            row = cur.execute(f"SELECT body FROM {DOCS_TABLE} WHERE kind = ? AND key = ?", [kind, key]).fetchone()
        except duckdb.Error as exc:
            raise StoreError(f"document {kind}/{key} could not be read: {exc}") from exc
        finally:
            cur.close()
        return None if row is None else json.loads(row[0])

    def docs_list(self, kind: str, prefix: str = "") -> list[tuple[str, str]]:
        cur = self._docs_cursor()
        try:
            rows = cur.execute(
                f"SELECT key, updated_at FROM {DOCS_TABLE} WHERE kind = ? AND starts_with(key, ?) "
                "ORDER BY updated_at DESC, key DESC",
                [kind, prefix],
            ).fetchall()
        except duckdb.Error as exc:
            raise StoreError(f"documents of {kind} could not be listed: {exc}") from exc
        finally:
            cur.close()
        return [(key, updated_at) for key, updated_at in rows]

    def docs_delete(self, kind: str, key: str) -> None:
        cur = self._docs_cursor()
        try:
            with self._lock:
                cur.execute(f"DELETE FROM {DOCS_TABLE} WHERE kind = ? AND key = ?", [kind, key])
        except duckdb.Error as exc:
            raise StoreError(f"document {kind}/{key} could not be deleted: {exc}") from exc
        finally:
            cur.close()

    def close(self) -> None:
        """Close the connection once a write in progress has finished."""
        with self._lock:
            self._conn.close()
