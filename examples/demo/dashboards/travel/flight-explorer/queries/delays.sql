-- The cube: one row per year, month, reporting airline and departure state, complete calendar years from 2015.
-- It holds counts and sums only, so a view can add any set of rows up and divide afterwards. Operated flights
-- are neither cancelled nor diverted; on-time ones arrive less than 15 minutes late.
WITH (SELECT max(FlightDate) FROM ontime) AS data_through
SELECT
  Year AS year,
  Month AS month,
  Reporting_Airline AS carrier,
  toString(OriginState) AS origin_state,
  count() AS flights,
  countIf(Cancelled = 1) AS cancelled,
  countIf(Cancelled = 0 AND Diverted = 0) AS operated,
  countIf(Cancelled = 0 AND Diverted = 0 AND ArrDel15 = 0) AS on_time,
  sumIf(ArrDelayMinutes, Cancelled = 0 AND Diverted = 0) AS delay_minutes
FROM ontime
WHERE Year >= 2015
  AND Year <= toYear(data_through + 1) - 1
GROUP BY year, month, carrier, origin_state
ORDER BY year, month, carrier, origin_state
