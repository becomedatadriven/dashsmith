from __future__ import annotations

import subprocess
import sys
import textwrap
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from dashsmith.registry import load_all, load_dashboard
from dashsmith.sources import Source
from dashsmith.stores import Stores
from dashsmith.stores.duckdb import DuckDBStore

# The source names test projects define; queries/<name>.sql runs on DEFAULT.
SOURCES = {"warehouse", "bq"}
DEFAULT = "warehouse"


class FakeSource(Source):
    """Returns canned rows per SQL text; raises for SQL mapped to an exception."""

    type = "fake"

    def __init__(self, results: dict[str, object] | None = None, name: str = DEFAULT):
        super().__init__(name)
        self.results = results or {}
        self.calls: list[tuple[str, str]] = []

    @classmethod
    def from_config(cls, name, options):
        return cls(name=name)

    def query(self, sql: str, label: str) -> list[dict]:
        self.calls.append((sql, label))
        result = self.results.get(sql, [{"x": 1}])
        if isinstance(result, Exception):
            raise result
        return result


@contextmanager
def held_by_another_process(path: Path) -> Iterator[None]:
    """A second process holds the DuckDB file at path open for the duration of the block."""
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import duckdb, sys, time; db = duckdb.connect(sys.argv[1]); print('ready', flush=True); time.sleep(30)",
            str(path),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout.readline().strip() == "ready"
        yield
    finally:
        holder.kill()
        holder.wait()


def make_stores(tmp_path: Path) -> Stores:
    """Every dataset on one DuckDB file, tmp_path/cache/dashsmith.duckdb."""
    return Stores.single(DuckDBStore.open(tmp_path / "cache" / "dashsmith.duckdb"))


def load(folder: Path):
    return load_dashboard(folder, SOURCES, DEFAULT)


def load_root(root: Path, only: set[str] | None = None):
    return load_all(root, only, SOURCES, DEFAULT)


def write_space(root: Path, name: str, **meta) -> Path:
    folder = root / name
    folder.mkdir(parents=True)
    if meta:
        lines = [f"{k}: {v!r}" if isinstance(v, str) else f"{k}: {v}" for k, v in meta.items()]
        (folder / "space.yml").write_text("\n".join(lines) + "\n")
    return folder


def write_dashboard(
    root: Path, slug: str = "demo", queries: dict[str, str] | None = None, space: str | None = None, **meta
) -> Path:
    folder = (root / space / slug) if space else (root / slug)
    (folder / "queries").mkdir(parents=True)
    body = {"title": "Demo", "owner": "someone@example.com", "refresh": "0 6 * * *", **meta}
    lines = [f"{k}: {v!r}" if isinstance(v, str) else f"{k}: {v}" for k, v in body.items()]
    (folder / "dashboard.yml").write_text("\n".join(lines) + "\n")
    (folder / "index.html").write_text(
        textwrap.dedent(
            """
            <div data-draw="n"></div>
            <script>dash.draw('n', (el) => { el.textContent = dash.data('rows').status; });</script>
            """
        )
    )
    for name, sql in (queries or {"rows": "SELECT 1 AS x"}).items():
        (folder / "queries" / f"{name}.sql").write_text(sql)
    return folder


def write_alert(folder: Path, name: str, body: str) -> Path:
    """alerts/<name>.py in a dashboard folder, from an indented source string."""
    (folder / "alerts").mkdir(exist_ok=True)
    path = folder / "alerts" / f"{name}.py"
    path.write_text(textwrap.dedent(body))
    return path
