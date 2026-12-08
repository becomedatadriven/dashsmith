-- The 15 towns with the highest median sale price (GBP) in the last complete year, among towns with at least
-- 200 sales that year, with their median the year before.
WITH
  (SELECT max(date) FROM uk_price_paid) AS data_through,
  toYear(data_through + 1) - 1 AS last_year
SELECT
  town,
  anyHeavyIf(county, toYear(date) = last_year) AS county,
  last_year AS year,
  toUInt32(medianIf(price, toYear(date) = last_year)) AS median_price,
  toUInt32(medianIf(price, toYear(date) = last_year - 1)) AS median_price_prev,
  countIf(toYear(date) = last_year) AS sales,
  countIf(toYear(date) = last_year - 1) AS sales_prev
FROM uk_price_paid
WHERE date >= makeDate(last_year - 1, 1, 1)
  AND date < makeDate(last_year + 1, 1, 1)
GROUP BY town
HAVING sales >= 200
ORDER BY median_price DESC
LIMIT 15
