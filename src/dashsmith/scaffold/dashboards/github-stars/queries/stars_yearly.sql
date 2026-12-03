SELECT
  repo_name AS repo,
  toYear(created_at) AS year,
  count() AS stars
FROM github_events
WHERE event_type = 'WatchEvent'
  AND repo_name IN ('grafana/grafana', 'metabase/metabase', 'apache/spark', 'pandas-dev/pandas', 'd3/d3')
  AND created_at >= toStartOfYear(now()) - INTERVAL 10 YEAR
  AND created_at < toStartOfYear(now())
GROUP BY repo, year
ORDER BY repo, year
