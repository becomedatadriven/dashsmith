from dashsmith.sql.checks import source_sql_problem, view_sql_problem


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
