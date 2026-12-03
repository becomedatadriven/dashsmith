import asyncio
import textwrap

import pytest

from dashsmith.refresher import Refresher
from dashsmith.registry import DashboardError
from dashsmith.sources import QueryError
from dashsmith.store import Store
from tests.conftest import FakeSource, load, load_root, write_dashboard


def write_transform(folder, name, body):
    (folder / "transforms").mkdir(exist_ok=True)
    (folder / "transforms" / f"{name}.py").write_text(textwrap.dedent(body))


TOTALS = """
    INPUTS = ["rows"]

    def build(rows):
        return [{"total": sum(r["x"] for r in rows)}]
"""


def test_transform_is_a_dataset_after_its_inputs(tmp_path):
    folder = write_dashboard(tmp_path, "transforms-order", queries={"rows": "SELECT 1 AS x"})
    write_transform(folder, "a_totals", TOTALS)
    d = load(folder)
    assert list(d.datasets) == ["rows", "a_totals"]
    assert d.datasets["a_totals"].kind == "python"
    assert d.datasets["a_totals"].inputs == ("rows",)
    assert d.downstream({"rows"}) == {"rows", "a_totals"}


def test_transform_imports_a_helper_from_its_folder(tmp_path):
    folder = write_dashboard(tmp_path, "transforms-helper", queries={"rows": "SELECT 1 AS x"})
    write_transform(folder, "_common", "def double(v):\n    return 2 * v\n")
    write_transform(
        folder,
        "doubled",
        """
        from ._common import double

        INPUTS = ["rows"]

        def build(rows):
            return [{"x": double(r["x"])} for r in rows]
        """,
    )
    d = load(folder)
    assert "_common" not in d.datasets
    assert d.datasets["doubled"].build(rows=[{"x": 3}]) == [{"x": 6}]


@pytest.mark.parametrize(
    "body, message",
    [
        ("def build(rows):\n    return []\n", "needs INPUTS"),
        ("INPUTS = ['rows']\n", "needs a build"),
        ("INPUTS = ['nope']\ndef build(nope):\n    return []\n", "unknown datasets"),
        ("import not_a_module\n", "fails to import"),
    ],
)
def test_broken_transform(tmp_path, body, message):
    folder = write_dashboard(tmp_path, "transforms-broken", queries={"rows": "SELECT 1 AS x"})
    write_transform(folder, "bad", body)
    with pytest.raises(DashboardError, match=message):
        load(folder)


def test_transforms_reading_each_other_in_a_loop(tmp_path):
    folder = write_dashboard(tmp_path, "transforms-loop", queries={"rows": "SELECT 1 AS x"})
    write_transform(folder, "a", "INPUTS = ['b']\ndef build(b):\n    return []\n")
    write_transform(folder, "b", "INPUTS = ['a']\ndef build(a):\n    return []\n")
    with pytest.raises(DashboardError, match="loop"):
        load(folder)


def make(tmp_path, fake):
    folder = write_dashboard(tmp_path / "dashboards", "transforms-run", queries={"rows": "SELECT 1 AS x"})
    write_transform(folder, "totals", TOTALS)
    dashboards = load_root(tmp_path / "dashboards")
    return Refresher(dashboards, Store(tmp_path / "cache"), {"warehouse": fake}), dashboards["transforms-run"]


def run_rounds(r, slug, rounds):
    """Each round: an optional change, then a refresh of the named datasets, all on one event loop."""

    async def go():
        worker = asyncio.create_task(r.worker())
        for change, names in rounds:
            change()
            r.enqueue(slug, names)
            await r._queue.join()
        worker.cancel()

    asyncio.run(go())


def run_queue(r, slug, names):
    run_rounds(r, slug, [(lambda: None, names)])


def test_refreshing_a_query_reruns_the_transforms_that_read_it(tmp_path):
    fake = FakeSource({"SELECT 1 AS x": [{"x": 2}, {"x": 5}]})
    r, d = make(tmp_path, fake)
    seen = []
    run_rounds(
        r,
        d.slug,
        [
            (lambda: None, ["rows"]),
            (
                lambda: (
                    seen.append(r.store.read(d.slug, "totals")["rows"]),
                    fake.results.update({"SELECT 1 AS x": [{"x": 10}]}),
                ),
                ["rows"],
            ),
        ],
    )
    assert seen == [[{"total": 7}]]
    assert r.store.read(d.slug, "totals")["rows"] == [{"total": 10}]


def test_failing_transform_keeps_its_last_rows(tmp_path):
    fake = FakeSource({"SELECT 1 AS x": [{"x": 2}]})
    r, d = make(tmp_path, fake)
    run_rounds(
        r,
        d.slug,
        [(lambda: None, ["rows"]), (lambda: fake.results.update({"SELECT 1 AS x": [{"y": 1}]}), ["rows"])],
    )
    entry = r.store.read(d.slug, "totals")
    assert entry["rows"] == [{"total": 2}]
    assert "KeyError" in entry["error"]


def test_transform_without_input_rows_fails_cleanly(tmp_path):
    fake = FakeSource({"SELECT 1 AS x": QueryError("Code: 241. MEMORY_LIMIT_EXCEEDED")})
    r, d = make(tmp_path, fake)
    run_queue(r, d.slug, ["rows"])
    assert "input rows has no rows yet" in r.store.read(d.slug, "totals")["error"]


def test_transform_is_outdated_when_an_input_is_newer(tmp_path):
    from datetime import UTC, datetime

    fake = FakeSource()
    r, d = make(tmp_path, fake)
    run_queue(r, d.slug, ["rows"])
    assert r.outdated(d, datetime.now(UTC)) == []
    totals = r.store.read(d.slug, "totals")
    r.store.write(d.slug, "totals", {**totals, "attempted_at": "2000-01-01T00:00:00+00:00"})
    assert "totals" in r.outdated(d, datetime.now(UTC))
