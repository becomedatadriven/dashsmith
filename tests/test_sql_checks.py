import pytest

from dashsmith.sql.checks import source_sql_problem, view_sql_problem
from dashsmith.sql.dialects import ClickHouseDialect, PostgresDialect


def test_source_sql_accepts_one_select():
    assert source_sql_problem("SELECT a, count() FROM db.t GROUP BY a", "clickhouse") is None
    assert source_sql_problem("WITH x AS (SELECT 1) SELECT * FROM x", "postgres") is None


def test_source_sql_refuses_writes_and_several_statements():
    assert "one SELECT" in source_sql_problem("INSERT INTO t VALUES (1)", "clickhouse")
    assert "one SELECT" in source_sql_problem("SELECT 1; DROP TABLE t", "clickhouse")
    assert source_sql_problem("SELECT 1;", "clickhouse") is None  # a trailing ; is one statement


def test_source_sql_refuses_table_functions_by_dialect():
    for fn in ("url", "s3", "remote", "file", "postgresql", "mysql", "hdfs"):
        assert fn in source_sql_problem(f"SELECT * FROM {fn}('x')", "clickhouse")
    assert "read_csv" in source_sql_problem("SELECT * FROM read_csv('x.csv')", "duckdb")
    assert "dblink" in source_sql_problem("SELECT * FROM dblink('c', 'q') AS t(a int)", "postgres")
    assert source_sql_problem("SELECT url FROM pages", "clickhouse") is None  # a column, not a call


def test_source_sql_ignores_names_in_strings_and_comments():
    assert source_sql_problem("SELECT 's3(x)' AS a -- remote(y)\nFROM t", "clickhouse") is None


def test_source_sql_refuses_a_table_function_in_a_from_list_or_join():
    assert "url" in source_sql_problem("SELECT * FROM t, url('x')", "clickhouse")
    assert "s3" in source_sql_problem("SELECT * FROM t JOIN s3('x') ON true", "clickhouse")
    assert source_sql_problem("SELECT extract(year FROM d) FROM t", "postgres") is None


def test_view_sql_accepts_only_dataset_names():
    ds = {"deliveries", "units"}
    assert view_sql_problem("SELECT * FROM deliveries d JOIN units u ON d.k = u.k", ds) is None
    assert view_sql_problem("SELECT * FROM deliveries, units", ds) is None
    assert view_sql_problem("WITH m AS (SELECT * FROM deliveries) SELECT * FROM m", ds) is None
    assert view_sql_problem("SELECT * FROM (SELECT * FROM units) x", ds) is None
    assert "orders" in view_sql_problem("SELECT * FROM orders", ds)
    assert "schema" in view_sql_problem("SELECT * FROM main.deliveries", ds)
    assert "table function" in view_sql_problem("SELECT * FROM read_parquet('x')", ds)
    assert "table function" in view_sql_problem("SELECT * FROM deliveries JOIN url('x') u ON true", ds)


def test_view_sql_cte_named_like_a_dataset_is_still_allowed():
    sql = "WITH units AS (SELECT * FROM deliveries) SELECT * FROM units"
    assert view_sql_problem(sql, {"deliveries", "units"}) is None


def test_view_sql_ignores_from_inside_expressions():
    ds = {"deliveries"}
    assert view_sql_problem("SELECT extract(year FROM d) FROM deliveries", ds) is None
    assert view_sql_problem("SELECT * FROM deliveries WHERE a IS DISTINCT FROM b", ds) is None


def test_view_sql_names_compare_case_insensitively_and_unquoted():
    assert view_sql_problem('SELECT * FROM "Deliveries"', {"deliveries"}) is None


def test_from_list_continues_after_a_join_condition():
    ds = {"deliveries", "units"}
    assert "orders" in view_sql_problem("SELECT * FROM deliveries JOIN units USING (k), orders", ds)
    assert "orders" in view_sql_problem("SELECT * FROM deliveries JOIN units ON deliveries.k = units.k, orders", ds)
    assert "url" in source_sql_problem("SELECT * FROM t JOIN u USING (k), url('x')", "clickhouse")
    assert "read_csv" in source_sql_problem("SELECT * FROM t JOIN u ON t.k=u.k, read_csv('x')", "duckdb")
    assert (
        view_sql_problem("SELECT * FROM deliveries JOIN units ON deliveries.k = units.k WHERE a IN (1, 2)", ds) is None
    )


def test_strings_are_not_tables():
    assert source_sql_problem("SELECT * FROM 'x.csv'", "duckdb")
    assert view_sql_problem("SELECT * FROM 'x.parquet'", {"deliveries"})
    assert view_sql_problem("SELECT * FROM deliveries, 'https://e.com/x.csv'", {"deliveries"})


def test_duckdb_from_first_subqueries_and_table_statement():
    ds = {"deliveries"}
    assert "orders" in view_sql_problem("SELECT * FROM deliveries WHERE k IN (FROM orders)", ds)
    assert "orders" in view_sql_problem("SELECT * FROM deliveries WHERE k IN (TABLE orders)", ds)
    assert "orders" in view_sql_problem("SELECT k FROM deliveries UNION ALL TABLE orders", ds)
    assert "read_csv" in source_sql_problem("SELECT * FROM t WHERE k IN (FROM read_csv('x'))", "duckdb")


def test_view_is_one_select():
    ds = {"orders"}
    for sql in ("SUMMARIZE orders", "PIVOT orders ON k USING sum(x)", "DESCRIBE orders", "INSTALL httpfs", "SET a = 1"):
        assert "one SELECT" in view_sql_problem(sql, ds)
    assert view_sql_problem("(SELECT * FROM orders)", ds) is None


def test_cte_names_only_come_from_with():
    assert "orders" in view_sql_problem("SELECT * FROM orders WINDOW orders AS (ORDER BY 1)", {"deliveries"})
    sql = "WITH RECURSIVE a(x) AS (SELECT 1), b AS (SELECT * FROM a) SELECT * FROM b"
    assert view_sql_problem(sql, {"deliveries"}) is None


def test_clickhouse_in_table_name():
    ch = ClickHouseDialect()
    assert "orders" in view_sql_problem("SELECT * FROM deliveries WHERE k IN orders", {"deliveries"}, ch)
    assert "orders" in view_sql_problem("SELECT * FROM deliveries WHERE k GLOBAL NOT IN orders", {"deliveries"}, ch)
    assert view_sql_problem("SELECT * FROM deliveries WHERE k IN deliveries", {"deliveries"}, ch) is None


def test_source_refuses_table_functions_called_anywhere():
    assert "pg_read_file" in source_sql_problem("SELECT pg_read_file('/etc/passwd')", "postgres")
    assert "dblink" in source_sql_problem("SELECT dblink('c','q')", "postgres")
    assert "lo_export" in source_sql_problem("SELECT lo_export(1,'/tmp/x')", "postgres")
    assert source_sql_problem("SELECT format('{}', a) FROM t", "clickhouse") is None


def test_sql_must_only_read():
    assert "INTO" in source_sql_problem("SELECT * INTO t2 FROM t", "postgres")
    assert "DELETE" in source_sql_problem("WITH x AS (DELETE FROM t RETURNING *) SELECT * FROM x", "postgres")
    assert "INTO" in source_sql_problem("SELECT a FROM t INTO OUTFILE 'x'", "clickhouse")
    assert "INTO" in view_sql_problem("SELECT * INTO t2 FROM deliveries", {"deliveries"})
    assert "DELETE" in view_sql_problem("WITH x AS (DELETE FROM t RETURNING *) SELECT * FROM x", {"t"})
    assert source_sql_problem("SELECT 'insert into' AS a FROM t", "postgres") is None


def test_duckdb_quoted_names_that_look_like_files_are_not_tables():
    assert source_sql_problem('SELECT * FROM "x.csv"', "duckdb")
    assert source_sql_problem('SELECT * FROM "s3://b/*.parquet"', "duckdb")
    assert source_sql_problem('SELECT * FROM "dir/x"', "duckdb")
    assert source_sql_problem('SELECT * FROM "Orders"', "duckdb") is None


def test_cte_bodies_are_queries():
    for body in ("PIVOT orders ON k USING sum(v)", "SUMMARIZE orders", "DESCRIBE orders"):
        sql = f"WITH x AS ({body}) SELECT * FROM x"
        assert "not allowed here" in view_sql_problem(sql, {"orders"})
        assert "not allowed here" in source_sql_problem(sql, "duckdb")
    assert view_sql_problem("WITH x AS (FROM orders) SELECT * FROM x", {"orders"}) is None


def test_cte_names_are_scoped_to_their_query():
    sql = "SELECT * FROM (WITH orders AS (SELECT 1 k) SELECT * FROM orders) t, orders"
    assert "orders" in view_sql_problem(sql, {"deliveries"})
    nested = "WITH a AS (SELECT 1) SELECT * FROM (SELECT * FROM a) t"
    assert view_sql_problem(nested, {"deliveries"}) is None
    later = "WITH a AS (SELECT * FROM orders), orders AS (SELECT 1) SELECT * FROM a"
    assert "orders" in view_sql_problem(later, {"deliveries"})


def test_duckdb_statement_keywords_are_refused_anywhere():
    views = [
        "WITH x AS MATERIALIZED (PIVOT orders ON k USING sum(v)) SELECT * FROM x",
        "WITH x AS NOT MATERIALIZED (UNPIVOT orders ON v) SELECT * FROM x",
        "WITH x AS NOT MATERIALIZED (SUMMARIZE orders) SELECT * FROM x",
        "WITH x AS ((PIVOT orders ON k USING sum(v))) SELECT * FROM x",
        "WITH x AS ((SUMMARIZE orders)) SELECT * FROM x",
        "SELECT k FROM deliveries UNION ALL (PIVOT orders ON k USING sum(v))",
        "SELECT k FROM deliveries WHERE EXISTS (SUMMARIZE orders)",
    ]
    for sql in views:
        assert "not allowed here" in view_sql_problem(sql, {"deliveries", "orders"}), sql
    sources = [
        'SELECT a FROM t UNION ALL (PIVOT "p/x.csv" ON a USING count(*))',
        'WITH x AS MATERIALIZED (SUMMARIZE "p/x.csv") SELECT * FROM x',
        'SELECT 1 WHERE EXISTS (SUMMARIZE "p")',
    ]
    for sql in sources:
        assert "not allowed here" in source_sql_problem(sql, "duckdb"), sql
    for word in "SHOW PRAGMA CALL EXPORT IMPORT LOAD INSTALL ATTACH DETACH USE DESCRIBE UNPIVOT".split():
        assert word in view_sql_problem(f"SELECT 1 WHERE EXISTS ({word} orders)", {"orders"}), word
    assert view_sql_problem("SELECT 'pivot' AS a FROM orders", {"orders"}) is None


def test_subquery_positions_hold_queries():
    ds = {"deliveries", "orders"}
    views = [
        "SELECT k FROM deliveries UNION ALL (PIVOT_WIDER orders ON k USING sum(v))",
        "WITH x AS MATERIALIZED (PIVOT_LONGER orders ON v) SELECT * FROM x",
        "SELECT k, 0 AS a, 0 AS b FROM deliveries UNION ALL (PIVOT_LONGER orders ON v)",
        "WITH x AS MATERIALIZED (DESC orders) SELECT * FROM x",
        "SELECT * FROM deliveries WHERE EXISTS (DESC orders)",
        "SELECT * FROM deliveries WHERE EXISTS ((DESC orders))",
        "SELECT k FROM deliveries UNION BY NAME (DESC orders)",
        "SELECT * FROM (DESC orders)",
        "SELECT * FROM deliveries, (DESC orders)",
        "SELECT * FROM deliveries JOIN (DESC orders) ON true",
        "SELECT * FROM deliveries, LATERAL (DESC orders)",
        "SELECT ARRAY(DESC orders)",
        "SELECT * FROM deliveries WHERE k IN (DESC orders)",
        "SELECT * FROM deliveries WHERE k = ANY (DESC orders)",
        "SELECT (DESC orders) FROM deliveries",
        "SELECT coalesce((DESC orders), 1) FROM deliveries",
        "WITH x AS (1) SELECT * FROM x",
    ]
    for sql in views:
        problem = view_sql_problem(sql, ds)
        assert problem is not None, sql
        assert "PIVOT_" in sql or "subquery that is not a SELECT" in problem, sql
    sources = [
        'SELECT a FROM t UNION ALL (pivot_wider "p/x.csv" ON a USING count(*))',
        'SELECT 1 WHERE EXISTS (DESC "p/x.csv")',
        "SELECT 1 WHERE EXISTS (DESC 'p/x.csv')",
    ]
    for sql in sources:
        problem = source_sql_problem(sql, "duckdb")
        assert problem is not None, sql
        assert "pivot_" in sql or "source SQL has a subquery that is not a SELECT" in problem, sql


def test_pivot_aliases_are_refused():
    for word in ("PIVOT_WIDER", "PIVOT_LONGER"):
        assert word in view_sql_problem(f"SELECT 1 WHERE EXISTS ({word} orders ON v)", {"orders"})
        assert word in source_sql_problem(f"SELECT * FROM t WHERE {word} = 1", "duckdb")


def test_expressions_in_parentheses_still_pass():
    ds = {"deliveries", "units"}
    views = [
        "SELECT * FROM deliveries WHERE k IN (1, 2)",
        "SELECT * FROM deliveries WHERE k IN ('a', 'b')",
        "SELECT * FROM deliveries WHERE k IN (:region)",
        "SELECT * FROM deliveries WHERE k = ANY(ARRAY[1, 2])",
        "SELECT * FROM deliveries WHERE k NOT IN (SELECT k FROM units)",
        "SELECT * FROM deliveries WHERE EXISTS (SELECT 1)",
        "SELECT * FROM deliveries WHERE EXISTS ((SELECT 1))",
        "SELECT * FROM (SELECT * FROM units) x",
        "SELECT * FROM deliveries, (FROM units) u",
        "SELECT * FROM deliveries WHERE k = ALL (VALUES (1))",
        "SELECT ARRAY(SELECT k FROM units)",
        "SELECT (a + b) * 2 FROM deliveries ORDER BY k DESC",
        "SELECT CASE WHEN (a IS NULL) THEN (b) ELSE (NOT c) END FROM deliveries",
        "SELECT (CASE WHEN a THEN 1 END), (DATE '2026-01-01'), (INTERVAL 1 DAY) FROM deliveries",
        "SELECT count(DISTINCT k), extract(year FROM (d)), sum(v) FILTER (WHERE (a AND b)) FROM deliveries",
        "SELECT row_number() OVER (PARTITION BY k ORDER BY d DESC) FROM deliveries",
        "SELECT * FROM deliveries WHERE (a, b) IN ((1, 2), (3, 4))",
        "SELECT k FROM deliveries UNION ALL (SELECT k FROM units)",
        "WITH x AS MATERIALIZED ((SELECT 1)) SELECT * FROM x",
    ]
    for sql in views:
        assert view_sql_problem(sql, ds) is None, sql
    assert source_sql_problem("SELECT * FROM t WHERE k IN (1, 2) ORDER BY k DESC", "duckdb") is None


def test_clickhouse_array_function_is_an_expression():
    ch = ClickHouseDialect()
    ds = {"deliveries"}
    for sql in (
        "SELECT array(1, 2, 3)",
        "SELECT arrayJoin(array(1, 2)) FROM deliveries",
        "SELECT * FROM deliveries WHERE has(array('a', 'b'), s)",
    ):
        assert view_sql_problem(sql, ds, ch) is None, sql
    assert source_sql_problem("SELECT array(1, 2) AS a FROM t", "clickhouse") is None
    assert source_sql_problem("SELECT * FROM t WHERE has(array(1, 2), k)", "clickhouse") is None
    assert source_sql_problem("SELECT ARRAY(SELECT 1)", "postgres") is None
    assert "orders" in view_sql_problem("SELECT ARRAY(SELECT k FROM orders)", ds)
    assert "subquery that is not a SELECT" in view_sql_problem("SELECT ARRAY((DESC orders))", ds)


@pytest.mark.parametrize(
    "call",
    [
        "query_to_xml('select * from ' || 'explorer' || '__deliveries', true, false, '')",
        "QUERY_TO_XML('select 1', true, false, '')",
        "pg_catalog.query_to_xml('select 1', true, false, '')",
        "pg_catalog.\"query_to_xml\"('select 1', true, false, '')",
        "query_to_xml_and_xmlschema('select 1', true, false, '')",
        "table_to_xml('t', true, false, '')",
        "cursor_to_xml('c', 1, true, false, '')",
        "schema_to_xml('public', true, false, '')",
        "Schema_To_XmlSchema('public', true, false, '')",
        "database_to_xml(true, false, '')",
        "database_to_xml_and_xmlschema(true, false, '')",
        "dblink('c', 'q')",
        "dblink_exec('c', 'q')",
        "pg_read_file('/etc/passwd')",
        "pg_read_binary_file('/etc/passwd')",
        "pg_ls_dir('.')",
        "pg_stat_file('x')",
        "lo_import('/x')",
        "lo_export(1, '/x')",
        "lo_get(1)",
        "lo_open(1, 1)",
        "current_setting('x')",
        "set_config('x', 'y', true)",
    ],
)
def test_view_sql_refuses_postgres_functions_that_read_outside_the_query(call):
    sql = f"SELECT {call} AS x FROM big"
    problem = view_sql_problem(sql, {"big"}, PostgresDialect())
    assert problem is not None and "outside the query" in problem


def test_view_sql_allows_lookalike_postgres_names_and_other_dialects():
    assert view_sql_problem("SELECT lo_gettext, query_to_xmlish(a) FROM big", {"big"}, PostgresDialect()) is None
    assert view_sql_problem("SELECT current_setting FROM big", {"big"}, PostgresDialect()) is None
    assert view_sql_problem("SELECT current_setting('x') FROM big", {"big"}) is None


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT U&\"query\\005fto_xml\"('select * from ' || 'explorer__deliveries', true, false, '') FROM big",
        'SELECT u&"route" FROM big',
        "SELECT * FROM ts_stat('select to_tsvector(route) from ' || 'explorer__deliveries')",
        "SELECT ts_stat('select 1') FROM big",
        "SELECT ts_rewrite(query, 'select a, b from aliases') FROM big",
        "SELECT pg_catalog.TS_REWRITE(query, 'select 1') FROM big",
    ],
)
def test_view_sql_refuses_postgres_unicode_names_and_text_search_queries(sql):
    assert view_sql_problem(sql, {"big"}, PostgresDialect()) is not None


def test_view_sql_allows_a_bitwise_and_before_a_quoted_name_on_postgres():
    assert view_sql_problem('SELECT u & "flags" FROM big', {"big"}, PostgresDialect()) is None
