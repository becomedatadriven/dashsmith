"""Last result of every dataset, one JSON file each under the cache dir."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any


class Store:
    def __init__(self, root: Path):
        self.root = root

    def _path(self, slug: str, dataset: str) -> Path:
        return self.root / slug / f"{dataset}.json"

    def read(self, slug: str, dataset: str) -> dict[str, Any] | None:
        try:
            return json.loads(self._path(slug, dataset).read_text())
        except FileNotFoundError:
            return None
        except json.JSONDecodeError:
            return None

    def write(self, slug: str, dataset: str, entry: dict[str, Any]) -> None:
        path = self._path(slug, dataset)
        path.parent.mkdir(parents=True, exist_ok=True)
        # Readers never see a half-written file.
        fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
        with os.fdopen(fd, "w") as fh:
            json.dump(entry, fh, separators=(",", ":"), default=str)
        os.replace(tmp, path)
