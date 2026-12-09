from __future__ import annotations

import os
import re
from datetime import date

import duckdb
import pytest

from dashsmith.sql.compose import Shadow, compose, dataset_refs, direct_tables
from dashsmith.sql.dialects import ClickHouseDialect, DuckDBDialect, PostgresDialect
from dashsmith.sql.params import ParamError, scan, translate
from dashsmith.stores.base import Store
from dashsmith.stores.duckdb import DuckDBStore

TYPES = {"state": ("string", True), "year": ("int", False), "period_from": ("date", False)}


def test_literals_comments_and_casts_are_not_parameters():
    sql = "SELECT ':state', \":year\", x::date /* :state */ -- :year\n, $q$ :state $q$ FROM t WHERE y = :year"
    assert [u.name for u in scan(sql)] == ["year"]


def test_multi_select_becomes_a_predicate_that_is_true_when_empty():
    t = translate("SELECT * FROM d WHERE d.state IN :state AND year = :year", TYPES, DuckDBDialect())
    assert t.sql == (
        "SELECT * FROM d WHERE (len(CAST($state AS VARCHAR[])) = 0 OR d.state IN "
        "(SELECT unnest(CAST($state AS VARCHAR[])))) AND year = CAST($year AS BIGINT)"
    )


def test_function_call_expression_before_in():
    t = translate("WHERE lower(name) NOT IN :state", TYPES, PostgresDialect())
    assert "NOT (lower(name) = ANY(CAST(%(state)s AS text[])))" in t.sql


def test_postgres_doubles_literal_percent():
    assert translate("SELECT 'a%' AS p WHERE y = :year", TYPES, PostgresDialect()).sql.startswith("SELECT 'a%%' AS p")


@pytest.mark.parametrize(
    ("sql", "message"),
    [
        ("WHERE x = :nope", "':nope' is not a declared filter"),
        ("WHERE x = :state", "multi-select :state must be written <column> IN :state"),
        ("WHERE x IN :year", ":year is a single value; write = :year"),
        ("WHERE x IN (:state)", "write IN :state without parentheses"),
    ],
)
def test_translation_errors(sql, message):
    with pytest.raises(ParamError, match=re.escape(message)):
        translate(sql, TYPES, DuckDBDialect())


def test_values_are_bound_never_interpolated():
    evil = "x'); DROP TABLE t; --"
    t = translate("SELECT 1 WHERE s IN :state", TYPES, DuckDBDialect())
    assert evil not in t.sql
    assert DuckDBDialect().bind({"state": [evil]}, TYPES) == {"state": [evil]}


def test_clickhouse_array_binding_escapes_quotes_and_backslashes():
    assert ClickHouseDialect().bind({"state": ["a'b", "c\\d"]}, TYPES) == {"param_state": "['a\\'b','c\\\\d']"}


def test_compose_shadows_into_the_views_own_with():
    shadows = [Shadow("deliveries", '"demo__deliveries"', ("route", "amount"), ())]
    out = compose("-- note\nWITH x AS (SELECT 1) SELECT * FROM deliveries, x", shadows, DuckDBDialect())
    assert out == (
        '-- note\nWITH "deliveries" AS (SELECT "route", "amount" FROM "demo__deliveries"), '
        "x AS (SELECT 1) SELECT * FROM deliveries, x"
    )


@pytest.mark.parametrize("name", ["order", "user", "select"])
def test_a_dataset_named_with_a_reserved_word_composes_to_valid_duckdb_sql(name):
    shadows = [Shadow(name, "(SELECT 1 AS n UNION ALL SELECT 2) AS s", ("n",), ())]
    sql = compose(f'SELECT count(*) FROM "{name}"', shadows, DuckDBDialect())
    assert duckdb.connect().execute(sql).fetchone() == (2,)


@pytest.mark.parametrize("name", ["order", "user", "select"])
def test_a_dataset_named_with_a_reserved_word_composes_to_valid_postgres_sql(name):
    dsn = os.environ.get("DASHSMITH_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("DASHSMITH_TEST_POSTGRES_DSN is not set")
    psycopg = pytest.importorskip("psycopg")
    shadows = [Shadow(name, "(SELECT 1 AS n UNION ALL SELECT 2) AS s", ("n",), ())]
    sql = compose(f'SELECT count(*) FROM "{name}"', shadows, PostgresDialect())
    with psycopg.connect(dsn) as conn:
        assert conn.execute(sql).fetchone() == (2,)


def test_direct_table_reference_is_found():
    assert direct_tables('SELECT * FROM "demo__deliveries"', {"demo__deliveries"}) == ["demo__deliveries"]


def test_dataset_refs_ignores_strings_and_comments():
    sql = (
        "SELECT 'rows', \"Deliveries\".route /* routes */ -- alerts\n"
        "FROM Deliveries JOIN $x$ prices $x$ ON TRUE WHERE note = 'alerts, routes'"
    )
    names = {"deliveries", "routes", "alerts", "rows", "prices"}
    assert dataset_refs(sql, names) == {"deliveries"}


def test_with_recursive_is_merged():
    shadows = [Shadow("deliveries", '"demo__deliveries"', ("route",), ())]
    sql = "/* a */ with recursive n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 3) SELECT * FROM n"
    assert compose(sql, shadows, DuckDBDialect()) == (
        '/* a */ with recursive "deliveries" AS (SELECT "route" FROM "demo__deliveries"), '
        "n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 3) SELECT * FROM n"
    )


def test_compose_without_a_with_prefixes_one_after_leading_comments():
    shadows = [
        Shadow("deliveries", '"demo__deliveries"', ("route",), ()),
        Shadow("prices", '"demo__prices"', ("p",), ()),
    ]
    assert compose("-- v\nSELECT 1", shadows, DuckDBDialect()) == (
        '-- v\nWITH "deliveries" AS (SELECT "route" FROM "demo__deliveries"), '
        '"prices" AS (SELECT "p" FROM "demo__prices") SELECT 1'
    )
    assert compose("SELECT 1", [], DuckDBDialect()) == "SELECT 1"


def test_compose_renders_strict_predicates_per_dialect():
    types = {"__row_route": ("string", True), "__row_year": ("int", True)}
    shadows = [Shadow("deliveries", "T", ("route",), (("route", "__row_route"), ("year", "__row_year")))]
    assert compose("SELECT 1", shadows, DuckDBDialect(), types) == (
        'WITH "deliveries" AS (SELECT "route" FROM T WHERE "route" IN (SELECT unnest(CAST($__row_route AS VARCHAR[]))) '
        'AND "year" IN (SELECT unnest(CAST($__row_year AS BIGINT[])))) SELECT 1'
    )
    assert compose("SELECT 1", shadows, ClickHouseDialect(), types) == (
        "WITH `deliveries` AS (SELECT `route` FROM T WHERE has({__row_route:Array(String)}, `route`) "
        "AND has({__row_year:Array(Int64)}, `year`)) SELECT 1"
    )
    assert compose("SELECT 1", shadows, PostgresDialect(), types) == (
        'WITH "deliveries" AS (SELECT "route" FROM T WHERE "route" = ANY(CAST(%(__row_route)s AS text[])) '
        'AND "year" = ANY(CAST(%(__row_year)s AS bigint[]))) SELECT 1'
    )


def test_compose_refuses_a_predicate_without_a_type():
    shadows = [Shadow("deliveries", "T", ("route",), (("route", "__row_route"),))]
    with pytest.raises(ParamError, match="__row_route"):
        compose("SELECT 1", shadows, DuckDBDialect())


def test_postgres_quoted_names_are_percent_escaped_in_compose():
    pg = PostgresDialect()
    assert pg.quote('50% "off"') == '"50%% ""off"""'
    out = compose("SELECT 1", [Shadow("d", pg.quote("demo__d"), ("50% off",), ())], pg)
    assert out == 'WITH "d" AS (SELECT "50%% off" FROM "demo__d") SELECT 1'


def test_dialect_type_names_and_scalars():
    assert DuckDBDialect().scalar("x", "float") == "CAST($x AS DOUBLE)"
    assert DuckDBDialect().scalar("x", "date") == "CAST($x AS DATE)"
    assert ClickHouseDialect().scalar("year", "int") == "{year:Nullable(Int64)}"
    assert ClickHouseDialect().scalar("x", "date") == "{x:Nullable(Date32)}"
    assert PostgresDialect().scalar("year", "int") == "CAST(%(year)s AS bigint)"
    assert PostgresDialect().scalar("x", "float") == "CAST(%(x)s AS double precision)"


def test_in_list_renders_per_dialect():
    assert ClickHouseDialect().in_list("col", "x", "string", False) == (
        "(empty({x:Array(String)}) OR has({x:Array(String)}, col))"
    )
    assert ClickHouseDialect().in_list("col", "x", "string", True) == (
        "(empty({x:Array(String)}) OR NOT has({x:Array(String)}, col))"
    )
    assert PostgresDialect().in_list("col", "x", "string", False) == (
        "(cardinality(CAST(%(x)s AS text[])) = 0 OR col = ANY(CAST(%(x)s AS text[])))"
    )
    assert DuckDBDialect().in_list("col", "x", "date", True) == (
        "(len(CAST($x AS DATE[])) = 0 OR col NOT IN (SELECT unnest(CAST($x AS DATE[]))))"
    )


def test_clickhouse_binds_text_values():
    ch = ClickHouseDialect()
    types = {**TYPES, "ids": ("int", True), "days": ("date", True), "label": ("string", False)}
    assert ch.bind(
        {"year": 2026, "period_from": date(2026, 1, 2), "ids": [1, 2], "days": [date(2026, 3, 4)], "state": None},
        types,
    ) == {
        "param_year": "2026",
        "param_period_from": "2026-01-02",
        "param_ids": "[1,2]",
        "param_days": "['2026-03-04']",
        "param_state": "[]",
    }
    assert ch.bind({"year": None}, types) == {"param_year": "\\N"}
    assert ch.bind({"label": "a\\N\tb\n"}, types) == {"param_label": "a\\\\N\\tb\\n"}


def test_clickhouse_scanner_honours_backslash_escapes_and_backticks():
    sql = "SELECT 'it\\'s :state', `:year col`, \"q\\\" :state\" FROM t # :state\nWHERE y = :year"
    assert [u.name for u in scan(sql, ClickHouseDialect())] == ["year"]
    refs = dataset_refs("SELECT 'a\\' FROM deliveries' FROM `prices`", {"deliveries", "prices"}, ClickHouseDialect())
    assert refs == {"prices"}


def test_escape_string_literals_honour_backslashes():
    assert [u.name for u in scan("SELECT E'it\\'s :state' WHERE y = :year")] == ["year"]


def test_array_slices_and_named_arguments_are_not_parameters():
    assert scan("SELECT a[1:n], struct_pack(k := 1), {x:String}, j.:Int64 FROM t") == []


def test_in_expression_forms():
    uses = scan("WHERE t.\"Route Name\" IN :state AND (a || b) NOT IN :state AND schema.f(x, ')') IN :state")
    assert [(u.expr, u.in_list, u.negated) for u in uses] == [
        ('t."Route Name"', True, False),
        ("(a || b)", True, True),
        ("schema.f(x, ')')", True, False),
    ]
    sql = 'WHERE t."Route Name" IN :state'
    assert sql[uses[0].start : uses[0].end] == 't."Route Name" IN :state'


def test_keyword_before_in_is_not_a_column():
    with pytest.raises(ParamError, match=re.escape("multi-select :state must be written <column> IN :state")):
        translate("SELECT 1 WHERE IN :state", TYPES, DuckDBDialect())


def test_single_value_in_parentheses_is_plain_sql():
    t = translate("WHERE y IN (:year, 2020)", TYPES, DuckDBDialect())
    assert t.sql == "WHERE y IN (CAST($year AS BIGINT), 2020)"
    assert t.names == ("year",)


def test_translated_names_are_listed_once_in_order():
    t = translate("WHERE y = :year AND s IN :state AND z = :year", TYPES, DuckDBDialect())
    assert t.names == ("year", "state")


def test_duckdb_runs_translated_and_composed_sql():
    con = duckdb.connect()
    con.execute("CREATE TABLE demo__d AS SELECT * FROM (VALUES ('N', 2025), ('C', 2026), ('S', 2026)) t(route, year)")
    dialect = DuckDBDialect()
    types = {**TYPES, "__row_route": ("string", True)}
    view = "SELECT route FROM d WHERE route IN :state AND year = :year ORDER BY route"
    t = translate(view, types, dialect)

    def run(values, scope):
        sql = compose(t.sql, [Shadow("d", dialect.quote("demo__d"), ("route", "year"), scope)], dialect, types)
        return [r[0] for r in con.execute(sql, dialect.bind(values, types)).fetchall()]

    assert run({"state": [], "year": 2026}, ()) == ["C", "S"]
    assert run({"state": ["S", "x'); DROP TABLE demo__d; --"], "year": 2026}, ()) == ["S"]
    scope = (("route", "__row_route"),)
    assert run({"state": [], "year": 2026, "__row_route": ["C"]}, scope) == ["C"]
    assert run({"state": [], "year": 2026, "__row_route": []}, scope) == []
    assert con.execute("SELECT count(*) FROM demo__d").fetchone() == (3,)


def test_postgres_runs_translated_and_composed_sql():
    dsn = os.environ.get("DASHSMITH_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("DASHSMITH_TEST_POSTGRES_DSN is not set")
    psycopg = pytest.importorskip("psycopg")
    dialect = PostgresDialect()
    types = {**TYPES, "__row_route": ("string", True)}
    table = "(SELECT * FROM (VALUES ('N', 2025), ('C', 2026), ('S', 2026)) t(route, year))"
    view = "SELECT route, '5%' AS p FROM d WHERE route IN :state AND year = :year ORDER BY route"
    t = translate(view, types, dialect)
    scope = (("route", "__row_route"),)
    sql = compose(t.sql, [Shadow("d", f"{table} AS s", ("route", "year"), scope)], dialect, types)
    with psycopg.connect(dsn) as conn:

        def run(values):
            return conn.execute(sql, dialect.bind(values, types)).fetchall()

        assert run({"state": [], "year": 2026, "__row_route": ["C", "S"]}) == [("C", "5%"), ("S", "5%")]
        assert run({"state": ["S"], "year": 2026, "__row_route": ["C", "S"]}) == [("S", "5%")]
        assert run({"state": [], "year": 2026, "__row_route": []}) == []


def test_stores_name_their_dialect():
    assert isinstance(DuckDBStore.dialect, DuckDBDialect)
    assert "dialect" in Store.__annotations__


DIALECTS = [DuckDBDialect(), ClickHouseDialect(), PostgresDialect()]
MULTI_FORM = "multi-select :state must be written <column> IN :state"


@pytest.mark.parametrize(
    "sql",
    [
        "WHERE NOT col IN :state",
        "WHERE NOT (col) NOT IN :state",
        "WHERE a || b IN :state",
        "WHERE x = 1 + col IN :state",
        "WHERE 'a' col IN :state",
    ],
)
def test_an_operator_before_the_in_expression_is_refused(sql):
    with pytest.raises(ParamError, match=re.escape(MULTI_FORM)):
        translate(sql, TYPES, DuckDBDialect())


@pytest.mark.parametrize(
    ("sql", "expr"),
    [
        ("SELECT col IN :state", "col"),
        ("WHERE a = 1 AND col IN :state", "col"),
        ("WHERE a = 1 OR (col) IN :state", "(col)"),
        ("SELECT count(*) FILTER (WHERE col IN :state)", "col"),
        ("SELECT f(1, col IN :state)", "col"),
        ("SELECT CASE WHEN col IN :state THEN 1 END", "col"),
        ("FROM a JOIN b ON b.col IN :state", "b.col"),
        ("GROUP BY 1 HAVING max(col) IN :state", "max(col)"),
    ],
)
def test_in_expression_boundaries_that_are_allowed(sql, expr):
    assert [u.expr for u in scan(sql)] == [expr]


def test_a_parameter_inside_the_in_expression_is_refused():
    with pytest.raises(ParamError, match=re.escape(":year cannot be used inside the expression before IN :state")):
        translate("WHERE coalesce(region, :year) IN :state", TYPES, DuckDBDialect())


@pytest.mark.parametrize("dialect", DIALECTS, ids=lambda d: d.name)
def test_block_comments_nest(dialect):
    assert scan("SELECT /* a /* b */ :state */ 1 WHERE y = :year", dialect)[0].name == "year"
    sql = "SELECT /* /* */ it's */ ':year' AS q WHERE y = :year"
    t = translate(sql, TYPES, dialect)
    assert t.names == ("year",)
    assert "':year'" in t.sql


@pytest.mark.parametrize("dialect", DIALECTS, ids=lambda d: d.name)
def test_a_cast_before_in_is_part_of_the_expression(dialect):
    t = translate("WHERE col::text IN :state AND (a)::varchar(10) NOT IN :state", TYPES, dialect)
    assert dialect.in_list("col::text", "state", "string", False) in t.sql
    assert dialect.in_list("(a)::varchar(10)", "state", "string", True) in t.sql


def test_duckdb_runs_a_cast_before_in():
    con = duckdb.connect()
    t = translate("SELECT x FROM range(3) t(x) WHERE x::VARCHAR IN :state ORDER BY x", TYPES, DuckDBDialect())
    assert con.execute(t.sql, DuckDBDialect().bind({"state": ["1"]}, TYPES)).fetchall() == [(1,)]
    assert len(con.execute(t.sql, DuckDBDialect().bind({"state": []}, TYPES)).fetchall()) == 3
