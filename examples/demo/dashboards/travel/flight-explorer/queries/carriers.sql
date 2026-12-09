-- A catalog of reporting airlines: one row per airline code with flights in the complete years from 2015.
WITH (SELECT max(FlightDate) FROM ontime) AS data_through
SELECT
  Reporting_Airline AS carrier,
  min(Year) AS first_year,
  max(Year) AS last_year
FROM ontime
WHERE Year >= 2015
  AND Year <= toYear(data_through + 1) - 1
GROUP BY carrier
ORDER BY carrier
