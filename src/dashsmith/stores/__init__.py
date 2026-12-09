"""Stores: the built-in DuckDB, ClickHouse and Postgres stores, plugins under the `dashsmith.stores` group, and the
router that sends each dataset to the store it is placed on."""

from __future__ import annotations

from collections.abc import Iterable
from importlib.metadata import entry_points
from pathlib import Path
from typing import TYPE_CHECKING, Any

from dashsmith.stores.base import DatasetMeta, Store, StoreConfigError, StoreError, ViewTimeoutError, table_name

if TYPE_CHECKING:
    from dashsmith.config import Settings
    from dashsmith.registry import Dashboard

ENTRY_POINT_GROUP = "dashsmith.stores"
#: The name of the store a project gets when dashsmith.yml defines none.
DEFAULT_STORE = "local"

__all__ = [
    "DEFAULT_STORE",
    "ENTRY_POINT_GROUP",
    "DatasetMeta",
    "Store",
    "StoreConfigError",
    "StoreError",
    "Stores",
    "ViewTimeoutError",
    "available",
    "build_stores",
    "effective_stores",
    "open_stores",
    "table_name",
]


def available() -> dict[str, type[Store]]:
    """Store classes by `type`: the built-ins, then plugins, which may replace a built-in of the same type."""
    from dashsmith.stores.clickhouse import ClickHouseStore
    from dashsmith.stores.duckdb import DuckDBStore
    from dashsmith.stores.postgres import PostgresStore

    types: dict[str, type[Store]] = {
        DuckDBStore.type: DuckDBStore,
        ClickHouseStore.type: ClickHouseStore,
        PostgresStore.type: PostgresStore,
    }
    for ep in entry_points(group=ENTRY_POINT_GROUP):
        cls = ep.load()
        if not (isinstance(cls, type) and issubclass(cls, Store)):
            raise StoreConfigError(f"entry point {ep.name} = {ep.value} is not a dashsmith Store subclass")
        types[getattr(cls, "type", ep.name)] = cls
    return types


def effective_stores(settings: Settings) -> tuple[dict[str, dict], str]:
    """The stores of dashsmith.yml and the default one; with none defined, one DuckDB file in the cache dir."""
    if settings.stores:
        return dict(settings.stores), settings.default_store
    return {DEFAULT_STORE: {"type": "duckdb", "path": str(settings.cache_dir / "dashsmith.duckdb")}}, DEFAULT_STORE


def build_stores(config: dict[str, dict], *, root: Path, cache_dir: Path) -> dict[str, Store]:
    """One open Store per entry of `config`. An unknown type, a missing driver or options that fail raise; the
    stores already opened are closed first."""
    types = available()
    built: dict[str, Store] = {}
    try:
        for name, options in config.items():
            kind = options["type"]
            if kind not in types:
                raise StoreConfigError(
                    f"store '{name}': unknown type '{kind}'; installed types are {sorted(types)}. "
                    f"A plugin package registers more under the '{ENTRY_POINT_GROUP}' entry points."
                )
            extra = types[kind].missing_extra()
            if extra:
                raise StoreConfigError(f"store '{name}' needs the {extra} extra: pip install \"dashsmith[{extra}]\"")
            built[name] = types[kind].from_config(
                name, {k: v for k, v in options.items() if k != "type"}, root=root, cache_dir=cache_dir
            )
    except BaseException:
        for store in built.values():
            store.close()
        raise
    return built


class Stores:
    """Every open store of a project, and which one holds each dataset. A dataset no dashboard places is on the
    default store."""

    def __init__(self, stores: dict[str, Store], placement: dict[tuple[str, str], str], default: str):
        self.stores = stores
        self.placement = placement
        self.default = default

    @classmethod
    def single(cls, store: Store) -> Stores:
        """Every dataset on one store."""
        return cls({store.name: store}, {}, store.name)

    @classmethod
    def for_dashboards(cls, stores: dict[str, Store], dashboards: dict[str, Dashboard], default: str) -> Stores:
        """Each dataset of these dashboards on the store its `store` names."""
        placement = {(slug, name): d.store for slug, dash in dashboards.items() for name, d in dash.datasets.items()}
        return cls(stores, placement, default)

    def of(self, slug: str, dataset: str) -> Store:
        return self.stores[self.placement.get((slug, dataset), self.default)]

    def meta(self, slug: str, dataset: str) -> DatasetMeta | None:
        return self.of(slug, dataset).meta(slug, dataset)

    def rows(self, slug: str, dataset: str) -> list[dict] | None:
        return self.of(slug, dataset).rows(slug, dataset)

    def read(self, slug: str, dataset: str) -> dict[str, Any] | None:
        return self.of(slug, dataset).read(slug, dataset)

    def write(self, slug: str, dataset: str, entry: dict[str, Any]) -> None:
        self.of(slug, dataset).write(slug, dataset, entry)

    def replace(self, slug: str, dataset: str, batches: Iterable[list[dict]], **kwargs: Any) -> DatasetMeta:
        return self.of(slug, dataset).replace(slug, dataset, batches, **kwargs)

    def record_failure(self, slug: str, dataset: str, *, attempted_at: str, error: str) -> None:
        self.of(slug, dataset).record_failure(slug, dataset, attempted_at=attempted_at, error=error)

    def restore(self, slug: str, dataset: str, meta: DatasetMeta, rows: list[dict] | None) -> None:
        self.of(slug, dataset).restore(slug, dataset, meta, rows)

    def close(self) -> None:
        for store in self.stores.values():
            store.close()


def open_stores(settings: Settings, dashboards: dict[str, Dashboard]) -> Stores:
    """The project's stores, opened, with every dataset of `dashboards` placed on its own and the JSON cache files
    of the cache dir imported."""
    from dashsmith.stores.jsonimport import import_json_cache

    config, default = effective_stores(settings)
    built = build_stores(config, root=settings.root, cache_dir=settings.cache_dir)
    stores = Stores.for_dashboards(built, dashboards, default)
    try:
        import_json_cache(settings.cache_dir, stores, dashboards)
    except BaseException:
        stores.close()
        raise
    return stores
