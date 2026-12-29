-- KPI giornalieri per zona: livello, volatilità e numero di intervalli.
-- SQLite non ha STDDEV: la deviazione standard si ricava da E[x^2] - E[x]^2.
SELECT zone,
       delivery_date,
       MIN(resolution_min)                                   AS resolution_min,
       COUNT(*)                                              AS n_intervals,
       ROUND(AVG(price_eur_mwh), 2)                          AS avg_price,
       ROUND(MIN(price_eur_mwh), 2)                          AS min_price,
       ROUND(MAX(price_eur_mwh), 2)                          AS max_price,
       ROUND(MAX(price_eur_mwh) - MIN(price_eur_mwh), 2)     AS daily_range,
       ROUND(SQRT(AVG(price_eur_mwh * price_eur_mwh)
                  - AVG(price_eur_mwh) * AVG(price_eur_mwh)), 2) AS std_price,
       CASE WHEN delivery_date < :switch_date THEN 'pre' ELSE 'post' END AS period
FROM prices
GROUP BY zone, delivery_date
ORDER BY zone, delivery_date;
