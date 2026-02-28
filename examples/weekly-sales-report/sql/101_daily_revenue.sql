-- Card 101: daily revenue
-- Dashboard: 42
--
SELECT
  CAST(o.CREATED_AT AS DATE) AS order_date,
  SUM(o.TOTAL) AS revenue
FROM
  ORDERS o
WHERE
  {{date_range}}
GROUP BY
  order_date
ORDER BY
  order_date
