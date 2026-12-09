"""What a data source is: something that runs a query and returns rows as JSON objects."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Iterator
from importlib.util import find_spec
from typing import TYPE_CHECKING, Any, ClassVar

from dashsmith.stores.values import normalise_rows

if TYPE_CHECKING:
    from dashsmith.sql.dialects import Dialect
    from dashsmith.stores.base import ViewRows


class QueryError(RuntimeError):
    """A query that failed. The message is shown on the page, so it should say what the database said."""


class SourceConfigError(ValueError):
    """A source's options in dashsmith.yml are missing or wrong."""


class Source(ABC):
    """A data source a dashboard's query files run against.

    A plugin subclasses this, sets `type`, and registers the class under the `dashsmith.sources`
    entry-point group; a source in dashsmith.yml with that `type` is then built with from_config.
    Queries run one at a time, in a worker thread, so a source may block and need not be thread-safe.
    """

    #: The value of `type:` in dashsmith.yml that selects this class.
    type: ClassVar[str]
    #: The SQL dialect raw-row views are written in on this source; None when the source runs no views.
    dialect: ClassVar[Dialect | None] = None
    #: The driver module the source imports and the dashsmith extra that installs it, e.g. ("psycopg", "postgres").
    requires: ClassVar[tuple[str, str] | None] = None

    @classmethod
    def missing_extra(cls) -> str | None:
        """The extra to install when the source's driver is missing, else None."""
        if cls.requires is None:
            return None
        module, extra = cls.requires
        try:
            found = find_spec(module) is not None
        except ModuleNotFoundError:  # the parent package of a dotted module is missing
            found = False
        return None if found else extra

    def __init__(self, name: str):
        self.name = name

    @classmethod
    @abstractmethod
    def from_config(cls, name: str, options: dict[str, Any]) -> Source:
        """Build the source from its mapping in dashsmith.yml (environment variables already expanded).

        Raise SourceConfigError for missing or invalid options.
        """

    @abstractmethod
    def query(self, sql: str, label: str) -> list[dict[str, Any]]:
        """Run one read-only query and return its rows, each a dict of JSON-serialisable values.

        `label` names the dashboard and dataset ("<dashboard>/<dataset>"): attach it to the query where the
        database keeps one (a comment, a query tag, a job label) so the query can be found in its logs.
        Raise QueryError with the database's message on failure.
        """

    def stream(self, sql: str, label: str, batch_rows: int = 10_000) -> Iterator[list[dict[str, Any]]]:
        """Run one read-only query and yield its rows in batches of at most `batch_rows`, as JSON values.

        A refresh writes each batch to the store as it arrives, so a source that can read its result in parts
        overrides this to hold one batch at a time. This one runs `query`, normalises its rows to JSON values
        (dates and times as ISO strings, Decimals as strings) and cuts them into batches. Raise QueryError, at
        any point of the iteration, with the database's message on failure; the dataset then keeps its last rows.
        """
        rows = normalise_rows(self.query(sql, label))
        for start in range(0, len(rows), batch_rows):
            yield rows[start : start + batch_rows]

    def run_view(self, sql: str, params: Any, *, max_rows: int, timeout_s: float, label: str) -> ViewRows:
        """Run a raw-row view: one read-only SELECT with `params` bound in the source's `dialect`, returning at most
        `max_rows` rows (`truncated` when there were more) and cancelled after `timeout_s` seconds.

        `label` is "<dashboard>/view:<view>". A view may run while a refresh streams from the same source, from
        another thread: it must not wait on the refresh's connection. Raise QueryError on failure.
        """
        raise QueryError(f"source type '{self.type}' does not run views")

    def close(self) -> None:  # noqa: B027 - optional hook
        """Release connections; called once when the app stops."""


def option(
    options: dict[str, Any],
    key: str,
    source: str,
    *,
    default: Any = ...,
    cast=str,
    kind: str = "source",
    error: type[ValueError] = SourceConfigError,
) -> Any:
    """One option of a source, cast, with a SourceConfigError naming the source and key when it is missing. A
    store reading the same options passes kind="store" and its own `error` class."""
    if key not in options or options[key] in (None, ""):
        if default is ...:
            raise error(f"{kind} '{source}': option '{key}' is required")
        return default
    try:
        if cast is bool and isinstance(options[key], str):
            return options[key].strip().lower() in ("1", "true", "yes", "on")
        return cast(options[key])
    except (TypeError, ValueError) as exc:
        raise error(f"{kind} '{source}': option '{key}' is not a valid {cast.__name__}") from exc
