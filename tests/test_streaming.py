from datetime import date
from decimal import Decimal

import httpx
import pytest

from dashsmith.sources import QueryError, Source
from dashsmith.sources.bigquery import BigQuery
from tests.conftest import FakeSource, clickhouse
from tests.test_refresher import make


class Batch(list):
    """A batch that counts how many of its kind are alive at once."""

    live = 0
    peak = 0

    def __init__(self, rows):
        super().__init__(rows)
        Batch.live += 1
        Batch.peak = max(Batch.peak, Batch.live)

    def __del__(self):
        Batch.live -= 1


def test_refresh_holds_at_most_two_batches(tmp_path):
    def batches():
        for i in range(50):
            yield Batch([{"i": i * 1000 + j} for j in range(1000)])

    fake = FakeSource(batches={"SELECT 1": batches})
    r, d = make(tmp_path, fake)
    r.run_dataset(d, "a")
    assert r.store.meta("demo", "a").row_count == 50_000
    assert Batch.peak <= 2
    assert r.store.rows("demo", "a")[-1] == {"i": 49_999}


def staging_tables(r) -> list[str]:
    conn = r.store.of("demo", "a")._conn
    return [name for (name,) in conn.execute("SELECT table_name FROM duckdb_tables()").fetchall() if "staging" in name]


def test_error_after_first_batches_keeps_last_good_rows(tmp_path):
    fake = FakeSource(batches={"SELECT 1": [[{"x": 1}]]})
    r, d = make(tmp_path, fake)
    r.run_dataset(d, "a")
    version = r.store.meta("demo", "a").version

    def failing():
        yield [{"x": 2}, {"x": 3}]
        raise QueryError("Code: 241. MEMORY_LIMIT_EXCEEDED")

    fake.batches["SELECT 1"] = failing
    r.run_dataset(d, "a")
    meta = r.store.meta("demo", "a")
    assert r.store.rows("demo", "a") == [{"x": 1}]
    assert "241" in meta.error
    assert meta.version == version
    assert meta.row_count == 1
    assert staging_tables(r) == []


def test_refresh_passes_required_columns_to_the_store(tmp_path):
    fake = FakeSource(batches={"SELECT 1": [[{"x": 1}]]})
    r, d = make(tmp_path, fake)
    r.required_columns = {("demo", "a"): frozenset({"route"})}
    r.run_dataset(d, "a")
    assert "has no column 'route'" in r.store.meta("demo", "a").error
    assert r.store.rows("demo", "a") is None


def test_default_stream_wraps_query_and_normalises():
    class Plugin(Source):
        type = "plugin"

        @classmethod
        def from_config(cls, name, options):
            return cls(name)

        def query(self, sql, label):
            return [{"day": date(2026, 1, d), "amount": Decimal("1.50")} for d in (1, 2, 3)]

    batches = list(Plugin("p").stream("SELECT 1", "demo/rows", batch_rows=2))
    assert batches == [
        [{"day": "2026-01-01", "amount": "1.50"}, {"day": "2026-01-02", "amount": "1.50"}],
        [{"day": "2026-01-03", "amount": "1.50"}],
    ]


def test_clickhouse_stream_yields_batches_and_raises_on_trailing_exception():
    def handler(request):
        return httpx.Response(200, text='{"x":1}\n{"x":2}\n{"x":3}\n{"exception":"Code: 241. boom"}\n')

    it = clickhouse(handler).stream("SELECT 1", "demo/rows", batch_rows=2)
    assert next(it) == [{"x": 1}, {"x": 2}]
    with pytest.raises(QueryError, match="241"):
        list(it)


def test_clickhouse_stream_is_read_only_and_retries_readonly_before_the_first_row():
    seen = []

    def handler(request):
        seen.append(request)
        if "log_comment" in request.url.params:
            return httpx.Response(500, text="Code: 164. DB::Exception: Cannot modify 'log_comment'. (READONLY)")
        return httpx.Response(200, text='{"x":1}\n{"x":2}\n{"x":3}\n')

    ch = clickhouse(handler)
    assert list(ch.stream("SELECT 1", "demo/rows", batch_rows=2)) == [[{"x": 1}, {"x": 2}], [{"x": 3}]]
    assert ch.readonly_user is True
    assert len(seen) == 2
    assert all(request.url.params["readonly"] == "1" for request in seen)


def test_clickhouse_stream_error_status_raises_the_message():
    def handler(request):
        return httpx.Response(404, text="Code: 60. DB::Exception: Unknown table expression identifier 'nope'.")

    with pytest.raises(QueryError, match="Code: 60"):
        list(clickhouse(handler).stream("SELECT * FROM nope", "demo/rows"))


def test_postgres_stream_is_read_only_and_batches(postgres):
    batches = list(postgres.stream("SELECT n FROM generate_series(1, 25) AS n", "demo/series", batch_rows=10))
    assert [len(batch) for batch in batches] == [10, 10, 5]
    assert [row["n"] for batch in batches for row in batch] == list(range(1, 26))
    settings = list(
        postgres.stream(
            "SELECT current_setting('application_name') AS app, current_setting('transaction_read_only') AS ro",
            "demo/labels",
        )
    )
    assert settings == [[{"app": "dashsmith:demo/labels", "ro": "on"}]]
    with pytest.raises(QueryError, match="read-only transaction"):
        list(postgres.stream("CREATE TABLE dashsmith_must_not_exist (x int)", "demo/write"))
    assert postgres.query("SELECT 1 AS x", "demo/after") == [{"x": 1}]


def bigquery(handler) -> BigQuery:
    bq = BigQuery.__new__(BigQuery)
    Source.__init__(bq, "bq")
    bq.project, bq.location, bq.max_bytes_billed, bq.timeout = "proj", "", 10**9, 60
    bq._httpx = httpx
    bq._client = httpx.Client(transport=httpx.MockTransport(handler))
    bq._headers = dict
    return bq


def test_bigquery_stream_yields_each_page():
    schema = {"fields": [{"name": "n", "type": "INTEGER"}]}
    job = {"jobId": "j1", "location": "EU"}

    def page(numbers, token=None):
        body = {
            "jobComplete": True,
            "jobReference": job,
            "schema": schema,
            "rows": [{"f": [{"v": str(n)}]} for n in numbers],
        }
        if token:
            body["pageToken"] = token
        return body

    seen = []

    def handler(request):
        seen.append(request)
        if request.method == "POST":
            return httpx.Response(200, json=page([1, 2], token="next"))
        assert request.url.params["pageToken"] == "next"
        return httpx.Response(200, json=page([3]))

    it = bigquery(handler).stream("SELECT n", "demo/rows")
    assert next(it) == [{"n": 1}, {"n": 2}]
    assert len(seen) == 1
    assert list(it) == [[{"n": 3}]]


def test_clickhouse_exception_row_after_rows_keeps_last_good_rows(tmp_path):
    body = {"text": '{"x":1}\n'}
    source = clickhouse(lambda request: httpx.Response(200, text=body["text"]))
    r, d = make(tmp_path, source)
    r.run_dataset(d, "a")
    version = r.store.meta("demo", "a").version
    body["text"] = '{"x":2}\n{"x":3}\n{"exception":"Code: 241. MEMORY_LIMIT_EXCEEDED"}\n'
    r.run_dataset(d, "a")
    meta = r.store.meta("demo", "a")
    assert r.store.rows("demo", "a") == [{"x": 1}]
    assert "MEMORY_LIMIT_EXCEEDED" in meta.error
    assert meta.version == version
    assert staging_tables(r) == []
