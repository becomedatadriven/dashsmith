-- Options of the departure state filter: the states the chosen airlines fly from (every state with no airline chosen).
SELECT DISTINCT origin_state
FROM delays
WHERE carrier IN :carrier
ORDER BY origin_state
