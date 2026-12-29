-- Profilo "a dente di sega": scostamento medio di ogni quarto d'ora
-- dalla media della propria ora (window function, senza collassare le righe).
WITH dev AS (
    SELECT zone, delivery_date, hour_local, quarter, price_eur_mwh,
           price_eur_mwh - AVG(price_eur_mwh) OVER (
               PARTITION BY zone, delivery_date, hour_local) AS dev_from_hour
    FROM prices_15min
    WHERE resolution_min = 15
)
SELECT zone, hour_local, quarter,
       ROUND(AVG(dev_from_hour), 2) AS avg_dev_eur_mwh,
       COUNT(*)                     AS n
FROM dev
GROUP BY zone, hour_local, quarter
ORDER BY zone, hour_local, quarter;
