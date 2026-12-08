-- New stars per tool and complete calendar year (UTC), from 2016 to the last complete year.
-- A repository that was renamed or moved keeps its stars: the earlier names count under the current one.
SELECT
  multiIf(
    repo_name IN ('yandex/ClickHouse'), 'ClickHouse/ClickHouse',
    repo_name IN ('cwida/duckdb'), 'duckdb/duckdb',
    repo_name IN ('fishtown-analytics/dbt', 'dbt-labs/dbt'), 'dbt-labs/dbt-core',
    repo_name IN ('airbnb/airflow', 'apache/incubator-airflow'), 'apache/airflow',
    repo_name IN ('airbnb/caravel', 'airbnb/superset', 'apache/incubator-superset'), 'apache/superset',
    repo_name
  ) AS repo,
  toYear(created_at) AS year,
  count() AS stars
FROM github_events
WHERE event_type = 'WatchEvent'
  AND repo_name IN (
    'ClickHouse/ClickHouse', 'yandex/ClickHouse',
    'duckdb/duckdb', 'cwida/duckdb',
    'dbt-labs/dbt-core', 'dbt-labs/dbt', 'fishtown-analytics/dbt',
    'apache/airflow', 'airbnb/airflow', 'apache/incubator-airflow',
    'apache/superset', 'airbnb/caravel', 'airbnb/superset', 'apache/incubator-superset',
    'metabase/metabase',
    'grafana/grafana',
    'streamlit/streamlit'
  )
  AND created_at >= toDateTime('2016-01-01 00:00:00', 'UTC')
  AND created_at < toStartOfYear(now('UTC'))
GROUP BY repo, year
ORDER BY repo, year
