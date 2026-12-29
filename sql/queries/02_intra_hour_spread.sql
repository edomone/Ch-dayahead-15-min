-- Quanto varia il prezzo DENTRO la stessa ora? (max - min dei 4 quarti d'ora)
-- È l'informazione che un mercato orario non può esprimere.
WITH hourly AS (
    SELECT zone, delivery_date, hour_local,
           MAX(price_eur_mwh) - MIN(price_eur_mwh) AS intra_hour_spread,
           COUNT(*)                                AS n_q
    FROM prices_15min
    GROUP BY zone, delivery_date, hour_local
)
SELECT zone,
       CASE WHEN delivery_date < :switch_date THEN 'pre' ELSE 'post' END AS period,
       hour_local,
       ROUND(AVG(intra_hour_spread), 2) AS avg_spread,
       ROUND(MAX(intra_hour_spread), 2) AS max_spread,
       COUNT(*)                         AS n_hours
FROM hourly
WHERE n_q = 4                      -- esclude le ore incomplete (cambio ora legale)
GROUP BY zone, period, hour_local
ORDER BY zone, period DESC, hour_local;
