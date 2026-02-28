-- Card 102: top products by sales
-- Dashboard: 42
--
SELECT
  p.TITLE AS product_name,
  COUNT(*) AS total_sold,
  SUM(o.TOTAL) AS revenue
FROM
  ORDERS o
  JOIN PRODUCTS p ON p.ID = o.PRODUCT_ID
WHERE
  {{date_range}}
  AND {{category}}
GROUP BY
  p.TITLE
ORDER BY
  total_sold DESC
LIMIT 10
