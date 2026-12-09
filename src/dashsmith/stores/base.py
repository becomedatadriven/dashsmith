"""What a store is: where every dataset's last result lives, as a table, with its refresh metadata."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Iterable
from dataclasses import dataclass
from hashlib import sha256
from importlib.util import find_spec
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, Literal

if TYPE_CHECKING:
    from dashsmith.sql.dialects import Dialect
    from dashsmith.sql.params import ValueType

ColumnType = Literal["bool", "int", "float", "string", "date", "json"]

#: Identifiers in every store fit 63 bytes (the Postgres limit), staging suffix included.
MAX_IDENTIFIER_BYTES = 63
STAGING_SUFFIX = "__staging"
MAX_TABLE_NAME_BYTES = MAX_IDENTIFIER_BYTES - len(STAGING_SUFFIX)
META_TABLE = "_dashsmith_datasets"
#: A hidden column of every stored table: the row's position in the result, which reads order by.
ROW_ORDINAL = "_dashsmith_row"


class StoreError(RuntimeError):
    """A store that cannot be opened, written or read. The message is shown to whoever runs dashsmith."""


class ViewTimeoutError(StoreError):
    """A view cancelled at its timeout; the message says so and names no data."""


class StoreConfigError(ValueError):
    """A store's options in dashsmith.yml are missing or wrong."""


@dataclass(frozen=True)
class Column:
    name: str
    type: ColumnType


@dataclass(frozen=True)
class DatasetMeta:
    """A dataset's refresh metadata. row_count is None until a refresh (or an import) has stored rows."""

    attempted_at: str
    source_hash: str = ""
    refreshed_at: str | None = None
    duration_ms: int | None = None
    error: str | None = None
    row_count: int | None = None
    columns: tuple[Column, ...] = ()
    #: Bumped by every write of rows; a reader caching results by version never pairs old rows with a new version.
    version: int = 0

    @property
    def loaded(self) -> bool:
        return self.row_count is not None

    def entry(self) -> dict[str, Any]:
        """The metadata keys of a dataset entry, as the app and the refresher read them."""
        return {
            "refreshed_at": self.refreshed_at,
            "attempted_at": self.attempted_at,
            "duration_ms": self.duration_ms,
            "source_hash": self.source_hash,
            "error": self.error,
        }

    @classmethod
    def from_entry(cls, entry: dict[str, Any]) -> DatasetMeta:
        """The metadata of an entry; row_count is the length of its rows, or None when it has none."""
        rows = entry.get("rows")
        return cls(
            attempted_at=entry.get("attempted_at") or entry.get("refreshed_at") or "",
            source_hash=entry.get("source_hash") or "",
            refreshed_at=entry.get("refreshed_at"),
            duration_ms=entry.get("duration_ms"),
            error=entry.get("error"),
            row_count=None if rows is None else len(rows),
        )


@dataclass
class ViewRows:
    """What a view returned: at most `max_rows` rows, `truncated` when more were there, and the type of each result
    column in order (None for a type no filter binds as: bool, json, timestamps and the like)."""

    rows: list[dict]
    truncated: bool
    types: tuple[ValueType | None, ...] = ()


def _trim_bytes(text: str, size: int) -> str:
    return text.encode()[:size].decode(errors="ignore")


def table_name(slug: str, dataset: str) -> str:
    """The stored table of a dataset: `<slug>__<dataset>`, or, when that and its staging suffix would not fit 63
    bytes, a prefix of each with a hash of both."""
    name = f"{slug}__{dataset}"
    if len(name.encode()) <= MAX_TABLE_NAME_BYTES:
        return name
    digest = sha256(f"{slug}/{dataset}".encode()).hexdigest()[:10]
    part = (MAX_TABLE_NAME_BYTES - len(digest) - 4) // 2
    return f"{_trim_bytes(slug[:24], part)}__{_trim_bytes(dataset[:24], part)}__{digest}"


class Store(ABC):
    """Where datasets are stored, one table each, with a metadata table beside them.

    A plugin subclasses this, sets `type`, and registers the class under the `dashsmith.stores` entry-point
    group; a store in dashsmith.yml with that `type` is then built with from_config. Reads may come from any
    thread at any time; writes come from the refresher and the JSON import.
    """

    #: The value of `type:` in dashsmith.yml that selects this class.
    type: ClassVar[str]
    #: The driver module the store imports and the dashsmith extra that installs it, e.g. ("psycopg", "postgres").
    requires: ClassVar[tuple[str, str] | None] = None
    #: Whether views on this store may restrict rows per person.
    supports_row_filters: ClassVar[bool] = True
    #: How view SQL on this store binds its parameters.
    dialect: ClassVar[Dialect]

    @classmethod
    def missing_extra(cls) -> str | None:
        """The extra to install when the store's driver is missing, else None."""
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
    def from_config(cls, name: str, options: dict[str, Any], *, root: Path, cache_dir: Path) -> Store:
        """Build the store from its mapping in dashsmith.yml. Relative paths resolve against `root`, the project
        folder; `cache_dir` is the project's cache folder. Raise StoreConfigError for missing or invalid options."""

    @abstractmethod
    def meta(self, slug: str, dataset: str) -> DatasetMeta | None:
        """The dataset's metadata, or None when nothing was ever recorded for it."""

    @abstractmethod
    def rows(self, slug: str, dataset: str) -> list[dict] | None:
        """The dataset's stored rows, as the JSON values they were written as; None when it has none."""

    @abstractmethod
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
        """Store the rows of `batches` as the dataset's rows, swapped in at once with metadata of a successful
        refresh at `attempted_at` and a new version. `started` is the time.monotonic() reading duration_ms counts
        from. A result with rows that lacks one of `required_columns`, or stores one as bool or json, raises
        StoreError. On any exception the previous rows, metadata and version stay and the exception propagates."""

    @abstractmethod
    def record_failure(self, slug: str, dataset: str, *, attempted_at: str, error: str) -> None:
        """Record a failed refresh: attempted_at and error change; rows, refreshed_at and version stay."""

    @abstractmethod
    def restore(self, slug: str, dataset: str, meta: DatasetMeta, rows: list[dict] | None) -> None:
        """Write exactly this metadata, with the version bumped, and, when rows is not None, these rows; row_count
        and columns then describe the rows written."""

    @abstractmethod
    def run_view(self, sql: str, params: Any, *, max_rows: int, timeout_s: float, label: str) -> ViewRows:
        """Run one read-only SELECT with `params` bound in the store's dialect: at most `max_rows` rows, cancelled
        after `timeout_s` seconds. `label` names the query in the store's logs. Raises ViewTimeoutError("view timed out
        after <timeout_s> s") on a timeout and StoreError on any other failure."""

    def stored_table(self, slug: str, dataset: str) -> str:
        """The unquoted name of the table that holds the dataset's rows, which views read."""
        return table_name(slug, dataset)

    def drop(self, slug: str, dataset: str) -> None:
        """Remove the dataset's table and metadata. `validate --run` writes the datasets of a store that implements
        this under the slug `dashsmith_validate__<slug>` and drops them at the end; it validates the datasets of any
        other store in memory."""
        raise NotImplementedError

    def read(self, slug: str, dataset: str) -> dict[str, Any] | None:
        """The dataset as an entry: its metadata keys, plus "rows" once it has rows."""
        meta = self.meta(slug, dataset)
        if meta is None:
            return None
        entry = meta.entry()
        if meta.loaded:
            entry["rows"] = self.rows(slug, dataset)
        return entry

    def write(self, slug: str, dataset: str, entry: dict[str, Any]) -> None:
        """Store an entry: its metadata keys, and its "rows" when it has them."""
        self.restore(slug, dataset, DatasetMeta.from_entry(entry), entry.get("rows"))

    def close(self) -> None:  # noqa: B027 - optional hook
        """Release connections; called once when the app stops."""
