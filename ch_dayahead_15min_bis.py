"""
Day-Ahead svizzero a 15 minuti: cosa cambia?
============================================

Script unico che esegue l'intero progetto:

  1. scarica da ENTSO-E prezzi Day-Ahead, produzione solare e carico di CH e DE_LU;
  2. li carica in un database SQLite (con pulizia e griglia comune a 15 minuti);
  3. esegue le analisi in SQL (KPI, spread intra-orario, profilo dei quarti d'ora,
     confronto CH-DE, capture price del fotovoltaico);
  4. stima il valore della flessibilità con un modello LP di batteria;
  5. allena un modello previsionale (gradient boosting) sul prezzo a 15 minuti;
  6. salva figure (figures/) e tabelle (results/).

Uso
---
    pip install pandas numpy scipy scikit-learn matplotlib entsoe-py

    # dati reali: il token ENTSO-E si passa come variabile d'ambiente
    #   Windows (PowerShell):  $env:ENTSOE_API_KEY="il-tuo-token"
    #   macOS / Linux:         export ENTSOE_API_KEY="il-tuo-token"
    python ch_dayahead_15min.py

    python ch_dayahead_15min.py --synthetic   # prova con dati simulati, senza token
    python ch_dayahead_15min.py --skip-download   # riusa i CSV già scaricati

Autore: Edoardo – Politecnico di Milano · Licenza MIT
"""
import argparse
import getpass
import os
import sqlite3
from datetime import date, timedelta
from pathlib import Path

import matplotlib
matplotlib.use("Agg")  # salva le figure senza aprire finestre
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from scipy.optimize import linprog
from scipy.sparse import csr_matrix, eye, hstack, lil_matrix, vstack
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.metrics import mean_absolute_error


# ============================================================================
# 1. CONFIGURAZIONE
# ============================================================================

ROOT = Path(__file__).resolve().parent
DATA_RAW = ROOT / "data" / "raw"
DB_PATH = ROOT / "data" / "dayahead.sqlite"
FIG_DIR = ROOT / "figures"
RESULTS_DIR = ROOT / "results"

TZ = "Europe/Zurich"

# Finestra di analisi: ~2 mesi prima e dopo il passaggio ai 15 minuti in CH
START = "2026-09-01"
# fino a domani: i prezzi Day-Ahead di domani sono già noti dopo l'asta delle 11:00
END = (date.today() + timedelta(days=1)).isoformat()

# Primo giorno di consegna con prezzi Day-Ahead a 15 minuti in Svizzera
CH_SWITCH_DATE = "2026-11-04"

# Zone di offerta: CH + un vicino già a 15 min (SDAC dal 01.10.2025)
ZONES = ["CH", "DE_LU"]

# Parametri della batteria usata per stimare il valore della flessibilità
BATTERY = {
    "power_mw": 1.0,        # potenza di carica/scarica
    "energy_mwh": 2.0,      # capacità utile
    "eta_rt": 0.88,         # rendimento round-trip
    "cycles_per_day": 1.5,  # limite di cicli giornalieri (throughput)
}

for _d in (DATA_RAW, FIG_DIR, RESULTS_DIR):
    _d.mkdir(parents=True, exist_ok=True)



# ============================================================================
# 2. SQL: SCHEMA DEL DATABASE E QUERY DI ANALISI
# ============================================================================

SCHEMA_SQL = """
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
"""

QUERIES = {
    "01_daily_kpi.sql": """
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
""",

    "02_intra_hour_spread.sql": """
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
""",

    "03_quarter_profile.sql": """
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
""",

    "04_ch_vs_de.sql": """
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
""",

    "05_pv_capture_price.sql": """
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
""",

}


# ============================================================================
# 3. DATI: DOWNLOAD ENTSO-E E DATI SINTETICI
# ============================================================================

def _resolution_minutes(idx: pd.DatetimeIndex) -> pd.Series:
    """Risoluzione di ciascun punto (60 o 15 min), stimata giorno per giorno."""
    s = pd.Series(idx, index=idx)
    step = s.diff().dt.total_seconds().div(60)
    day = idx.tz_convert(TZ).date
    return step.groupby(day).transform("median").fillna(60).astype(int)


def _to_long(series: pd.Series, zone: str, col: str) -> pd.DataFrame:
    series = series.dropna().sort_index()
    df = pd.DataFrame({
        "ts_utc": series.index.tz_convert("UTC"),
        "zone": zone,
        col: series.values,
        "resolution_min": _resolution_minutes(series.index).values,
    })
    return df


def fetch_entsoe_data() -> None:
    """Scarica prezzi Day-Ahead, generazione solare (B16) e carico da ENTSO-E."""
    from entsoe import EntsoePandasClient  # pip install entsoe-py

    key = os.environ.get("ENTSOE_API_KEY") or getpass.getpass("Token ENTSO-E (non viene mostrato): ").strip()
    if not key:
        raise SystemExit("Serve un token ENTSO-E (variabile ENTSOE_API_KEY) oppure l'opzione --synthetic")

    client = EntsoePandasClient(api_key=key)
    start = pd.Timestamp(START, tz=TZ)
    end = pd.Timestamp(END, tz=TZ) + pd.Timedelta(days=1)

    prices, solar, load = [], [], []
    for z in ZONES:
        print(f"[{z}] prezzi day-ahead...")
        prices.append(_to_long(client.query_day_ahead_prices(z, start=start, end=end),
                               z, "price_eur_mwh"))

        print(f"[{z}] generazione solare (B16)...")
        gen = client.query_generation(z, start=start, end=end, psr_type="B16")
        if isinstance(gen, pd.DataFrame):  # alcune zone restituiscono colonne multiple
            gen = gen.xs("Actual Aggregated", axis=1, level=-1) if gen.columns.nlevels > 1 else gen
            gen = gen.iloc[:, 0]
        solar.append(_to_long(gen, z, "solar_mw"))

        print(f"[{z}] carico effettivo...")
        ld = client.query_load(z, start=start, end=end)
        ld = ld.iloc[:, 0] if isinstance(ld, pd.DataFrame) else ld
        load.append(_to_long(ld, z, "load_mw"))

    pd.concat(prices).to_csv(DATA_RAW / "prices.csv", index=False)
    pd.concat(solar).to_csv(DATA_RAW / "solar.csv", index=False)
    pd.concat(load).to_csv(DATA_RAW / "load.csv", index=False)
    print(f"Dati salvati in {DATA_RAW}")


RNG = np.random.default_rng(42)


def _solar_profile(idx: pd.DatetimeIndex, peak_mw: float) -> np.ndarray:
    doy = idx.dayofyear.values
    h = idx.hour.values + idx.minute.values / 60
    # durata del giorno e picco variabili con la stagione (latitudine ~47°N)
    daylen = 12 + 3.5 * np.sin(2 * np.pi * (doy - 80) / 365)
    noon = 12.75
    x = (h - noon) / (daylen / 2)
    shape = np.clip(np.cos(np.pi / 2 * x), 0, None) ** 1.6
    shape[np.abs(x) > 1] = 0
    season = 0.55 + 0.45 * np.sin(2 * np.pi * (doy - 80) / 365)
    days = idx.normalize()
    cloud = pd.Series(RNG.beta(4, 2, len(days.unique())), index=days.unique())
    return peak_mw * shape * season * cloud.reindex(days).values


def _load_profile(idx: pd.DatetimeIndex, base_mw: float) -> np.ndarray:
    h = idx.hour.values + idx.minute.values / 60
    daily = (0.82 + 0.13 * np.exp(-((h - 9) / 2.5) ** 2)
             + 0.15 * np.exp(-((h - 19) / 2.2) ** 2) - 0.08 * np.exp(-((h - 3.5) / 2.5) ** 2))
    weekend = np.where(idx.dayofweek.values >= 5, 0.88, 1.0)
    winter = 1 + 0.15 * (idx.dayofyear.values - 244) / 120
    return base_mw * daily * weekend * winter + RNG.normal(0, base_mw * 0.01, len(idx))


def _price(idx, solar, load, solar_peak, level, hourly_only: bool) -> np.ndarray:
    days = idx.normalize().unique()
    # livello giornaliero AR(1) con ritorno alla media (gas, idraulicità, meteo)
    shocks = np.random.default_rng(7).normal(0, 7, len(days))  # stesso shock per tutte le zone
    ar = np.zeros(len(days))
    for i in range(1, len(days)):
        ar[i] = 0.8 * ar[i - 1] + shocks[i]
    daily_level = pd.Series(level + ar, index=days).reindex(idx.normalize()).values
    residual = (load - solar) / load.mean()
    p = daily_level + 120 * (residual - residual.mean()) + RNG.normal(0, 3, len(idx))

    if not hourly_only:
        # dente di sega: nei quarti d'ora la rampa del residuo non è "spalmata" sull'ora
        df = pd.DataFrame({"p": p, "res": residual}, index=idx)
        hour_key = idx.tz_convert("UTC").floor("h")  # in UTC per evitare ambiguità DST
        ramp = df["res"].groupby(hour_key).transform(lambda s: s.iloc[-1] - s.iloc[0])
        q = (idx.minute.values // 15) - 1.5
        p = p + 260 * ramp.values * q / 3
        p = p + RNG.normal(0, 4, len(idx)) * (solar / solar_peak + 0.3)
    return np.round(p, 2)


def _to_hourly(df: pd.DataFrame, col: str) -> pd.DataFrame:
    out = df.set_index("ts_utc")[col].resample("1h").mean().reset_index()
    out["zone"], out["resolution_min"] = df["zone"].iloc[0], 60
    return out[["ts_utc", "zone", col, "resolution_min"]]


def generate_synthetic_data() -> None:
    """Dati SINTETICI con la stessa struttura di quelli ENTSO-E (solo per provare la pipeline)."""
    idx = pd.date_range(START, pd.Timestamp(END) + pd.Timedelta(days=1), freq="15min",
                        tz=TZ, inclusive="left")
    switch = pd.Timestamp(CH_SWITCH_DATE, tz=TZ)
    prices, solar_all, load_all = [], [], []

    for zone, s_peak, l_base, lvl in [("CH", 4500, 7000, 95), ("DE_LU", 55000, 60000, 90)]:
        solar = _solar_profile(idx, s_peak)
        load = _load_profile(idx, l_base)
        p15 = _price(idx, solar, load, s_peak, lvl, hourly_only=False)
        if zone == "CH":
            # prima del passaggio, il mercato svizzero esprime un solo prezzo orario
            p_hourly_like = _price(idx, solar, load, s_peak, lvl, hourly_only=True)
            p15 = np.where(idx < switch, p_hourly_like, p15)

        base = lambda col, vals: pd.DataFrame({"ts_utc": idx.tz_convert("UTC"), "zone": zone,
                                               col: vals, "resolution_min": 15})
        pdf = base("price_eur_mwh", p15)
        if zone == "CH":
            pre = pdf[idx < switch]
            pdf = pd.concat([_to_hourly(pre, "price_eur_mwh").round({"price_eur_mwh": 2}), pdf[idx >= switch]])
        prices.append(pdf)
        sdf, ldf = base("solar_mw", np.round(solar, 1)), base("load_mw", np.round(load, 1))
        if zone == "CH":   # come su ENTSO-E: solare e carico svizzeri solo orari
            sdf, ldf = _to_hourly(sdf, "solar_mw"), _to_hourly(ldf, "load_mw")
        solar_all.append(sdf)
        load_all.append(ldf)

    pd.concat(prices).to_csv(DATA_RAW / "prices.csv", index=False)
    pd.concat(solar_all).to_csv(DATA_RAW / "solar.csv", index=False)
    pd.concat(load_all).to_csv(DATA_RAW / "load.csv", index=False)
    print(f"Dati sintetici salvati in {DATA_RAW}")


# ============================================================================
# 4. DATABASE
# ============================================================================

def _enrich(df: pd.DataFrame) -> pd.DataFrame:
    """Aggiunge le colonne temporali in ora locale usate dalle query."""
    ts = pd.to_datetime(df["ts_utc"], utc=True)
    loc = ts.dt.tz_convert(TZ)
    df = df.copy()
    df["ts_utc"] = ts.dt.strftime("%Y-%m-%d %H:%M:%S")
    df["ts_local"] = loc.dt.strftime("%Y-%m-%d %H:%M:%S")
    df["delivery_date"] = loc.dt.strftime("%Y-%m-%d")
    df["hour_local"] = loc.dt.hour
    df["quarter"] = loc.dt.minute // 15 + 1
    return df


def _clean_load(df: pd.DataFrame, frac: float = 0.3) -> pd.DataFrame:
    """Scarta i valori di carico implausibili (< 30 % della mediana della zona).

    Nei dati ENTSO-E per CH compaiono ore con ~90 MW invece di 6-8 GW: sono errori
    di pubblicazione. Li sostituisco con un'interpolazione lineare nel tempo.
    """
    df = df.copy()
    for zone, g in df.groupby("zone"):
        bad = g["load_mw"] < frac * g["load_mw"].median()
        if bad.any():
            print(f"[{zone}] carico: {bad.sum()} valori implausibili interpolati")
            s = g["load_mw"].mask(bad).interpolate(limit_direction="both")
            df.loc[g.index, "load_mw"] = s
    return df


def _to_15min(df: pd.DataFrame, col: str) -> pd.DataFrame:
    """Porta sulla griglia a 15 min le serie pubblicate a risoluzione oraria.

    ENTSO-E pubblica solare e carico svizzeri solo come medie orarie. Ogni media
    viene assegnata al centro dell'ora (hh:30) e interpolata linearmente al centro
    di ciascun quarto d'ora: si ottiene un profilo continuo invece di un gradino.
    Le righe create sono marcate con interpolated = 1.
    """
    out = []
    for zone, g in df.groupby("zone"):
        ts = pd.to_datetime(g["ts_utc"], utc=True)
        native = g[g["resolution_min"] == 15].assign(interpolated=0)
        hourly = g[g["resolution_min"] == 60]
        if not hourly.empty:
            h = pd.Series(hourly[col].values, index=ts[hourly.index] + pd.Timedelta(minutes=30))
            grid = pd.date_range(h.index.min().floor("h"), h.index.max().ceil("h"),
                                 freq="15min", inclusive="left")
            centres = grid + pd.Timedelta(minutes=7.5)
            vals = (h.reindex(h.index.union(centres)).interpolate("time")
                     .ffill().bfill().reindex(centres))
            up = pd.DataFrame({"ts_utc": grid, "zone": zone, col: vals.clip(lower=0).round(1).values,
                               "resolution_min": 60, "interpolated": 1})
            out.append(up)
        out.append(native)
    res = pd.concat(out, ignore_index=True)
    res["ts_utc"] = pd.to_datetime(res["ts_utc"], utc=True)
    return res.drop_duplicates(["zone", "ts_utc"]).sort_values(["zone", "ts_utc"])


def build_database() -> None:
    """Carica i CSV in SQLite: pulizia, griglia a 15 min, colonne in ora locale."""
    with sqlite3.connect(DB_PATH) as con:
        con.executescript(SCHEMA_SQL)
        for table in ("prices", "solar", "load"):
            raw = pd.read_csv(DATA_RAW / f"{table}.csv")
            if table == "load":
                raw = _clean_load(raw)
            if table != "prices":
                raw = _to_15min(raw, "solar_mw" if table == "solar" else "load_mw")
            df = _enrich(raw)
            # durante il cambio ora legale possono esistere chiavi locali duplicate:
            # la chiave primaria è su ts_utc, quindi nessun conflitto
            df.to_sql(table, con, if_exists="append", index=False)
            print(f"{table:7s}: {len(df):>7,} righe")
        # materializzo la griglia a 15 min (la vista ricalcola tutto a ogni join)
        con.executescript("""
            DROP TABLE IF EXISTS prices_15min;
            CREATE TABLE prices_15min AS SELECT * FROM v_prices_15min;
            CREATE UNIQUE INDEX idx_p15 ON prices_15min (zone, ts_utc);
            CREATE INDEX idx_p15_day ON prices_15min (zone, delivery_date, hour_local);
        """)
    print(f"Database pronto: {DB_PATH}")


# ============================================================================
# 5. VALORE DELLA FLESSIBILITÀ (BATTERIA, PROGRAMMAZIONE LINEARE)
# ============================================================================

from scipy.optimize import linprog
from scipy.sparse import eye, hstack, lil_matrix, vstack, csr_matrix


def optimise_day(prices: np.ndarray, dt_h: float, power_mw: float, energy_mwh: float,
                 eta_rt: float, cycles_per_day: float) -> tuple[np.ndarray, np.ndarray]:
    """Restituisce (carica, scarica) in MW per ogni intervallo del giorno."""
    n = len(prices)
    eta = np.sqrt(eta_rt)
    # variabili: [c_0..c_n-1, d_0..d_n-1, soc_0..soc_n-1]
    cost = np.concatenate([prices * dt_h, -prices * dt_h, np.zeros(n)])  # linprog minimizza

    # bilancio di energia: soc_t - soc_{t-1} - eta*c_t*dt + d_t*dt/eta = 0  (soc_{-1} = E/2)
    D = lil_matrix((n, n))
    D.setdiag(1)
    D.setdiag(-1, k=-1)
    A_eq = hstack([-eta * dt_h * eye(n), (dt_h / eta) * eye(n), D.tocsr()])
    b_eq = np.zeros(n)
    b_eq[0] = energy_mwh / 2
    # stato di carica finale = iniziale
    last = csr_matrix(([1.0], ([0], [3 * n - 1])), shape=(1, 3 * n))
    A_eq = vstack([A_eq, last])
    b_eq = np.append(b_eq, energy_mwh / 2)

    # limite di throughput giornaliero
    A_ub = csr_matrix(np.concatenate([np.zeros(n), np.full(n, dt_h), np.zeros(n)])[None, :])
    b_ub = [cycles_per_day * energy_mwh]

    bounds = [(0, power_mw)] * (2 * n) + [(0, energy_mwh)] * n
    res = linprog(cost, A_ub=A_ub, b_ub=b_ub, A_eq=A_eq, b_eq=b_eq,
                  bounds=bounds, method="highs")
    if not res.success:
        raise RuntimeError(res.message)
    return res.x[:n], res.x[n:2 * n]


def battery_value(p15: pd.DataFrame, battery: dict) -> pd.DataFrame:
    """p15: colonne delivery_date, hour_local, quarter, price_eur_mwh (solo giorni a 15 min)."""
    rows = []
    for day, g in p15.groupby("delivery_date"):
        g = g.sort_values(["hour_local", "quarter"])
        if len(g) not in (92, 96, 100) or len(g) % 4:   # giorno incompleto
            continue
        price = g["price_eur_mwh"].to_numpy()

        # strategia 15 min
        c, d = optimise_day(price, 0.25, **battery)
        rev15 = np.sum(price * (d - c) * 0.25)

        # strategia oraria: ottimizzo sulla media oraria, poi ripeto su 4 quarti
        p_h = price.reshape(-1, 4).mean(axis=1)
        ch, dh = optimise_day(p_h, 1.0, **battery)
        c_q, d_q = np.repeat(ch, 4), np.repeat(dh, 4)
        rev60 = np.sum(price * (d_q - c_q) * 0.25)

        rows.append({"delivery_date": day, "revenue_hourly_eur": rev60,
                     "revenue_15min_eur": rev15, "uplift_eur": rev15 - rev60})
    out = pd.DataFrame(rows)
    base = out["revenue_hourly_eur"].where(out["revenue_hourly_eur"].abs() > 1)
    out["uplift_pct"] = 100 * out["uplift_eur"] / base   # NaN nei giorni senza arbitraggio
    return out


# ============================================================================
# 6. MODELLO PREVISIONALE
# ============================================================================

from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.metrics import mean_absolute_error

FEATURES = ["hour_local", "quarter", "dow", "is_15min", "solar_mw", "load_mw",
            "p_lag_d1", "p_lag_d7", "p_d1_daily_mean"]


def build_features(df: pd.DataFrame) -> pd.DataFrame:
    """df: griglia a 15 min di una zona con ts_utc, price, solar_mw, load_mw."""
    df = df.sort_values("ts_utc").set_index("ts_utc")
    df["dow"] = pd.to_datetime(df["delivery_date"]).dt.dayofweek
    df["is_15min"] = (df["resolution_min"] == 15).astype(int)
    df["p_lag_d1"] = df["price_eur_mwh"].shift(freq="1D")
    df["p_lag_d7"] = df["price_eur_mwh"].shift(freq="7D")
    daily = df.groupby("delivery_date")["price_eur_mwh"].mean()
    prev = pd.Series(daily.shift(1).values, index=daily.index)
    df["p_d1_daily_mean"] = df["delivery_date"].map(prev)
    return df.dropna(subset=["p_lag_d1", "p_lag_d7", "p_d1_daily_mean"])


def train_and_evaluate(df: pd.DataFrame, test_days: int = 21) -> tuple[dict, pd.DataFrame]:
    feats = build_features(df)
    days = sorted(feats["delivery_date"].unique())
    split = days[-test_days]
    train, test = feats[feats["delivery_date"] < split], feats[feats["delivery_date"] >= split]

    model = HistGradientBoostingRegressor(max_iter=400, learning_rate=0.05,
                                          max_leaf_nodes=31, random_state=0)
    model.fit(train[FEATURES], train["price_eur_mwh"])
    pred = model.predict(test[FEATURES])

    out = test[["delivery_date", "price_eur_mwh", "p_lag_d1"]].copy()
    out["pred_ml"] = pred
    metrics = {
        "test_from": split,
        "mae_naive_d1": mean_absolute_error(out["price_eur_mwh"], out["p_lag_d1"]),
        "mae_ml": mean_absolute_error(out["price_eur_mwh"], out["pred_ml"]),
    }
    metrics["skill_vs_naive_pct"] = 100 * (1 - metrics["mae_ml"] / metrics["mae_naive_d1"])
    return {k: (round(v, 2) if isinstance(v, (float, np.floating)) else v)
            for k, v in metrics.items()}, out


# ============================================================================
# 7. ANALISI E FIGURE
# ============================================================================

PARAMS = {"switch_date": CH_SWITCH_DATE}
C_PRE, C_POST, C_DE = "#9AA5B1", "#1F5F8B", "#E07A1F"
plt.rcParams.update({"figure.dpi": 110, "axes.spines.top": False,
                     "axes.spines.right": False, "axes.grid": True, "grid.alpha": 0.3})


def run_query(name: str, con: sqlite3.Connection) -> pd.DataFrame:
    sql = QUERIES[name]
    return pd.read_sql_query(sql, con, params=PARAMS)


def load_grid(con, zone: str) -> pd.DataFrame:
    """Prezzi su griglia a 15 min uniti a solare e carico (SQL con JOIN)."""
    sql = """
        SELECT p.ts_utc, p.delivery_date, p.hour_local, p.quarter, p.resolution_min,
               p.price_eur_mwh, s.solar_mw, l.load_mw
        FROM prices_15min p
        LEFT JOIN solar s ON s.zone = p.zone AND s.ts_utc = p.ts_utc
        LEFT JOIN load  l ON l.zone = p.zone AND l.ts_utc = p.ts_utc
        WHERE p.zone = :zone
        ORDER BY p.ts_utc"""
    df = pd.read_sql_query(sql, con, params={"zone": zone})
    df["ts_utc"] = pd.to_datetime(df["ts_utc"], utc=True)
    missing = df[["solar_mw", "load_mw"]].isna().mean()
    if (missing > 0.02).any():
        print(f"[{zone}] attenzione: quote mancanti solare/carico = {missing.round(3).to_dict()}")
    return df


# ---------------------------------------------------------------- figure
def fig_example_days(grid_ch, grid_de):
    sw = pd.Timestamp(CH_SWITCH_DATE)
    days = [(sw - pd.Timedelta(days=8)).strftime("%Y-%m-%d"),
            (sw + pd.Timedelta(days=6)).strftime("%Y-%m-%d")]
    fig, axes = plt.subplots(1, 2, figsize=(12, 3.8), sharey=True)
    for ax, day, title in zip(axes, days, ["Prima del passaggio", "Dopo il passaggio"]):
        for g, lab, col in [(grid_ch, "CH", C_POST), (grid_de, "DE_LU", C_DE)]:
            d = g[g["delivery_date"] == day]
            x = d["hour_local"] + (d["quarter"] - 1) / 4
            ax.step(x, d["price_eur_mwh"], where="post", label=lab, color=col, lw=1.4)
        ax.set_title(f"{title} ({day})")
        ax.set_xlabel("Ora locale")
        ax.set_xticks(range(0, 25, 3))
    axes[0].set_ylabel("EUR/MWh")
    axes[0].legend()
    fig.tight_layout()
    fig.savefig(FIG_DIR / "01_giorni_esempio.png")
    plt.close(fig)


def fig_intra_hour_spread(spread):
    fig, ax = plt.subplots(figsize=(10, 3.8))
    for zone, period, col, ls in [("CH", "post", C_POST, "-"), ("DE_LU", "post", C_DE, "-"),
                                  ("DE_LU", "pre", C_DE, ":")]:
        d = spread[(spread.zone == zone) & (spread.period == period)]
        ax.plot(d.hour_local, d.avg_spread, color=col, ls=ls, marker="o", ms=3,
                label=f"{zone} – {'dopo' if period == 'post' else 'prima'} del 04.11")
    ax.set_xlabel("Ora locale")
    ax.set_ylabel("Spread medio max−min nell'ora [EUR/MWh]")
    ax.set_title("Variazione di prezzo all'interno dell'ora")
    ax.legend()
    fig.tight_layout()
    fig.savefig(FIG_DIR / "02_spread_intra_orario.png")
    plt.close(fig)


def fig_sawtooth(profile):
    fig, ax = plt.subplots(figsize=(10, 3.8))
    for zone, col in [("CH", C_POST), ("DE_LU", C_DE)]:
        d = profile[profile.zone == zone]
        ax.plot(d.hour_local + (d.quarter - 1) / 4, d.avg_dev_eur_mwh, color=col, lw=1.3,
                label=zone)
    ax.axhline(0, color="black", lw=0.8)
    ax.set_xlabel("Ora locale")
    ax.set_ylabel("Scostamento dalla media oraria [EUR/MWh]")
    ax.set_title("Profilo medio dei quarti d'ora (\"dente di sega\")")
    ax.legend()
    fig.tight_layout()
    fig.savefig(FIG_DIR / "03_dente_di_sega.png")
    plt.close(fig)


def fig_battery(bat):
    fig, ax = plt.subplots(figsize=(10, 3.8))
    x = pd.to_datetime(bat.delivery_date)
    ax.bar(x, bat.uplift_eur, color=C_POST)
    ax.set_ylabel("EUR/giorno")
    ax.set_title(f"Ricavo extra di una batteria {BATTERY['power_mw']} MW / "
                 f"{BATTERY['energy_mwh']} MWh con programma a 15 min invece che orario (CH)")
    fig.autofmt_xdate()
    fig.tight_layout()
    fig.savefig(FIG_DIR / "04_valore_flessibilita.png")
    plt.close(fig)


def fig_forecast(pred):
    d = pred[pred.delivery_date.isin(sorted(pred.delivery_date.unique())[:5])]
    fig, ax = plt.subplots(figsize=(12, 3.8))
    ax.plot(d.index, d.price_eur_mwh, color="black", lw=1.2, label="Effettivo")
    ax.plot(d.index, d.p_lag_d1, color=C_PRE, lw=1, label="Naive D-1")
    ax.plot(d.index, d.pred_ml, color=C_POST, lw=1.2, label="Gradient boosting")
    ax.set_ylabel("EUR/MWh")
    ax.set_title("Previsione del prezzo CH a 15 min – primi 5 giorni del test set")
    ax.legend()
    fig.tight_layout()
    fig.savefig(FIG_DIR / "05_previsione.png")
    plt.close(fig)


# ---------------------------------------------------------------- main
def run_analysis() -> dict:
    """Query SQL, batteria, previsione, figure e tabelle di risultato."""
    with sqlite3.connect(DB_PATH) as con:
        kpi = run_query("01_daily_kpi.sql", con)
        spread = run_query("02_intra_hour_spread.sql", con)
        profile = run_query("03_quarter_profile.sql", con)
        ch_de = run_query("04_ch_vs_de.sql", con)
        capture = run_query("05_pv_capture_price.sql", con)
        grid_ch, grid_de = load_grid(con, "CH"), load_grid(con, "DE_LU")

    post = grid_ch[grid_ch.resolution_min == 15]
    bat = battery_value(post, BATTERY)
    metrics, pred = train_and_evaluate(grid_ch)

    for name, df in [("kpi_giornalieri", kpi), ("spread_intra_orario", spread),
                     ("profilo_quarti", profile), ("ch_vs_de", ch_de),
                     ("capture_price_fv", capture), ("batteria", bat)]:
        df.to_csv(RESULTS_DIR / f"{name}.csv", index=False)

    fig_example_days(grid_ch, grid_de)
    fig_intra_hour_spread(spread)
    fig_sawtooth(profile)
    fig_battery(bat)
    fig_forecast(pred)

    summary = {
        "spread_intra_orario_medio_CH_post": round(
            spread[(spread.zone == "CH") & (spread.period == "post")].avg_spread.mean(), 2),
        "uplift_batteria_medio_eur_giorno": round(bat.uplift_eur.mean(), 1),
        "uplift_batteria_totale_pct": round(100 * bat.uplift_eur.sum()
                                            / bat.revenue_hourly_eur.sum(), 1),
        "giorni_batteria": len(bat),
        **{f"forecast_{k}": v for k, v in metrics.items()},
    }
    pd.Series(summary).to_csv(RESULTS_DIR / "sintesi.csv", header=["valore"])
    print("\nSintesi:")
    for k, v in summary.items():
        print(f"  {k:40s} {v}")
    print("\nCH vs DE_LU:\n", ch_de.to_string(index=False))
    print("\nCapture price FV:\n", capture.to_string(index=False))
    return summary
# ============================================================================
# 8. FIGURE ESPLICATIVE (per il README)
# ============================================================================
def fig_pipeline():
    """Schema a blocchi della pipeline."""
    from matplotlib.patches import FancyBboxPatch
    fig, ax = plt.subplots(figsize=(12, 4.0))
    ax.set_xlim(0, 12); ax.set_ylim(-0.2, 3.65); ax.axis("off")
    boxes = [
        (0.1, 1.2, "ENTSO-E API", "prezzi · solare · carico\nCH e DE_LU", "#E9EEF3"),
        (2.55, 1.2, "CSV grezzi", "data/raw/", "#E9EEF3"),
        (5.0, 1.2, "Database SQLite", "pulizia · griglia 15 min\nchiavi, vincoli, indici", "#D6E4EF"),
        (8.0, 2.45, "Analisi SQL", "CTE · window function · JOIN", "#C9DCEB"),
        (8.0, 1.2, "Batteria (LP)", "orario vs 15 min", "#C9DCEB"),
        (8.0, -0.05, "Previsione (ML)", "gradient boosting", "#C9DCEB"),
    ]
    w, h = 2.0, 1.05
    for x, y, t, s, c in boxes:
        ax.add_patch(FancyBboxPatch((x, y), w if x < 7 else 2.4, h, boxstyle="round,pad=0.04,rounding_size=0.12",
                                    fc=c, ec=C_POST, lw=1.2))
        bw = w if x < 7 else 2.4
        ax.text(x + bw / 2, y + h * 0.66, t, ha="center", va="center", fontsize=10, weight="bold", color="#1B1B1B")
        ax.text(x + bw / 2, y + h * 0.22, s, ha="center", va="center", fontsize=8, color="#444444")
    arrow = dict(arrowstyle="-|>", color=C_POST, lw=1.6)
    for x0, x1 in [(2.15, 2.5), (4.6, 4.95)]:
        ax.annotate("", (x1, 1.72), (x0, 1.72), arrowprops=arrow)
    for y1 in (2.97, 1.72, 0.47):
        ax.annotate("", (7.95, y1), (7.05, 1.72), arrowprops=arrow)
    ax.add_patch(FancyBboxPatch((10.75, 1.2), 1.15, h, boxstyle="round,pad=0.04,rounding_size=0.12",
                                fc="#FFF1E3", ec=C_DE, lw=1.2))
    ax.text(11.32, 1.72, "figures/\nresults/", ha="center", va="center", fontsize=9, weight="bold")
    for y0 in (2.97, 1.72, 0.47):
        ax.annotate("", (10.7, 1.72), (10.45, y0), arrowprops=dict(arrowstyle="-|>", color=C_DE, lw=1.3))
    ax.set_title("Pipeline del progetto", fontsize=12, weight="bold", loc="left")
    fig.tight_layout()
    fig.savefig(FIG_DIR / "00_pipeline.png", bbox_inches="tight")
    plt.close(fig)


def fig_concept(grid_ch: pd.DataFrame, day: str = "2026-11-10"):
    """Cosa vuol dire passare da 24 a 96 prezzi: un giorno reale e lo zoom su un'ora di rampa."""
    d = grid_ch[grid_ch.delivery_date == day]
    if d.empty:                                   # con altri periodi: primo giorno a 15 min
        d = grid_ch[grid_ch.resolution_min == 15]
        day = d.delivery_date.iloc[0]
        d = d[d.delivery_date == day]
    x = (d.hour_local + (d.quarter - 1) / 4).to_numpy()
    p = d.price_eur_mwh.to_numpy()
    ph = d.groupby("hour_local").price_eur_mwh.transform("mean").to_numpy()
    spread = d.groupby("hour_local").price_eur_mwh.agg(lambda s: s.max() - s.min())
    h_star = int(spread.idxmax())

    fig, (a1, a2) = plt.subplots(1, 2, figsize=(12, 4), gridspec_kw={"width_ratios": [2.3, 1]})
    a1.step(x, ph, where="post", color=C_PRE, lw=2, label="24 prezzi orari (media dell'ora)")
    a1.step(x, p, where="post", color=C_POST, lw=1.3, label="96 prezzi a 15 minuti")
    a1.axvspan(h_star, h_star + 1, color=C_DE, alpha=0.15)
    a1.set_xticks(range(0, 25, 3)); a1.set_xlabel("Ora locale"); a1.set_ylabel("EUR/MWh")
    a1.set_title(f"Prezzo Day-Ahead CH, {day}")
    a1.legend(loc="upper left")

    z = d[d.hour_local == h_star]
    q = z.quarter.to_numpy(); pz = z.price_eur_mwh.to_numpy()
    a2.hlines(pz, q - 0.42, q + 0.42, color=C_POST, lw=3.5, label="prezzo del quarto d'ora")
    a2.axhline(pz.mean(), color=C_PRE, lw=2, ls="--", label="prezzo orario equivalente")
    lo, hi = pz.min(), pz.max()
    a2.annotate("", (0.35, hi), (0.35, lo), arrowprops=dict(arrowstyle="<->", color=C_DE, lw=1.6))
    a2.text(0.45, lo + 0.62 * (hi - lo), f"spread\nintra-orario\n{hi - lo:.0f} EUR/MWh", color=C_DE,
            va="center", fontsize=9)
    a2.set_xlim(0.1, 4.6); a2.set_ylim(lo - 0.35 * (hi - lo) - 5, hi + 0.15 * (hi - lo) + 5)
    a2.set_xticks([1, 2, 3, 4], [f"{h_star:02d}:{m:02d}" for m in (0, 15, 30, 45)])
    a2.set_title(f"Zoom sull'ora {h_star:02d}–{h_star + 1:02d}")
    a2.legend(loc="lower right", fontsize=8)
    fig.tight_layout()
    fig.savefig(FIG_DIR / "00_concetto_15min.png")
    plt.close(fig)


def fig_interpolation(con, day: str = "2026-11-10"):
    """Come i dati solari CH, pubblicati solo come medie orarie, vengono portati ai quarti d'ora."""
    s = pd.read_sql_query("""SELECT hour_local, quarter, solar_mw, interpolated FROM solar
                             WHERE zone = 'CH' AND delivery_date = :d ORDER BY ts_utc""", con, params={"d": day})
    if s.empty or s.interpolated.max() == 0:
        return
    hourly = s.groupby("hour_local").solar_mw.mean()
    fig, ax = plt.subplots(figsize=(10, 3.4))
    ax.bar(hourly.index + 0.5, hourly.values, width=0.95, color=C_PRE, alpha=0.6, label="media oraria (dato ENTSO-E)")
    ax.plot(s.hour_local + (s.quarter - 1) / 4 + 0.125, s.solar_mw, "o-", ms=3, color=C_POST, lw=1.2,
            label="valore interpolato al centro del quarto d'ora")
    ax.set_xlim(5, 19); ax.set_xlabel("Ora locale"); ax.set_ylabel("MW")
    ax.set_title(f"Produzione solare CH, {day}: da medie orarie a griglia a 15 minuti")
    ax.legend()
    fig.tight_layout()
    fig.savefig(FIG_DIR / "00_interpolazione_solare.png")
    plt.close(fig)


def fig_battery_example(grid_ch: pd.DataFrame, bat: pd.DataFrame):
    """Le due strategie di batteria a confronto nel giorno con il maggior guadagno."""
    if bat.empty:
        return
    day = bat.loc[bat.uplift_eur.idxmax(), "delivery_date"]
    g = grid_ch[grid_ch.delivery_date == day].sort_values(["hour_local", "quarter"])
    price = g.price_eur_mwh.to_numpy()
    x = np.arange(len(price)) / 4
    c15, d15 = optimise_day(price, 0.25, **BATTERY)
    p_h = price.reshape(-1, 4).mean(axis=1)
    ch, dh = optimise_day(p_h, 1.0, **BATTERY)
    net15, net60 = d15 - c15, np.repeat(dh - ch, 4)
    r15, r60 = np.sum(price * net15 * 0.25), np.sum(price * net60 * 0.25)

    fig, (a1, a2) = plt.subplots(2, 1, figsize=(12, 5.4), sharex=True, gridspec_kw={"height_ratios": [1.2, 1]})
    a1.step(x, np.repeat(p_h, 4), where="post", color=C_PRE, lw=2, label="media oraria")
    a1.step(x, price, where="post", color=C_POST, lw=1.2, label="prezzo a 15 min")
    a1.set_ylabel("EUR/MWh"); a1.legend(loc="upper left")
    a1.set_title(f"Batteria {BATTERY['power_mw']:g} MW / {BATTERY['energy_mwh']:g} MWh – giorno {day}")
    a2.step(x, net60, where="post", color=C_PRE, lw=2, label=f"programma orario: {r60:,.0f} EUR")
    a2.step(x, net15, where="post", color=C_DE, lw=1.3, label=f"programma a 15 min: {r15:,.0f} EUR")
    a2.axhline(0, color="black", lw=0.7)
    a2.set_ylabel("MW  (+ scarica / − carica)"); a2.set_xlabel("Ora locale")
    a2.set_xticks(range(0, 25, 3)); a2.legend(loc="lower left")
    fig.tight_layout()
    fig.savefig(FIG_DIR / "06_batteria_esempio.png")
    plt.close(fig)


def make_explainer_figures():
    with sqlite3.connect(DB_PATH) as con:
        grid_ch = load_grid(con, "CH")
        fig_interpolation(con)
    bat = pd.read_csv(RESULTS_DIR / "batteria.csv")
    fig_pipeline()
    fig_concept(grid_ch)
    fig_battery_example(grid_ch, bat)


# ============================================================================
# 9. MAIN
# ============================================================================
def main():
    global START, END
    ap = argparse.ArgumentParser(description="Day-Ahead svizzero a 15 minuti: analisi con dati ENTSO-E")
    ap.add_argument("--synthetic", action="store_true", help="usa dati simulati (nessun token necessario)")
    ap.add_argument("--skip-download", action="store_true", help="riusa i CSV già presenti in data/raw/")
    ap.add_argument("--start", default=START, help=f"primo giorno di consegna (default {START})")
    ap.add_argument("--end", default=END, help="ultimo giorno di consegna (default: domani)")
    args = ap.parse_args()
    START, END = args.start, args.end

    if args.synthetic:
        generate_synthetic_data()
    elif not args.skip_download:
        fetch_entsoe_data()
    build_database()
    run_analysis()
    make_explainer_figures()
    print(f"\nFigure in {FIG_DIR}\nTabelle in {RESULTS_DIR}")


if __name__ == "__main__":
    main()
