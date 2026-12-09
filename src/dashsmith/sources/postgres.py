"""PostgreSQL through psycopg 3, read-only, rows as JSON objects.

Needs the `postgres` extra: pip install "dashsmith[postgres]".
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from dashsmith.sources.base import QueryError, Source, SourceConfigError, option
from dashsmith.sql.dialects import PostgresDialect
from dashsmith.stores.base import ViewRows
from dashsmith.stores.values import to_json


def connection_options(
    name: str, options: dict[str, Any], *, kind: str = "source", error: type[ValueError] = SourceConfigError
) -> tuple[str, dict[str, Any]]:
    """The conninfo and connection parameters of the options dsn, or host, port (5432), dbname, user, password and
    sslmode (prefer). Options set next to a dsn override the same key in it."""
    dsn = option(options, "dsn", name, default="", kind=kind, error=error)
    params: dict[str, Any] = {
        "host": option(options, "host", name, default=None if dsn else ..., kind=kind, error=error),
        "port": option(options, "port", name, default=None if dsn else 5432, cast=int, kind=kind, error=error),
        "dbname": option(options, "dbname", name, default=None if dsn else ..., kind=kind, error=error),
        "user": option(options, "user", name, default=None, kind=kind, error=error),
        "password": option(options, "password", name, default=None, kind=kind, error=error),
        "sslmode": option(options, "sslmode", name, default=None if dsn else "prefer", kind=kind, error=error),
    }
    return dsn, {key: value for key, value in params.items() if value is not None}


def connect(conninfo: str, params: dict[str, Any], **kwargs: Any):
    """A new psycopg connection, given up after 10 s. No server-side prepared statements, so a transaction-mode
    pooler (PgBouncer) works too."""
    import psycopg

    return psycopg.connect(conninfo, **params, connect_timeout=10, prepare_threshold=None, **kwargs)


class Postgres(Source):
    """Options: dsn (a libpq connection string or postgresql:// URL), or host, port (5432), dbname, user,
    password, sslmode (prefer); statement_timeout (900 s), search_path.

    A dataset is one statement. Each query runs in its own read-only transaction with statement_timeout and
    application_name dashsmith:<dashboard>/<dataset>, and starts with a /* dashsmith:<dashboard>/<dataset> */
    comment, so it can be found in pg_stat_activity and the server's log. The connection is opened at the first
    query, kept open between queries and opened again once when the server has closed it. A raw-row view opens a
    connection of its own for each run, so it never waits on a refresh holding that one."""

    type = "postgres"
    dialect = PostgresDialect()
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
        conninfo, params = connection_options(name, options)
        return cls(
            name,
            conninfo=conninfo,
            params=params,
            statement_timeout=option(options, "statement_timeout", name, default=900, cast=int),
            search_path=option(options, "search_path", name, default=""),
        )

    def _open(self):
        """A new read-only connection: every transaction on it is READ ONLY."""
        from psycopg.rows import dict_row

        conn = connect(self.conninfo, self.params, row_factory=dict_row)
        conn.read_only = True
        return conn

    def _connect(self):
        if self._conn is None or self._conn.closed:
            self._conn = self._open()
        return self._conn

    def _settings(self, cur, label: str, timeout_ms: int) -> None:
        """application_name, statement_timeout and search_path for the current transaction only."""
        settings = {"application_name": f"dashsmith:{label}"[:63], "statement_timeout": str(timeout_ms)}
        if self.search_path:
            settings["search_path"] = self.search_path
        for key, value in settings.items():
            cur.execute("SELECT set_config(%s, %s, true)", (key, value))

    def run_view(self, sql: str, params: Any, *, max_rows: int, timeout_s: float, label: str) -> ViewRows:
        """The view on a connection opened for it and closed after, in a read-only transaction with
        statement_timeout = `timeout_s`, reading at most `max_rows + 1` rows. `params` is always passed, so a `%%`
        in the text reads as `%`."""
        try:
            conn = self._open()
        except self._psycopg.Error as exc:
            raise QueryError(str(exc).strip()) from exc
        try:
            with conn.cursor() as cur:
                self._settings(cur, label, max(1, int(timeout_s * 1000)))
                rows: list[dict[str, Any]] = []
                for row in cur.stream(f"/* dashsmith:{label} */\n{sql}", params or {}, binary=True):
                    rows.append(row)
                    if len(rows) > max_rows:
                        break
        except self._psycopg.Error as exc:
            raise QueryError(str(exc).strip()) from exc
        finally:
            conn.close()
        return ViewRows(rows[:max_rows], len(rows) > max_rows)

    def query(self, sql: str, label: str) -> list[dict[str, Any]]:
        return [row for batch in self.stream(sql, label) for row in batch]

    def stream(self, sql: str, label: str, batch_rows: int = 10_000) -> Iterator[list[dict[str, Any]]]:
        """The result read row by row from the server, `batch_rows` rows at a time."""
        yielded = False
        try:
            try:
                for batch in self._stream(sql, label, batch_rows):
                    yielded = True
                    yield batch
            except self._psycopg.OperationalError as exc:
                # A connection the server closed while idle fails the first query on it: open a new one, once,
                # unless rows have already been handed on.
                if yielded or self._conn is None or not self._conn.broken:
                    raise QueryError(str(exc).strip()) from exc
                self._conn = None
                yield from self._stream(sql, label, batch_rows)
        except self._psycopg.Error as exc:
            raise QueryError(str(exc).strip()) from exc

    def _stream(self, sql: str, label: str, batch_rows: int) -> Iterator[list[dict[str, Any]]]:
        conn = self._connect()
        try:
            with conn.cursor() as cur:
                self._settings(cur, label, self.statement_timeout * 1000)
                # The extended protocol (binary=True) takes a single statement, so no COMMIT inside the text can
                # end the read-only transaction. Without parameters a % in the text is a literal %.
                batch: list[dict[str, Any]] = []
                try:
                    for row in cur.stream(f"/* dashsmith:{label} */\n{sql}", binary=True):
                        batch.append({key: to_json(value) for key, value in row.items()})
                        if len(batch) >= batch_rows:
                            yield batch
                            batch = []
                except self._psycopg.ProgrammingError as exc:
                    # psycopg's own error, with no SQLSTATE, for a statement that returns no result set.
                    if exc.sqlstate is None and cur.description is None:
                        raise QueryError("the query returned no rows: a dataset is one SELECT") from exc
                    raise
                if batch:
                    yield batch
        finally:
            if not conn.closed:
                conn.rollback()

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None
