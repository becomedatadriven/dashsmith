-- Per airline in the chosen year, for the chosen airlines and departure states: flights, cancellations,
-- on-time rate and mean arrival delay of operated flights, busiest first.
SELECT
  d.carrier,
  c.first_year,
  c.last_year,
  sum(d.flights) AS flights,
  sum(d.cancelled) / nullif(sum(d.flights), 0) AS cancelled_rate,
  sum(d.on_time) / nullif(sum(d.operated), 0) AS on_time_rate,
  sum(d.delay_minutes) / nullif(sum(d.operated), 0) AS avg_delay_minutes
FROM delays d
JOIN carriers c ON c.carrier = d.carrier
WHERE d.year = :year
  AND d.carrier IN :carrier
  AND d.origin_state IN :state
GROUP BY d.carrier, c.first_year, c.last_year
ORDER BY flights DESC
