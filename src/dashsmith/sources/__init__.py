"""Data sources: the built-in ClickHouse and BigQuery, and any plugin under the `dashsmith.sources` entry points."""

from __future__ import annotations

from importlib.metadata import entry_points

from dashsmith.sources.base import QueryError, Source, SourceConfigError

ENTRY_POINT_GROUP = "dashsmith.sources"

__all__ = ["QueryError", "Source", "SourceConfigError", "available", "build_sources"]


def available() -> dict[str, type[Source]]:
    """Source classes by `type`: the built-ins, then plugins, which may replace a built-in of the same type."""
    from dashsmith.sources.bigquery import BigQuery
    from dashsmith.sources.clickhouse import ClickHouse

    types: dict[str, type[Source]] = {ClickHouse.type: ClickHouse, BigQuery.type: BigQuery}
    for ep in entry_points(group=ENTRY_POINT_GROUP):
        cls = ep.load()
        if not (isinstance(cls, type) and issubclass(cls, Source)):
            raise SourceConfigError(f"entry point {ep.name} = {ep.value} is not a dashsmith Source subclass")
        types[getattr(cls, "type", ep.name)] = cls
    return types


def build_sources(config: dict[str, dict]) -> dict[str, Source]:
    """One Source per entry of dashsmith.yml's `sources`, built from its options."""
    types = available()
    sources: dict[str, Source] = {}
    for name, options in config.items():
        kind = options["type"]
        if kind not in types:
            raise SourceConfigError(
                f"source '{name}': unknown type '{kind}'; installed types are {sorted(types)}. "
                f"A plugin package registers more under the '{ENTRY_POINT_GROUP}' entry points."
            )
        sources[name] = types[kind].from_config(name, {k: v for k, v in options.items() if k != "type"})
    return sources
