-- On-time arrival rate per reporting airline in the last complete year, operated flights only. Airlines with
-- fewer than 10,000 operated flights that year are left out.
WITH
  (SELECT max(FlightDate) FROM ontime) AS data_through,
  toYear(data_through + 1) - 1 AS last_year
SELECT
  Reporting_Airline AS code,
  transform(
    Reporting_Airline,
    ['9E', 'AA', 'AS', 'B6', 'DL', 'EV', 'F9', 'G4', 'HA', 'MQ', 'NK', 'OH', 'OO', 'QX', 'UA', 'US', 'VX', 'WN', 'YV', 'YX'],
    ['Endeavor Air', 'American Airlines', 'Alaska Airlines', 'JetBlue', 'Delta Air Lines', 'ExpressJet',
     'Frontier Airlines', 'Allegiant Air', 'Hawaiian Airlines', 'Envoy Air', 'Spirit Airlines', 'PSA Airlines',
     'SkyWest Airlines', 'Horizon Air', 'United Airlines', 'US Airways', 'Virgin America', 'Southwest Airlines',
     'Mesa Airlines', 'Republic Airways'],
    Reporting_Airline
  ) AS airline,
  last_year AS year,
  count() AS flights,
  round(1 - avg(ArrDel15), 4) AS on_time_rate
FROM ontime
WHERE Year = last_year
  AND Cancelled = 0
  AND Diverted = 0
GROUP BY code
HAVING flights >= 10000
ORDER BY on_time_rate DESC
