-- Capture price del fotovoltaico: prezzo medio pesato sulla produzione solare,
-- calcolato con i prezzi a 15 min e con la media oraria degli stessi prezzi.
-- La differenza misura quanto conta la granularità per chi vende energia FV.
-- Attenzione: se il solare è orario interpolato (CH), la differenza dipende
-- anche dall'ipotesi di interpolazione.
WITH px AS (
    SELECT zone, ts_utc, delivery_date, price_eur_mwh AS p15,
           AVG(price_eur_mwh) OVER (PARTITION BY zone, delivery_date, hour_local) AS p60
    FROM prices_15min
    WHERE resolution_min = 15
)
SELECT px.zone,
       strftime('%Y-%m', px.delivery_date)                        AS month,
       ROUND(SUM(px.p15 * s.solar_mw) / SUM(s.solar_mw), 2)       AS capture_15min,
       ROUND(SUM(px.p60 * s.solar_mw) / SUM(s.solar_mw), 2)       AS capture_hourly,
       ROUND(AVG(px.p15), 2)                                      AS baseload_price,
       ROUND(SUM(s.solar_mw) * 0.25 / 1000, 1)                    AS solar_gwh
FROM px
JOIN solar s ON s.zone = px.zone AND s.ts_utc = px.ts_utc
GROUP BY px.zone, month
ORDER BY px.zone, month;
