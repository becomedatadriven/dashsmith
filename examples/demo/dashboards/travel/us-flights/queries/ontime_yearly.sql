-- Share of operated flights (not cancelled, not diverted) arriving less than 15 minutes late, per complete
-- calendar year from 2003. The last complete year is the year before the one holding the day after the
-- latest flight.
WITH (SELECT max(FlightDate) FROM ontime) AS data_through
SELECT
  Year AS year,
  count() AS flights,
  round(1 - avg(ArrDel15), 4) AS on_time_rate,
  round(avg(ArrDelayMinutes), 1) AS avg_delay_minutes,
  data_through
FROM ontime
WHERE Year >= 2003
  AND Year <= toYear(data_through + 1) - 1
  AND Cancelled = 0
  AND Diverted = 0
GROUP BY year
ORDER BY year
