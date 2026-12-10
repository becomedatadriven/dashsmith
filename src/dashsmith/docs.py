"""JSON documents (agent conversations and the like) kept in a SQLite file of their own. They never sit in a
dataset store, so no view can read them."""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from dashsmith.stores.base import StoreError

if TYPE_CHECKING:
    from dashsmith.config import Settings

FILE_NAME = "dashsmith-docs.sqlite"


class DocStore:
    """Documents by (kind, key): one SQLite file, one connection guarded by this store's own lock.

    A put replaces the document and makes it the newest, so the order of `list` is the order of the calls, not
    of the clock."""

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
            self._conn.execute("PRAGMA journal_mode = WAL")
            self._conn.execute("PRAGMA busy_timeout = 30000")
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS docs (kind TEXT, key TEXT, updated_at TEXT, body TEXT, "
                "PRIMARY KEY (kind, key))"
            )
        except (OSError, sqlite3.Error) as exc:
            raise StoreError(f"{path}: {exc}") from exc

    @classmethod
    def for_settings(cls, settings: Settings) -> DocStore:
        """The store in the project's cache folder."""
        return cls(settings.cache_dir / FILE_NAME)

    def _run(self, sql: str, params: tuple) -> list[tuple]:
        with self._lock:
            try:
                return self._conn.execute(sql, params).fetchall()
            except sqlite3.Error as exc:
                raise StoreError(f"{self.path}: {exc}") from exc

    def put(self, kind: str, key: str, body: dict) -> None:
        """Store `body` as the document, replacing any there, with `updated_at` now (UTC, ISO 8601)."""
        stamp = datetime.now(UTC).isoformat(timespec="microseconds")
        self._run(
            "INSERT OR REPLACE INTO docs (kind, key, updated_at, body) VALUES (?, ?, ?, ?)",
            (kind, key, stamp, json.dumps(body)),
        )

    def get(self, kind: str, key: str) -> dict | None:
        """The document, or None when there is none."""
        rows = self._run("SELECT body FROM docs WHERE kind = ? AND key = ?", (kind, key))
        return json.loads(rows[0][0]) if rows else None

    def list(self, kind: str, prefix: str = "") -> list[tuple[str, str]]:
        """The (key, updated_at) of the documents of `kind` whose key starts with `prefix`, last written first."""
        rows = self._run(
            "SELECT key, updated_at FROM docs WHERE kind = ? AND substr(key, 1, ?) = ? ORDER BY rowid DESC",
            (kind, len(prefix), prefix),
        )
        return [(key, updated_at) for key, updated_at in rows]

    def delete(self, kind: str, key: str) -> None:
        """Remove the document; nothing happens when there is none."""
        self._run("DELETE FROM docs WHERE kind = ? AND key = ?", (kind, key))

    def close(self) -> None:
        with self._lock:
            self._conn.close()
