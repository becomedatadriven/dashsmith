"""Data sources: the built-in ClickHouse, BigQuery and Postgres, and plugins under the `dashsmith.sources` group."""

from __future__ import annotations

import logging
from importlib.metadata import entry_points
from typing import Any

from dashsmith.sources.base import QueryError, Source, SourceConfigError

ENTRY_POINT_GROUP = "dashsmith.sources"

log = logging.getLogger("dashsmith.sources")

__all__ = ["QueryError", "Source", "SourceConfigError", "Unavailable", "available", "build_sources"]


def available() -> dict[str, type[Source]]:
    """Source classes by `type`: the built-ins, then plugins, which may replace a built-in of the same type."""
    from dashsmith.sources.bigquery import BigQuery
    from dashsmith.sources.clickhouse import ClickHouse
    from dashsmith.sources.postgres import Postgres

    types: dict[str, type[Source]] = {ClickHouse.type: ClickHouse, BigQuery.type: BigQuery, Postgres.type: Postgres}
    for ep in entry_points(group=ENTRY_POINT_GROUP):
        cls = ep.load()
        if not (isinstance(cls, type) and issubclass(cls, Source)):
            raise SourceConfigError(f"entry point {ep.name} = {ep.value} is not a dashsmith Source subclass")
        types[getattr(cls, "type", ep.name)] = cls
    return types


class Unavailable(Source):
    """A source that could not be built: every query on it fails with the reason."""

    type = "unavailable"

    def __init__(self, name: str, reason: str):
        super().__init__(name)
        self.reason = reason

    @classmethod
    def from_config(cls, name: str, options: dict[str, Any]) -> Unavailable:
        return cls(name, "no options")

    def query(self, sql: str, label: str) -> list[dict[str, Any]]:
        raise QueryError(f"source '{self.name}' is not available: {self.reason}")


def build_sources(config: dict[str, dict], strict: bool = True) -> dict[str, Source]:
    """One Source per entry of dashsmith.yml's `sources`, built from its options.

    With strict=False a source whose options fail (a missing key, unreadable credentials) becomes Unavailable,
    so only the datasets on it fail and the rest of the project still runs. An unknown type always raises."""
    types = available()
    sources: dict[str, Source] = {}
    for name, options in config.items():
        kind = options["type"]
        if kind not in types:
            raise SourceConfigError(
                f"source '{name}': unknown type '{kind}'; installed types are {sorted(types)}. "
                f"A plugin package registers more under the '{ENTRY_POINT_GROUP}' entry points."
            )
        try:
            sources[name] = types[kind].from_config(name, {k: v for k, v in options.items() if k != "type"})
        except Exception as exc:
            if strict:
                raise
            log.warning("source '%s' is not available: %s", name, exc)
            sources[name] = Unavailable(name, str(exc))
    return sources
