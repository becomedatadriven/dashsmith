-- Options of the airline filter: the code, labelled with the years it has flights.
SELECT
  carrier,
  CASE WHEN first_year = last_year THEN carrier || ' · ' || first_year
       ELSE carrier || ' · ' || first_year || '–' || last_year END AS label
FROM carriers
ORDER BY carrier
