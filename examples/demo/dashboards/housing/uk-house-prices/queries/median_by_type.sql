-- Median sale price (GBP) per complete calendar year and property type, England and Wales.
-- The last complete year is the year before the one holding the day after the latest sale.
WITH (SELECT max(date) FROM uk_price_paid) AS data_through
SELECT
  toYear(date) AS year,
  toString(type) AS type,
  toUInt32(median(price)) AS median_price,
  count() AS sales,
  data_through
FROM uk_price_paid
WHERE type != 'other'
  AND toYear(date) <= toYear(data_through + 1) - 1
GROUP BY year, type
ORDER BY year, type
