"""Alert state on disk: a `StateStore` over JSON files under the cache directory.

`<root>/_alerts/<source>/<check>.json` holds one check's instances and its evaluation record:

    {
      "_meta": {"last_evaluated_at", "error", "error_refs", "cleared_refs", "error_notified",
                "pending_error_kind"},
      "instances": {
        "<key>": {"instance": InstanceState dict or null, "pending": pending delivery or null}
      }
    }

`instance` is the state that was delivered; `pending` is a transition whose message some notifiers have not
accepted yet: `{"kind", "message", "new_state", "delivered": {notifier: ref}}`. Instance keys are kept only as
mapping keys, never in file names.

`<root>/_alerts/<source>/events.jsonl` is the source's history, one JSON object per line, oldest first.

Every write replaces the whole file atomically (write + rename), and drops instances that are `normal`, carry no
ack and no pending delivery, and whose last message is older than PRUNE_AFTER or that never sent one (a pending
instance that cleared before firing). The store does not lock: a caller holds
`lock(source, check)` around each read-modify-write of a check's file.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from dashsmith.alerting.lifecycle import NORMAL, InstanceKey, InstanceState

ALERTS_DIR = "_alerts"
EVENTS_FILE = "events.jsonl"
# events.jsonl keeps the last KEEP_EVENTS lines; it is trimmed once it grows past TRIM_EVENTS_AT.
KEEP_EVENTS = 1000
TRIM_EVENTS_AT = 1200
PRUNE_AFTER = timedelta(days=30)


def now_utc() -> datetime:
    return datetime.now(UTC)


def default_meta() -> dict:
    return {
        "last_evaluated_at": None,
        "error": None,
        # Notifiers that accepted the [ERROR], and those that accepted the [ERROR CLEARED].
        "error_refs": {},
        "cleared_refs": {},
        "error_notified": False,
        "pending_error_kind": None,
    }


class FileStateStore:
    def __init__(self, root: Path, clock: Callable[[], datetime] = now_utc):
        self.root = root / ALERTS_DIR
        self.clock = clock
        self._locks: dict[tuple[str, str], threading.RLock] = {}
        self._locks_guard = threading.Lock()

    def lock(self, source: str, check: str) -> threading.RLock:
        """The lock that guards one check's state file; the same object for every call with the same names."""
        with self._locks_guard:
            return self._locks.setdefault((source, check), threading.RLock())

    # The file layer: subclasses keep files elsewhere by replacing these four.

    def _read_text(self, path: Path) -> str | None:
        try:
            return path.read_text()
        except FileNotFoundError:
            return None

    def _write_text(self, path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
        os.replace(tmp, path)

    def _append_text(self, path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as fh:
            fh.write(text)

    def _files(self) -> list[Path]:
        if not self.root.is_dir():
            return []
        return sorted(p for p in self.root.glob("*/*.json"))

    # One check's file.

    def _path(self, source: str, check: str) -> Path:
        return self.root / source / f"{check}.json"

    def _read(self, source: str, check: str) -> dict:
        text = self._read_text(self._path(source, check))
        try:
            data = json.loads(text) if text else {}
        except json.JSONDecodeError:
            data = {}
        if not isinstance(data, dict):
            data = {}
        data.setdefault("_meta", default_meta())
        data.setdefault("instances", {})
        return data

    def _prunable(self, entry: dict, cutoff: datetime) -> bool:
        instance = entry.get("instance") or {}
        last = instance.get("last_notified_at")
        return (
            not entry.get("pending")
            and instance.get("state") == NORMAL
            and not instance.get("ack")
            and (last is None or datetime.fromisoformat(last) < cutoff)
        )

    def _write(self, source: str, check: str, data: dict) -> None:
        cutoff = self.clock() - PRUNE_AFTER
        data["instances"] = {k: e for k, e in data["instances"].items() if not self._prunable(e, cutoff)}
        self._write_text(self._path(source, check), json.dumps(data, separators=(",", ":"), default=str))

    def _entry(self, key: InstanceKey) -> dict:
        source, check, item = key
        return self._read(source, check)["instances"].get(item) or {}

    def _update_entry(self, key: InstanceKey, **fields) -> None:
        source, check, item = key
        data = self._read(source, check)
        entry = {"instance": None, "pending": None, **(data["instances"].get(item) or {}), **fields}
        if entry["instance"] is None and entry["pending"] is None:
            data["instances"].pop(item, None)
        else:
            data["instances"][item] = entry
        self._write(source, check, data)

    # StateStore

    def load(self, key: InstanceKey) -> InstanceState | None:
        instance = self._entry(key).get("instance")
        return InstanceState.from_dict(instance) if instance else None

    def load_all(self, source: str | None = None, check: str | None = None) -> dict[InstanceKey, InstanceState]:
        out: dict[InstanceKey, InstanceState] = {}
        for path in self._files():
            file_source, file_check = path.parent.name, path.stem
            if (source is not None and file_source != source) or (check is not None and file_check != check):
                continue
            for item, entry in self._read(file_source, file_check)["instances"].items():
                if entry.get("instance"):
                    out[(file_source, file_check, item)] = InstanceState.from_dict(entry["instance"])
        return out

    def save(self, key: InstanceKey, state: InstanceState) -> None:
        self._update_entry(key, instance=state.to_dict())

    # Pending deliveries

    def load_pending(self, key: InstanceKey) -> dict | None:
        return self._entry(key).get("pending") or None

    def save_pending(self, key: InstanceKey, pending: dict) -> None:
        self._update_entry(key, pending=pending)

    def clear_pending(self, key: InstanceKey) -> None:
        self._update_entry(key, pending=None)

    def save_and_clear_pending(self, key: InstanceKey, state: InstanceState) -> None:
        """Save the state a pending delivery led to and drop the pending record, in one write."""
        self._update_entry(key, instance=state.to_dict(), pending=None)

    def pending_keys(self, source: str, check: str) -> list[str]:
        """Instance keys of the check that have a pending delivery."""
        return [item for item, entry in self._read(source, check)["instances"].items() if entry.get("pending")]

    # The check's evaluation record

    def read_meta(self, source: str, check: str) -> dict:
        return {**default_meta(), **self._read(source, check)["_meta"]}

    def write_meta(self, source: str, check: str, meta: dict) -> None:
        data = self._read(source, check)
        data["_meta"] = meta
        self._write(source, check, data)

    # History

    def append_event(self, source: str, event: dict) -> None:
        path = self.root / source / EVENTS_FILE
        with self.lock(source, EVENTS_FILE):
            self._append_text(path, json.dumps(event, separators=(",", ":"), default=str) + "\n")
            lines = (self._read_text(path) or "").splitlines()
            if len(lines) > TRIM_EVENTS_AT:
                self._write_text(path, "\n".join(lines[-KEEP_EVENTS:]) + "\n")

    def events(self, source: str, limit: int = 50) -> list[dict]:
        """The source's last `limit` events, newest first."""
        lines = (self._read_text(self.root / source / EVENTS_FILE) or "").splitlines()
        out = []
        for line in reversed(lines):
            if len(out) >= limit:
                break
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return out


class MemoryStateStore(FileStateStore):
    """A FileStateStore that keeps its files in memory: nothing touches the disk."""

    def __init__(self, clock: Callable[[], datetime] = now_utc):
        super().__init__(Path("memory"), clock)
        self._texts: dict[Path, str] = {}

    def _read_text(self, path: Path) -> str | None:
        return self._texts.get(path)

    def _write_text(self, path: Path, text: str) -> None:
        self._texts[path] = text

    def _append_text(self, path: Path, text: str) -> None:
        self._texts[path] = self._texts.get(path, "") + text

    def _files(self) -> list[Path]:
        return sorted(p for p in self._texts if p.suffix == ".json")
