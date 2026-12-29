-- Spread CH - DE_LU sulla stessa griglia a 15 minuti, prima e dopo il passaggio.
-- Prima del 4.11 il prezzo CH è costante nell'ora mentre quello tedesco no.
WITH ch AS (SELECT ts_utc, delivery_date, price_eur_mwh AS p_ch
            FROM prices_15min WHERE zone = 'CH'),
     de AS (SELECT ts_utc, price_eur_mwh AS p_de
            FROM prices_15min WHERE zone = 'DE_LU')
SELECT CASE WHEN ch.delivery_date < :switch_date THEN 'pre' ELSE 'post' END AS period,
       COUNT(*)                                AS n_quarters,
       ROUND(AVG(p_ch - p_de), 2)              AS avg_spread,
       ROUND(AVG(ABS(p_ch - p_de)), 2)         AS avg_abs_spread,
       ROUND(100.0 * SUM(ABS(p_ch - p_de) < 1) / COUNT(*), 1) AS pct_quasi_convergence
FROM ch
JOIN de USING (ts_utc)
GROUP BY period
ORDER BY period DESC;
