from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest

from dashsmith.registry import load_all, load_dashboard
from dashsmith.sources import Source
from dashsmith.sources.clickhouse import ClickHouse
from dashsmith.sources.postgres import Postgres
from dashsmith.stores import Stores
from dashsmith.stores.duckdb import DuckDBStore

# The source names test projects define; queries/<name>.sql runs on DEFAULT.
SOURCES = {"warehouse", "bq"}
DEFAULT = "warehouse"


class FakeSource(Source):
    """Returns canned rows per SQL text; raises for SQL mapped to an exception.

    `batches` maps SQL text to the batches its stream yields: a list of batches, or a callable returning an
    iterator of them. SQL not in `batches` streams its `results` through Source.stream.
    """

    type = "fake"

    def __init__(
        self,
        results: dict[str, object] | None = None,
        name: str = DEFAULT,
        batches: dict[str, list[list[dict]] | Callable[[], Iterator[list[dict]]]] | None = None,
    ):
        super().__init__(name)
        self.results = results or {}
        self.batches = batches or {}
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

    def stream(self, sql: str, label: str, batch_rows: int = 10_000) -> Iterator[list[dict[str, Any]]]:
        if sql not in self.batches:
            yield from super().stream(sql, label, batch_rows)
            return
        self.calls.append((sql, label))
        batches = self.batches[sql]
        yield from batches() if callable(batches) else batches


def clickhouse(handler) -> ClickHouse:
    """A ClickHouse source whose HTTP requests `handler` answers."""
    ch = ClickHouse("wh", "http://ch:8123/", "u", "p", 60, {})
    ch._client = httpx.Client(transport=httpx.MockTransport(handler))
    return ch


@pytest.fixture
def postgres():
    """A Postgres source on DASHSMITH_TEST_POSTGRES_DSN; the tests that use it are skipped without one."""
    dsn = os.environ.get("DASHSMITH_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("DASHSMITH_TEST_POSTGRES_DSN is not set")
    pg = Postgres.from_config("db", {"dsn": dsn})
    yield pg
    pg.close()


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
