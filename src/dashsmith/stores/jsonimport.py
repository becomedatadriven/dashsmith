"""Imports the JSON cache files that a project's cache_dir still holds: `<cache_dir>/<slug>/<dataset>.json`, one
per dataset, an object with the dataset's metadata keys and its "rows".

Only datasets of the loaded dashboards are imported, and only when their store has nothing recorded for them. An
imported file moves to `<cache_dir>/_imported/<slug>/<dataset>.json`; a file that cannot be imported stays where
it is."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING

from dashsmith.stores.base import DatasetMeta, StoreError

if TYPE_CHECKING:
    from dashsmith.registry import Dashboard
    from dashsmith.stores import Stores

log = logging.getLogger("dashsmith.stores")

IMPORTED_DIR = "_imported"


def _load(path: Path) -> tuple[DatasetMeta, list[dict] | None]:
    entry = json.loads(path.read_text())
    if not isinstance(entry, dict):
        raise ValueError("the file is not a JSON object")
    rows = entry.get("rows")
    if rows is not None and not (isinstance(rows, list) and all(isinstance(r, dict) for r in rows)):
        raise ValueError('"rows" is not a list of objects')
    # With rows, restore sets row_count; without, the metadata must say "not loaded".
    return DatasetMeta.from_entry(entry), rows


def import_json_cache(cache_dir: Path, stores: Stores, dashboards: dict[str, Dashboard]) -> list[str]:
    """Import the JSON cache files of the datasets of `dashboards`; returns the `slug/dataset` names imported."""
    imported = []
    for slug, dashboard in dashboards.items():
        for name in dashboard.datasets:
            path = cache_dir / slug / f"{name}.json"
            try:
                if not path.is_file() or stores.meta(slug, name) is not None:
                    continue
                meta, rows = _load(path)
                stores.restore(slug, name, meta, rows)
                target = cache_dir / IMPORTED_DIR / slug / path.name
                target.parent.mkdir(parents=True, exist_ok=True)
                os.replace(path, target)
            except (OSError, ValueError, TypeError, RecursionError, StoreError) as exc:
                log.warning("could not import %s: %s", path, exc)
                continue
            log.info("imported %s/%s from %s", slug, name, path)
            imported.append(f"{slug}/{name}")
    return imported
