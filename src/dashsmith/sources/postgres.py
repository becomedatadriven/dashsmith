"""PostgreSQL through psycopg 3, read-only, rows as JSON objects.

Needs the `postgres` extra: pip install "dashsmith[postgres]".
"""

from __future__ import annotations

import datetime as dt
import math
from decimal import Decimal
from typing import Any
from uuid import UUID

from dashsmith.sources.base import QueryError, Source, SourceConfigError, option


def to_json(value: Any) -> Any:
    """One cell as a JSON value: numerics as numbers (NaN and infinities as null), times as ISO strings,
    intervals as seconds, arrays and json as lists and objects of the same."""
    if value is None or isinstance(value, bool | int | str):
        return value
    if isinstance(value, float | Decimal):
        number = float(value)
        return number if math.isfinite(number) else None
    if isinstance(value, dt.datetime | dt.date | dt.time):
        return value.isoformat()
    if isinstance(value, dt.timedelta):
        return value.total_seconds()
    if isinstance(value, list | tuple):
        return [to_json(item) for item in value]
    if isinstance(value, dict):
        return {str(key): to_json(item) for key, item in value.items()}
    if isinstance(value, bytes | bytearray | memoryview):
        return bytes(value).hex()
    if isinstance(value, UUID):
        return str(value)
    return str(value)


class Postgres(Source):
    """Options: dsn (a libpq connection string or postgresql:// URL), or host, port (5432), dbname, user,
    password, sslmode (prefer); statement_timeout (900 s), search_path.

    A dataset is one statement. Each query runs in its own read-only transaction with statement_timeout and
    application_name dashsmith:<dashboard>/<dataset>, and starts with a /* dashsmith:<dashboard>/<dataset> */
    comment, so it can be found in pg_stat_activity and the server's log. The connection is opened at the first
    query, kept open between queries and opened again once when the server has closed it."""

    type = "postgres"
    requires = ("psycopg", "postgres")

    def __init__(self, name: str, conninfo: str, params: dict[str, Any], statement_timeout: int, search_path: str):
        super().__init__(name)
        try:
            import psycopg
        except ImportError as exc:  # pragma: no cover - depends on the install
            raise SourceConfigError('Postgres needs the postgres extra: pip install "dashsmith[postgres]"') from exc
        self._psycopg = psycopg
        self.conninfo = conninfo
        self.params = params
        self.statement_timeout = statement_timeout
        self.search_path = search_path
        self._conn = None

    @classmethod
    def from_config(cls, name: str, options: dict[str, Any]) -> Postgres:
        dsn = option(options, "dsn", name, default="")
        params: dict[str, Any] = {
            "host": option(options, "host", name, default=None if dsn else ...),
            "port": option(options, "port", name, default=None if dsn else 5432, cast=int),
            "dbname": option(options, "dbname", name, default=None if dsn else ...),
            "user": option(options, "user", name, default=None),
            "password": option(options, "password", name, default=None),
            "sslmode": option(options, "sslmode", name, default=None if dsn else "prefer"),
        }
        return cls(
            name,
            conninfo=dsn,
            # Options set next to a dsn override the same key in it.
            params={key: value for key, value in params.items() if value is not None},
            statement_timeout=option(options, "statement_timeout", name, default=900, cast=int),
            search_path=option(options, "search_path", name, default=""),
        )

    def _connect(self):
        if self._conn is None or self._conn.closed:
            from psycopg.rows import dict_row

            self._conn = self._psycopg.connect(
                self.conninfo,
                **self.params,
                connect_timeout=10,
                row_factory=dict_row,
                # No server-side prepared statements, so a transaction-mode pooler (PgBouncer) works too.
                prepare_threshold=None,
            )
            self._conn.read_only = True
        return self._conn

    def query(self, sql: str, label: str) -> list[dict[str, Any]]:
        try:
            return self._run(sql, label)
        except self._psycopg.OperationalError as exc:
            # A connection the server closed while idle fails the first query on it: open a new one, once.
            if self._conn is None or not self._conn.broken:
                raise QueryError(str(exc).strip()) from exc
            self._conn = None
            try:
                return self._run(sql, label)
            except self._psycopg.Error as again:
                raise QueryError(str(again).strip()) from again
        except self._psycopg.Error as exc:
            raise QueryError(str(exc).strip()) from exc

    def _run(self, sql: str, label: str) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            with conn.cursor() as cur:
                settings = {
                    "application_name": f"dashsmith:{label}"[:63],
                    "statement_timeout": str(self.statement_timeout * 1000),
                }
                if self.search_path:
                    settings["search_path"] = self.search_path
                for key, value in settings.items():
                    cur.execute("SELECT set_config(%s, %s, true)", (key, value))
                # The extended protocol (binary=True) takes a single statement, so no COMMIT inside the text can
                # end the read-only transaction. Without parameters a % in the text is a literal %.
                cur.execute(f"/* dashsmith:{label} */\n{sql}", binary=True)
                if cur.description is None:
                    raise QueryError("the query returned no rows: a dataset is one SELECT")
                rows = cur.fetchall()
        finally:
            if not conn.closed:
                conn.rollback()
        return [{key: to_json(value) for key, value in row.items()} for row in rows]

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None
