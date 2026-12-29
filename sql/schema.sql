-- Schema del database (SQLite). Una riga = un intervallo di mercato (MTU).

DROP TABLE IF EXISTS prices;
DROP TABLE IF EXISTS solar;
DROP TABLE IF EXISTS load;
DROP VIEW  IF EXISTS v_prices_15min;

CREATE TABLE prices (
    ts_utc          TEXT    NOT NULL,          -- inizio intervallo, ISO 8601 UTC
    ts_local        TEXT    NOT NULL,          -- inizio intervallo, Europe/Zurich
    delivery_date   TEXT    NOT NULL,          -- giorno di consegna (ora locale)
    hour_local      INTEGER NOT NULL CHECK (hour_local BETWEEN 0 AND 23),
    quarter         INTEGER NOT NULL CHECK (quarter BETWEEN 1 AND 4),
    zone            TEXT    NOT NULL,
    price_eur_mwh   REAL,
    resolution_min  INTEGER NOT NULL CHECK (resolution_min IN (15, 60)),
    PRIMARY KEY (zone, ts_utc)
);

CREATE TABLE solar (
    ts_utc TEXT NOT NULL, ts_local TEXT NOT NULL, delivery_date TEXT NOT NULL,
    hour_local INTEGER NOT NULL, quarter INTEGER NOT NULL,
    zone TEXT NOT NULL, solar_mw REAL,
    resolution_min INTEGER NOT NULL,   -- risoluzione della fonte ENTSO-E
    interpolated INTEGER NOT NULL DEFAULT 0,  -- 1 = valore orario interpolato sui quarti
    PRIMARY KEY (zone, ts_utc)
);

CREATE TABLE load (
    ts_utc TEXT NOT NULL, ts_local TEXT NOT NULL, delivery_date TEXT NOT NULL,
    hour_local INTEGER NOT NULL, quarter INTEGER NOT NULL,
    zone TEXT NOT NULL, load_mw REAL,
    resolution_min INTEGER NOT NULL,
    interpolated INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (zone, ts_utc)
);

CREATE INDEX idx_prices_day  ON prices (zone, delivery_date);
CREATE INDEX idx_solar_day   ON solar  (zone, delivery_date);

-- Vista con tutti i prezzi su griglia a 15 minuti:
-- i prezzi orari vengono "esplosi" sui 4 quarti d'ora (stesso valore).
CREATE VIEW v_prices_15min AS
WITH RECURSIVE q(n) AS (SELECT 0 UNION ALL SELECT n + 1 FROM q WHERE n < 3)
SELECT p.zone,
       p.delivery_date,
       p.hour_local,
       CASE WHEN p.resolution_min = 60 THEN q.n + 1 ELSE p.quarter END AS quarter,
       CASE WHEN p.resolution_min = 60
            THEN datetime(p.ts_utc, '+' || (15 * q.n) || ' minutes')
            ELSE datetime(p.ts_utc) END                                 AS ts_utc,
       p.price_eur_mwh,
       p.resolution_min
FROM prices p
JOIN q ON (p.resolution_min = 60 OR q.n = 0);
