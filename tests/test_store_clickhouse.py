import json
import os
import secrets
import time
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest

from dashsmith.sources import QueryError
from dashsmith.sql.compose import Shadow, compose
from dashsmith.sql.params import translate
from dashsmith.stores import available
from dashsmith.stores.base import (
    MAX_IDENTIFIER_BYTES,
    ROW_ORDINAL,
    STAGING_PREFIX,
    StoreError,
    ViewTimeoutError,
    table_name,
)
from dashsmith.stores.clickhouse import ClickHouseStore
from tests.test_store_values import ROWS


@dataclass
class Sent:
    sql: str
    data: str | None
    params: dict


class Server:
    """Answers every request with an empty 200, or with the text of the first `answers` key its SQL contains."""

    def __init__(self, answers: dict[str, str] | None = None):
        self.answers = answers or {}
        self.sent: list[Sent] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        body = request.content.decode()
        if "query" in params:
            sent = Sent(params.pop("query"), body, params)
        else:
            sent = Sent(body, None, params)
        self.sent.append(sent)
        for key, answer in self.answers.items():
            if key in sent.sql:
                return httpx.Response(200, text=answer)
        return httpx.Response(200, text="")

    def statements(self) -> list[str]:
        return [s.sql for s in self.sent]


def mock_store(server: Server) -> ClickHouseStore:
    """A store on `server` whose writes all name the staging table `_dashsmith_staging_test`."""
    store = ClickHouseStore(
        "ch",
        "http://ch:8123/",
        user="writer",
        password="p",
        database="cache",
        max_execution_time=60,
        transport=httpx.MockTransport(server),
    )
    store._staging_table = lambda slug, dataset: "_dashsmith_staging_test"
    return store


def replace(store, batches, slug="demo", dataset="t", **kwargs):
    return store.replace(slug, dataset, batches, attempted_at="t1", source_hash="h", started=time.monotonic(), **kwargs)


def test_clickhouse_is_a_built_in_store():
    assert available()["clickhouse"] is ClickHouseStore
    assert ClickHouseStore.requires == ("httpx", "clickhouse")


def test_opening_creates_the_meta_table():
    server = Server()
    mock_store(server)
    assert server.statements() == [
        "CREATE TABLE IF NOT EXISTS `cache`.`_dashsmith_datasets` (slug String, dataset String, "
        "attempted_at String, refreshed_at Nullable(String), duration_ms Nullable(Int64), source_hash String, "
        "error Nullable(String), row_count Nullable(Int64), columns String, version UInt64) "
        "ENGINE = ReplacingMergeTree(version) ORDER BY (slug, dataset)"
    ]
    assert server.sent[0].params["database"] == "cache"


def test_create_table_sql():
    server = Server()
    replace(mock_store(server), [[{"i": 1, "s": "a", "d": "2026-01-02", "j": [1]}]])
    create = [sql for sql in server.statements() if sql.startswith("CREATE TABLE `cache`")]
    assert create == [
        f"CREATE TABLE `cache`.`_dashsmith_staging_test` (`{ROW_ORDINAL}` UInt64, `i` Nullable(Int64), "
        "`s` Nullable(String), `d` Nullable(Date32), `j` Nullable(String)) "
        f"ENGINE = MergeTree ORDER BY `{ROW_ORDINAL}`"
    ]


def test_insert_body_is_json_each_row_with_row_numbers():
    server = Server()
    replace(mock_store(server), [[{"x": 1, "y": "a"}, {"x": 2, "y": None}], [{"x": 3, "y": [1, "é"]}]])
    inserts = [s for s in server.sent if s.sql.startswith("INSERT INTO `cache`.`_dashsmith_staging_test`")]
    assert [s.sql for s in inserts] == [
        f"INSERT INTO `cache`.`_dashsmith_staging_test` (`{ROW_ORDINAL}`, `x`, `y`) FORMAT JSONEachRow"
    ] * 2
    lines = [json.loads(line) for s in inserts for line in s.data.splitlines()]
    assert lines == [
        {ROW_ORDINAL: 0, "x": 1, "y": "a"},
        {ROW_ORDINAL: 1, "x": 2, "y": None},
        {ROW_ORDINAL: 2, "x": 3, "y": '[1, "é"]'},
    ]
    assert inserts[0].params["async_insert"] == "0"


def test_swap_uses_exchange_when_table_exists():
    server = Server({"EXISTS TABLE": '{"result":1}\n'})
    meta = replace(mock_store(server), [[{"x": 1}]])
    heads = [" ".join(sql.split()[:3]) for sql in server.statements()[1:]]
    assert heads == [
        "CREATE TABLE `cache`.`_dashsmith_staging_test`",
        "INSERT INTO `cache`.`_dashsmith_staging_test`",
        "SELECT attempted_at, source_hash,",
        "EXISTS TABLE `cache`.`demo__t`",
        "EXCHANGE TABLES `cache`.`_dashsmith_staging_test`",
        "INSERT INTO `cache`.`_dashsmith_datasets`",
        "DROP TABLE IF",
    ]
    assert server.statements()[5] == "EXCHANGE TABLES `cache`.`_dashsmith_staging_test` AND `cache`.`demo__t`"
    assert server.statements()[-1] == "DROP TABLE IF EXISTS `cache`.`_dashsmith_staging_test`"
    written = json.loads(server.sent[6].data)
    assert (written["version"], written["row_count"], written["columns"]) == (meta.version, 1, '[["x", "int"]]')
    assert meta.version > 1


def test_swap_renames_when_table_is_new():
    server = Server({"EXISTS TABLE": '{"result":0}\n'})
    replace(mock_store(server), [[{"x": 1}]])
    assert "RENAME TABLE `cache`.`_dashsmith_staging_test` TO `cache`.`demo__t`" in server.statements()
    assert not any(sql.startswith("EXCHANGE") for sql in server.statements())


def test_meta_is_read_with_final_and_bound_params():
    server = Server()
    assert mock_store(server).meta("demo", "it's") is None
    read = server.sent[-1]
    assert "FROM `cache`.`_dashsmith_datasets` FINAL" in read.sql
    assert "slug = {slug:String} AND dataset = {dataset:String}" in read.sql
    assert (read.params["param_slug"], read.params["param_dataset"]) == ("demo", "it's")


def test_view_runs_with_readonly_2_and_bound_params():
    rows = '["state", "total"]\n["String", "Nullable(Int64)"]\n["N", 30]\n["S", 7]\n["C", 1]\n'
    server = Server({"dashsmith:demo/view:v": rows})
    result = mock_store(server).run_view(
        "SELECT state, total FROM big WHERE state = {state:String}",
        {"param_state": "N"},
        max_rows=2,
        timeout_s=30,
        label="demo/view:v",
    )
    sent = server.sent[-1]
    assert sent.sql == "/* dashsmith:demo/view:v */\nSELECT state, total FROM big WHERE state = {state:String}"
    assert {k: sent.params[k] for k in sent.params if k != "default_format"} == {
        "database": "cache",
        "readonly": "2",
        "param_state": "N",
        "max_execution_time": "30",
        "max_result_rows": "3",
        "result_overflow_mode": "break",
        "log_comment": "dashsmith:demo/view:v",
        "wait_end_of_query": "1",
        "output_format_json_quote_64bit_integers": "0",
        "output_format_json_quote_decimals": "0",
    }
    assert result.rows == [{"state": "N", "total": 30}, {"state": "S", "total": 7}]
    assert result.truncated is True
    assert result.types == ("string", "int")


def test_view_timeout_is_a_view_timeout_error():
    def handler(request):
        return httpx.Response(
            408, headers={"X-ClickHouse-Exception-Code": "159"}, text='["Code: 159. Timeout exceeded"]\n'
        )

    store = mock_store(Server())
    store._client = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(ViewTimeoutError, match="view timed out after 1.5 s"):
        store.run_view("SELECT 1", {}, max_rows=1, timeout_s=1.5, label="demo/view:v")


def test_type_widening_sends_alter_modify_column():
    server = Server()
    replace(mock_store(server), [[{"x": 1, "s": "a"}], [{"x": 0.5, "s": 2}]])
    alters = [sql for sql in server.statements() if sql.startswith("ALTER TABLE")]
    assert alters == [
        "ALTER TABLE `cache`.`_dashsmith_staging_test` MODIFY COLUMN `x` Nullable(Float64)",
        "ALTER TABLE `cache`.`_dashsmith_staging_test` MODIFY COLUMN `s` Nullable(String)",
        "ALTER TABLE `cache`.`_dashsmith_staging_test` UPDATE `s` = toJSONString(`s`) WHERE `s` IS NOT NULL",
    ]
    assert all(s.params["mutations_sync"] == "2" for s in server.sent if s.sql.startswith("ALTER TABLE"))


def test_a_server_error_while_writing_is_a_store_error_and_drops_staging():
    def handler(request):
        if request.url.params.get("query", "").startswith("INSERT INTO `cache`.`_dashsmith_staging_test`"):
            return httpx.Response(500, headers={"X-ClickHouse-Exception-Code": "27"}, text="Code: 27. Cannot parse")
        sent.append(request.content.decode())
        return httpx.Response(200, text="")

    sent: list[str] = []
    store = mock_store(Server())
    store._client = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(StoreError, match="dataset 'demo/t' could not be stored: Code: 27. Cannot parse"):
        replace(store, [[{"x": 1}]])
    assert sent[-1] == "DROP TABLE IF EXISTS `cache`.`_dashsmith_staging_test`"
    assert not any(sql.startswith("INSERT INTO `cache`.`_dashsmith_datasets`") for sql in sent)


def test_from_config_needs_host_and_database(tmp_path):
    with pytest.raises(Exception, match="host"):
        ClickHouseStore.from_config("ch", {"database": "cache"}, root=tmp_path, cache_dir=tmp_path)
    with pytest.raises(Exception, match="database"):
        ClickHouseStore.from_config("ch", {"host": "ch"}, root=tmp_path, cache_dir=tmp_path)


# Integration: a ClickHouse server at DASHSMITH_TEST_CLICKHOUSE_URL, e.g. http://default:test@localhost:8123.


@pytest.fixture
def ch_store(tmp_path):
    url = os.environ.get("DASHSMITH_TEST_CLICKHOUSE_URL")
    if not url:
        pytest.skip("DASHSMITH_TEST_CLICKHOUSE_URL is not set")
    parsed = httpx.URL(url)
    database = f"dashsmith_test_{secrets.token_hex(4)}"
    admin = httpx.Client(auth=(parsed.username or "default", parsed.password or ""))
    server = str(parsed.copy_with(username=None, password=None))

    def run(sql: str) -> str:
        response = admin.post(server, params={"database": database}, content=sql.encode())
        assert response.status_code == 200, response.text
        return response.text

    admin.post(server, content=f"CREATE DATABASE {database}".encode()).raise_for_status()
    options = {
        "host": parsed.host,
        "port": parsed.port or 8123,
        "user": parsed.username or "default",
        "password": parsed.password or "",
        "database": database,
    }
    store = ClickHouseStore.from_config("ch", options, root=tmp_path, cache_dir=tmp_path)
    store.run_admin = run
    store.test_options = options
    try:
        yield store
    finally:
        store.close()
        admin.post(server, content=f"DROP DATABASE IF EXISTS {database}".encode())
        admin.close()


def tables(store) -> list[str]:
    return store.run_admin("SELECT name FROM system.tables WHERE database = currentDatabase() ORDER BY name").split()


def test_clickhouse_store_round_trips_values(ch_store):
    meta = replace(ch_store, [ROWS[:1], ROWS[1:]])
    assert json.dumps(ch_store.rows("demo", "t")) == json.dumps(ROWS)
    types = {c.name: c.type for c in meta.columns}
    assert types == {
        "i": "int",
        "big": "int",
        "huge": "json",
        "f": "float",
        "s": "string",
        "e": "string",
        "b": "bool",
        "n": "string",
        "d": "date",
        "ts": "string",
        "nested": "json",
        "obj": "json",
    }
    assert ch_store.meta("demo", "t") == meta and meta.version > 0 and meta.row_count == 2
    entry = ch_store.read("demo", "t")
    assert entry["rows"] == ROWS and entry["refreshed_at"] == "t1"


def test_clickhouse_store_widens_columns_across_batches(ch_store):
    meta = replace(
        ch_store,
        [
            [{"a": 1, "b": "x", "c": "2026-01-01", "g": 0.5, "z": None}],
            [{"a": 0.5, "b": 1, "c": "x", "g": True, "z": 3}, {}],
        ],
    )
    assert {c.name: c.type for c in meta.columns} == {"a": "float", "b": "json", "c": "string", "g": "json", "z": "int"}
    assert ch_store.rows("demo", "t") == [
        {"a": 1.0, "b": "x", "c": "2026-01-01", "g": 0.5, "z": None},
        {"a": 0.5, "b": 1, "c": "x", "g": True, "z": 3},
        {"a": None, "b": None, "c": None, "g": None, "z": None},
    ]
    assert isinstance(ch_store.rows("demo", "t")[0]["a"], float)


def test_clickhouse_failed_replace_keeps_previous_rows(ch_store):
    first = replace(ch_store, [[{"x": 1}]])

    def batches():
        yield [{"x": 2}]
        raise QueryError("Code: 241. MEMORY_LIMIT_EXCEEDED")

    with pytest.raises(QueryError):
        replace(ch_store, batches())
    assert ch_store.rows("demo", "t") == [{"x": 1}] and ch_store.meta("demo", "t").version == first.version
    assert tables(ch_store) == ["_dashsmith_datasets", "demo__t"]

    ch_store.record_failure("demo", "t", attempted_at="t2", error="boom")
    meta = ch_store.meta("demo", "t")
    assert (meta.error, meta.attempted_at, meta.refreshed_at, meta.version) == ("boom", "t2", "t1", first.version)
    assert ch_store.rows("demo", "t") == [{"x": 1}]

    second = replace(ch_store, [[{"x": 3}, {"x": 4}]])
    assert second.version > first.version and second.error is None
    assert ch_store.rows("demo", "t") == [{"x": 3}, {"x": 4}]
    assert tables(ch_store) == ["_dashsmith_datasets", "demo__t"]


def test_clickhouse_dates_outside_1970_to_2149_read_back_as_written(ch_store):
    rows = [{"d": "1900-01-01"}, {"d": "1950-01-01"}, {"d": "2200-06-01"}, {"d": "2299-12-31"}]
    meta = replace(ch_store, [rows])
    assert {c.name: c.type for c in meta.columns} == {"d": "date"}
    assert ch_store.rows("demo", "t") == rows


def test_clickhouse_view_filters_by_dates_outside_1970_to_2149(ch_store):
    rows = [{"d": "1950-01-01", "n": 1}, {"d": "1970-01-01", "n": 2}, {"d": "2200-06-01", "n": 3}]
    meta = replace(ch_store, [rows], slug="explorer", dataset="days")
    dialect = ch_store.dialect
    types = {"d": ("date", False), "ds": ("date", True)}
    shadow = Shadow("days", dialect.quote(table_name("explorer", "days")), tuple(c.name for c in meta.columns), ())

    def run(sql, values):
        translated = translate(sql, types, dialect)
        composed = compose(translated.sql, [shadow], dialect, types)
        params = dialect.bind({name: values.get(name) for name in translated.names}, types)
        return ch_store.run_view(composed, params, max_rows=10, timeout_s=10, label="explorer/view:v").rows

    assert run("SELECT n FROM days WHERE d = :d", {"d": "1950-01-01"}) == [{"n": 1}]
    assert run("SELECT n FROM days WHERE d = :d", {"d": "2200-06-01"}) == [{"n": 3}]
    assert run("SELECT n FROM days WHERE d IN :ds ORDER BY n", {"ds": ["1950-01-01", "2200-06-01"]}) == [
        {"n": 1},
        {"n": 3},
    ]


def test_clickhouse_empty_result_drops_the_table(ch_store):
    first = replace(ch_store, [[{"x": 1}]])
    meta = replace(ch_store, [[]])
    assert (meta.row_count, meta.columns) == (0, ()) and meta.version > first.version
    assert ch_store.rows("demo", "t") == []
    assert tables(ch_store) == ["_dashsmith_datasets"]


def test_clickhouse_restore_writes_meta_and_rows(ch_store):
    ch_store.write("demo", "t", {"attempted_at": "a", "refreshed_at": "a", "source_hash": "h", "rows": [{"k": "v"}]})
    assert ch_store.read("demo", "t") == {
        "refreshed_at": "a",
        "attempted_at": "a",
        "duration_ms": None,
        "source_hash": "h",
        "error": None,
        "rows": [{"k": "v"}],
    }
    assert ch_store.meta("demo", "t").version > 0


def test_clickhouse_view_with_filters(ch_store):
    rows = [
        {"state": "N", "year": 2026, "amount": 10},
        {"state": "N", "year": 2026, "amount": 20},
        {"state": "N", "year": 2025, "amount": 5},
        {"state": "S", "year": 2026, "amount": 7},
        {"state": "C", "year": 2026, "amount": 1},
    ]
    meta = replace(ch_store, [rows], slug="explorer", dataset="big")
    dialect = ch_store.dialect
    types = {"state": ("string", True), "year": ("int", False), "__row_state": ("string", True)}
    shadow = Shadow(
        name="big",
        table=dialect.quote(table_name("explorer", "big")),
        columns=tuple(c.name for c in meta.columns),
        predicates=(("state", "__row_state"),),
    )

    def run(sql, values, max_rows=100):
        translated = translate(sql, types, dialect)
        composed = compose(translated.sql, [shadow], dialect, types)
        used = {name: values.get(name) for name in translated.names}
        params = dialect.bind({**used, "__row_state": values["__row_state"]}, types)
        return ch_store.run_view(composed, params, max_rows=max_rows, timeout_s=10, label="explorer/view:v")

    by_state = (
        "SELECT state, sum(amount) AS total FROM big\n"
        "WHERE state IN :state AND year = :year GROUP BY state ORDER BY state"
    )
    result = run(by_state, {"state": ["N", "S"], "year": 2026, "__row_state": ["N", "S", "C"]})
    assert result.rows == [{"state": "N", "total": 30}, {"state": "S", "total": 7}]
    assert result.types == ("string", "int") and result.truncated is False
    assert run(by_state, {"state": [], "year": 2026, "__row_state": ["C"]}).rows == [{"state": "C", "total": 1}]
    assert run(by_state, {"state": [], "year": 2026, "__row_state": []}).rows == []

    everything = run("SELECT * FROM big ORDER BY amount", {"__row_state": ["N", "S", "C"]}, max_rows=2)
    assert everything.rows == [{"state": "C", "year": 2026, "amount": 1}, {"state": "N", "year": 2025, "amount": 5}]
    assert everything.truncated is True


def test_clickhouse_view_cannot_write(ch_store):
    with pytest.raises(StoreError, match="READONLY|readonly"):
        ch_store.run_view("CREATE TABLE x (a Int8) ENGINE = Memory", {}, max_rows=1, timeout_s=5, label="v")


def test_clickhouse_view_times_out(ch_store):
    with pytest.raises(ViewTimeoutError, match="view timed out after 1 s"):
        ch_store.run_view(
            "SELECT sum(cityHash64(number)) FROM numbers(100000000000)", {}, max_rows=1, timeout_s=1, label="v"
        )


def test_validate_run_writes_under_a_validate_slug_and_drops_it(ch_store, tmp_path, monkeypatch, capsys):
    from dashsmith import validate as validate_module
    from tests.conftest import FakeSource
    from tests.test_validate import views_project
    from tests.test_views import ROWS as VIEW_ROWS

    replace(ch_store, [[{"state": "live", "year": 1, "amount": 1}]], slug="explorer", dataset="big")
    fake = FakeSource({"SELECT big": VIEW_ROWS, "SELECT small": [{"x": 1}]})
    monkeypatch.setattr(validate_module, "build_sources", lambda config, strict: {"warehouse": fake})
    written = []
    original = ClickHouseStore.replace

    def spy(self, slug, dataset, batches, **kwargs):
        written.append((slug, dataset))
        return original(self, slug, dataset, batches, **kwargs)

    monkeypatch.setattr(ClickHouseStore, "replace", spy)
    settings = views_project(
        tmp_path, stores={"ch": {"type": "clickhouse", **ch_store.test_options}}, default_store="ch"
    )
    assert validate_module.validate(settings, [], run=True) == 0, capsys.readouterr()
    assert "  ok   view by_state: 3 rows in " in capsys.readouterr().out
    assert sorted(written) == [("dashsmith_validate__explorer", "big"), ("dashsmith_validate__explorer", "small")]
    assert tables(ch_store) == ["_dashsmith_datasets", "explorer__big"]
    assert ch_store.run_admin("SELECT DISTINCT slug FROM _dashsmith_datasets FINAL").split() == ["explorer"]
    assert ch_store.rows("explorer", "big") == [{"state": "live", "year": 1, "amount": 1}]


def second_writer(ch_store) -> ClickHouseStore:
    """Another store on the same database: a second process writing it."""
    return ClickHouseStore.from_config("ch", ch_store.test_options, root=Path("."), cache_dir=Path("."))


def test_clickhouse_a_second_writer_during_a_load_keeps_both_writes_whole(ch_store):
    replace(ch_store, [[{"x": 0}]])
    other = second_writer(ch_store)
    written = {}

    def batches():
        yield [{"x": 1}]
        # The second writer loads and swaps in its rows while the first is half-way through its load.
        written["other"] = replace(other, [[{"x": 2}, {"x": 2}]])
        yield [{"x": 1}]

    try:
        mine = replace(ch_store, batches())
    finally:
        other.close()
    assert ch_store.rows("demo", "t") == [{"x": 1}, {"x": 1}]
    assert ch_store.meta("demo", "t") == mine
    assert mine.version > written["other"].version
    assert tables(ch_store) == ["_dashsmith_datasets", "demo__t"]


def test_clickhouse_two_writers_never_store_one_version_twice(ch_store, monkeypatch):
    first = replace(ch_store, [[{"x": 0}]])
    other = second_writer(ch_store)
    written = {}
    exists = ch_store._exists

    def interleaved(table):
        # The second writer stores its rows after the first read the previous version and before it swaps.
        if "other" not in written:
            written["other"] = replace(other, [[{"x": 2}]])
        return exists(table)

    monkeypatch.setattr(ch_store, "_exists", interleaved)
    try:
        mine = replace(ch_store, [[{"x": 1}]])
    finally:
        other.close()
    versions = {first.version, written["other"].version, mine.version}
    assert len(versions) == 3
    assert ch_store.meta("demo", "t").version == mine.version
    assert ch_store.rows("demo", "t") == [{"x": 1}]


def test_clickhouse_staging_tables_are_unique_per_write_and_fit_the_identifier_budget():
    store = mock_store(Server())
    slug, dataset = "s" * 40, "d" * 40
    names = {ClickHouseStore._staging_table(store, slug, dataset) for _ in range(20)}
    assert len(names) == 20
    assert all(name.startswith(STAGING_PREFIX) and len(name.encode()) <= MAX_IDENTIFIER_BYTES for name in names)
    assert len({name[:-9] for name in names}) == 1


def test_clickhouse_drop_removes_staging_tables_a_stopped_write_left(ch_store):
    replace(ch_store, [[{"x": 1}]])
    left = ClickHouseStore._staging_table(ch_store, "demo", "t")
    other = ClickHouseStore._staging_table(ch_store, "demo", "u")
    for name in (left, other):
        ch_store.run_admin(f"CREATE TABLE {name} (x Int64) ENGINE = MergeTree ORDER BY x")
    ch_store.drop("demo", "t")
    assert tables(ch_store) == sorted(["_dashsmith_datasets", other])
