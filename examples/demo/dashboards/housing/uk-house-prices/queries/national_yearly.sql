-- Median sale price (GBP) and number of sales per complete calendar year, all property types.
WITH (SELECT max(date) FROM uk_price_paid) AS data_through
SELECT
  toYear(date) AS year,
  toUInt32(median(price)) AS median_price,
  count() AS sales,
  data_through
FROM uk_price_paid
WHERE toYear(date) <= toYear(data_through + 1) - 1
GROUP BY year
ORDER BY year
