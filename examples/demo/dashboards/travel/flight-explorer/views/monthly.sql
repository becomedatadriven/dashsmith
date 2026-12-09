-- Per month of the chosen year and the year before: flights, on-time rate and mean arrival delay of operated
-- flights, for the chosen airlines and departure states.
SELECT
  year,
  month,
  sum(flights) AS flights,
  sum(operated) AS operated,
  sum(on_time) / nullif(sum(operated), 0) AS on_time_rate,
  sum(delay_minutes) / nullif(sum(operated), 0) AS avg_delay_minutes
FROM delays
WHERE year BETWEEN :year - 1 AND :year
  AND carrier IN :carrier
  AND origin_state IN :state
GROUP BY year, month
ORDER BY year, month
