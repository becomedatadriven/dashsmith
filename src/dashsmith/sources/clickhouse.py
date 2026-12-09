"""ClickHouse over its HTTP interface, read-only, rows as JSON objects.

Needs the `clickhouse` extra: pip install "dashsmith[clickhouse]".
"""

from __future__ import annotations

import contextlib
import itertools
import json
from collections.abc import Iterator
from typing import TYPE_CHECKING, Any

from dashsmith.sources.base import QueryError, Source, SourceConfigError, option
from dashsmith.sql.dialects import ClickHouseDialect
from dashsmith.stores.base import ViewRows

if TYPE_CHECKING:
    import httpx


def error_text(body: str) -> str:
    """ClickHouse's message, whether the body is plain text or a JSON {"exception": ...} row."""
    body = body.strip()
    try:
        parsed = json.loads(body.splitlines()[-1]) if body else None
    except json.JSONDecodeError:
        parsed = None
    if isinstance(parsed, dict) and "exception" in parsed:
        body = str(parsed["exception"])
    return body[:2000]


class ClickHouse(Source):
    """Options: host, port (8123, or 8443 when secure), user, password, secure (false), max_execution_time
    (900 s), settings (extra query settings), readonly_user (false).

    Queries run with readonly=1 and start with a /* dashsmith:<dashboard>/<dataset> */ comment, also sent as
    log_comment, so they can be found in system.query_log. A user whose profile is itself readonly may not
    change log_comment, max_execution_time or a view's row-cap settings: with readonly_user, or after the first
    READONLY refusal, the source stops sending them (the comment in the query text stays, and a view's rows are
    still cut at its cap as they are read)."""

    type = "clickhouse"
    dialect = ClickHouseDialect()
    requires = ("httpx", "clickhouse")

    def __init__(
        self,
        name: str,
        url: str,
        user: str,
        password: str,
        max_execution_time: int,
        settings: dict,
        readonly_user: bool = False,
    ):
        super().__init__(name)
        try:
            import httpx
        except ImportError as exc:
            raise SourceConfigError(
                'ClickHouse needs the clickhouse extra: pip install "dashsmith[clickhouse]"'
            ) from exc
        self._httpx = httpx
        self.url = url
        self.max_execution_time = max_execution_time
        self.settings = settings
        self.readonly_user = readonly_user
        self._client = httpx.Client(auth=(user, password), timeout=httpx.Timeout(max_execution_time + 60, connect=10))

    @classmethod
    def from_config(cls, name: str, options: dict[str, Any]) -> ClickHouse:
        secure = option(options, "secure", name, default=False, cast=bool)
        host = option(options, "host", name)
        port = option(options, "port", name, default=8443 if secure else 8123, cast=int)
        return cls(
            name,
            url=f"{'https' if secure else 'http'}://{host}:{port}/",
            user=option(options, "user", name, default="default"),
            password=option(options, "password", name, default=""),
            max_execution_time=option(options, "max_execution_time", name, default=900, cast=int),
            settings={str(k): str(v) for k, v in (options.get("settings") or {}).items()},
            readonly_user=option(options, "readonly_user", name, default=False, cast=bool),
        )

    def query(self, sql: str, label: str) -> list[dict[str, Any]]:
        return [row for batch in self.stream(sql, label) for row in batch]

    def stream(self, sql: str, label: str, batch_rows: int = 10_000) -> Iterator[list[dict[str, Any]]]:
        """The result read line by line from the HTTP response, `batch_rows` rows at a time."""
        batch: list[dict[str, Any]] = []
        for row in self._rows(sql, label, {}, None):
            batch.append(row)
            if len(batch) >= batch_rows:
                yield batch
                batch = []
        if batch:
            yield batch

    def run_view(self, sql: str, params: Any, *, max_rows: int, timeout_s: float, label: str) -> ViewRows:
        """The view with its `param_<name>` values sent as query parameters, readonly=1, at most `max_rows + 1`
        rows read (the server stops there too, with result_overflow_mode=break) and max_execution_time=`timeout_s`.
        Each view is its own HTTP request, so it never waits on a refresh's response."""
        settings = {
            **(params or {}),
            "max_execution_time": str(timeout_s if timeout_s % 1 else int(timeout_s)),
            "max_result_rows": str(max_rows + 1),
            "result_overflow_mode": "break",
        }
        with contextlib.closing(self._rows(sql, label, settings, timeout_s + 10)) as reader:
            rows = list(itertools.islice(reader, max_rows + 1))
        return ViewRows(rows[:max_rows], len(rows) > max_rows)

    def _rows(
        self, sql: str, label: str, settings: dict[str, str], timeout_s: float | None
    ) -> Iterator[dict[str, Any]]:
        """The result rows, read line by line from the HTTP response, which closes when the iteration ends."""
        text = f"/* dashsmith:{label} */\n{sql}"
        response = self._send(text, label, settings, timeout_s)
        try:
            refused = response.status_code != 200 and not self.readonly_user
            if refused and "READONLY" in response.read().decode(errors="replace"):
                response.close()
                self.readonly_user = True
                response = self._send(text, label, settings, timeout_s)
            # An error before the first row arrives with a status, or with this header on a 200.
            if response.status_code != 200 or "X-ClickHouse-Exception-Code" in response.headers:
                raise QueryError(error_text(response.read().decode(errors="replace")))
            lines = response.iter_lines()
            for line in lines:
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError as exc:
                    rest = "\n".join([line, *lines])
                    raise QueryError(f"unreadable response: {rest[-2000:]}") from exc
                # An error after the first rows is written as a last {"exception": ...} row.
                if isinstance(row, dict) and set(row) == {"exception"}:
                    raise QueryError(str(row["exception"])[:2000])
                yield row
        except self._httpx.HTTPError as exc:
            raise QueryError(f"ClickHouse unreachable: {exc}") from exc
        finally:
            response.close()

    def _send(self, text: str, label: str, settings: dict[str, str], timeout_s: float | None) -> httpx.Response:
        """The response to the query, opened with its body still unread. `settings` are the query's own:
        `param_<name>` values always go; the rest, like max_execution_time and log_comment, only when the user may
        change settings."""
        params = {
            **self.settings,
            "default_format": "JSONEachRow",
            "readonly": "1",
            # Numbers stay numbers in the browser.
            "output_format_json_quote_64bit_integers": "0",
            "output_format_json_quote_decimals": "0",
        }
        params.update({k: v for k, v in settings.items() if k.startswith("param_")})
        if not self.readonly_user:
            params["max_execution_time"] = str(self.max_execution_time)
            params["log_comment"] = f"dashsmith:{label}"
            params.update({k: v for k, v in settings.items() if not k.startswith("param_")})
        extra = {} if timeout_s is None else {"timeout": self._httpx.Timeout(timeout_s, connect=10)}
        request = self._client.build_request("POST", self.url, params=params, content=text.encode(), **extra)
        try:
            return self._client.send(request, stream=True)
        except self._httpx.HTTPError as exc:
            raise QueryError(f"ClickHouse unreachable: {exc}") from exc

    def close(self) -> None:
        self._client.close()
