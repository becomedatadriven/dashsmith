"""JSON documents kept in a store: DuckDB always, Postgres and ClickHouse when their test servers are configured."""

import pytest

from dashsmith.stores.base import DOCS_TABLE, Store, StoreError
from dashsmith.stores.duckdb import DuckDBStore
from tests.test_store_clickhouse import ch_store  # noqa: F401 - fixture
from tests.test_store_postgres import pg_store  # noqa: F401 - fixture


@pytest.fixture(params=["duckdb", "postgres", "clickhouse"])
def store(request, tmp_path):
    if request.param == "duckdb":
        found = DuckDBStore.open(tmp_path / "docs.duckdb")
        yield found
        found.close()
    else:
        yield request.getfixturevalue("pg_store" if request.param == "postgres" else "ch_store")


def test_docs_round_trip(store):
    store.docs_put("conversation", "a1", {"messages": [{"role": "user", "text": "hi"}]})
    assert store.docs_get("conversation", "a1") == {"messages": [{"role": "user", "text": "hi"}]}
    store.docs_put("conversation", "a1", {"messages": []})
    assert store.docs_get("conversation", "a1") == {"messages": []}
    assert store.docs_get("conversation", "missing") is None
    assert store.docs_get("other", "a1") is None


def test_docs_keep_any_json_and_any_key(store):
    body = {"text": 'café ☃ "quoted" \\ back', "n": [1, 2.5, None, True], "nested": {"a": {}}}
    store.docs_put("k", 'it\'s/a "key"', body)
    assert store.docs_get("k", 'it\'s/a "key"') == body


def test_docs_list_by_prefix_newest_first(store):
    store.docs_put("k", "x/1", {})
    store.docs_put("k", "x/2", {})
    store.docs_put("k", "y/1", {})
    store.docs_put("other", "x/3", {})
    assert [key for key, _ in store.docs_list("k", "x/")] == ["x/2", "x/1"]
    assert [key for key, _ in store.docs_list("k")] == ["y/1", "x/2", "x/1"]
    assert store.docs_list("k", "z") == []


def test_docs_list_matches_the_prefix_literally(store):
    store.docs_put("k", "a_b", {})
    store.docs_put("k", "axb", {})
    store.docs_put("k", "a%", {})
    assert [key for key, _ in store.docs_list("k", "a_")] == ["a_b"]
    assert [key for key, _ in store.docs_list("k", "a%")] == ["a%"]


def test_docs_list_gives_updated_at_as_utc_iso_and_a_put_refreshes_it(store):
    store.docs_put("k", "a", {})
    store.docs_put("k", "b", {})
    (_, first), (_, second) = reversed(store.docs_list("k"))
    assert first.endswith("+00:00") and len(first) == len("2026-12-10T12:00:00.123456+00:00")
    assert first <= second
    store.docs_put("k", "a", {"again": True})
    assert [key for key, _ in store.docs_list("k")] == ["a", "b"]


def test_docs_delete(store):
    store.docs_put("k", "a", {})
    store.docs_put("k", "b", {})
    store.docs_delete("k", "a")
    assert store.docs_get("k", "a") is None
    assert [key for key, _ in store.docs_list("k")] == ["b"]
    store.docs_delete("k", "missing")


def test_docs_are_not_datasets(store):
    store.docs_put("k", "a", {})
    assert store.meta("k", "a") is None
    assert store.rows("k", "a") is None


def test_duckdb_docs_survive_a_reopen(tmp_path):
    path = tmp_path / "docs.duckdb"
    first = DuckDBStore.open(path)
    first.docs_put("k", "a", {"x": 1})
    first.close()
    second = DuckDBStore.open(path)
    try:
        assert second.docs_get("k", "a") == {"x": 1}
    finally:
        second.close()


def test_the_docs_table_is_created_on_first_use(tmp_path):
    found = DuckDBStore.open(None)
    try:
        names = lambda: {r[0] for r in found.connection().execute("SELECT table_name FROM duckdb_tables()").fetchall()}  # noqa: E731
        assert DOCS_TABLE not in names()
        found.docs_put("k", "a", {})
        assert DOCS_TABLE in names()
    finally:
        found.close()


def test_the_built_in_stores_keep_documents():
    from dashsmith.stores import available

    assert all(cls.supports_docs for cls in available().values())


def test_a_store_without_documents_says_so():
    class Plain(Store):
        type = "plain"

        from_config = meta = rows = replace = record_failure = restore = run_view = classmethod(lambda *a, **k: None)

    plain = Plain("plain")
    assert Plain.supports_docs is False
    for call in (
        lambda: plain.docs_put("k", "a", {}),
        lambda: plain.docs_get("k", "a"),
        lambda: plain.docs_list("k"),
        lambda: plain.docs_delete("k", "a"),
    ):
        with pytest.raises(StoreError, match="store plain cannot keep documents"):
            call()


def test_clickhouse_docs_statements():
    from tests.test_store_clickhouse import Server, mock_store

    server = Server({"FROM `cache`.`_dashsmith_docs` FINAL WHERE kind": '{"body":"{\\"a\\": 1}"}\n'})
    ch = mock_store(server)
    ch.docs_put("k", "a", {"a": 1})
    assert ch.docs_get("k", "a") == {"a": 1}
    ch.docs_delete("k", "a")
    statements = server.statements()
    assert any(
        "CREATE TABLE IF NOT EXISTS `cache`.`_dashsmith_docs`" in s
        and "updated_at DateTime64(6, 'UTC')" in s
        and "ReplacingMergeTree(updated_at) ORDER BY (kind, key)" in s
        for s in statements
    )
    put = next(s for s in server.sent if s.sql.startswith("INSERT INTO `cache`.`_dashsmith_docs`"))
    assert '"body": "{\\"a\\": 1}"' in put.data and "T" not in put.data.split('"updated_at": "')[1][:26]
    assert any(s.startswith("DELETE FROM `cache`.`_dashsmith_docs` WHERE kind") for s in statements)
    assert sum(s.startswith("CREATE TABLE IF NOT EXISTS `cache`.`_dashsmith_docs`") for s in statements) == 1
