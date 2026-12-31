# ⚡ Swiss day-ahead market at 15 minutes: what changes?

![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)
![SQL](https://img.shields.io/badge/SQL-SQLite-003B57?logo=sqlite&logoColor=white)
![Data](https://img.shields.io/badge/Data-ENTSO--E-1F5F8B)
![License](https://img.shields.io/badge/License-MIT-lightgrey)

Since **delivery day 4 November 2026**, the Swiss day-ahead auction (EPEX SPOT, 11:00) sets the electricity price **every 15 minutes instead of every hour**: from 24 to 96 prices per day. In the coupled EU markets (SDAC) the same switch took place one year earlier, on 1 October 2025.

This project starts from public ENTSO-E data to answer two questions:
1. **What changed in the electricity prices** after the switch?
2. **How much is the flexibility** enabled by this new granularity worth?

📄 Full write-up of method, data and results (in Italian): [`docs/Prospetto_DayAhead_CH_15min.pdf`](docs/Prospetto_DayAhead_CH_15min.pdf)

---

## At a glance

| Indicator (ENTSO-E data, 1 Sep – 22 Dec 2026) | Value |
|---|---|
| Mean CH price variation **within the same hour** (max − min of the 4 quarters) | **25.6 EUR/MWh** (DE_LU: 21.0) |
| Share of the CH price variance that lies within the hour | **8.2 %** (DE_LU: 1.5 %) |
| Extra revenue of a 1 MW / 2 MWh battery with a 15-min instead of an hourly schedule | **+33 %** (+41.8 EUR/day) |
| PV capture price valued at 15 min instead of hourly | **−0.8 to −1.5 EUR/MWh** |
| Forecast error (MAE) of the CH price: naive D-1 → gradient boosting | 33.5 → 32.0 EUR/MWh (**−4 %**) |

---

## The idea in one figure

With the hourly market, each hour had a single price (grey). Now each quarter-hour has its own (blue), and within the same hour the differences can be large: in the example, between 16:00 and 17:00 the price goes from about 360 to over 530 EUR/MWh.

![Concept: hourly vs quarter-hourly prices](figures/00_concetto_15min.png)

The project measures this variation systematically, compares it with Germany (already at 15 minutes) and asks who gains and who loses from it.

---

## How it works

![Project pipeline](figures/00_pipeline.png)

All the code is in the single file **[`ch_dayahead_15min.py`](ch_dayahead_15min.py)**, organised in sections:

| Section | What it does |
|---|---|
| 1. Configuration | Period, bidding zones (CH, DE_LU), battery parameters |
| 2. SQL | Database schema and the 5 analysis queries (readable copy in [`sql/`](sql/)) |
| 3. Data | Download from ENTSO-E with `entsoe-py`, or synthetic data for testing |
| 4. Database | Cleaning, common 15-minute grid, loading into SQLite |
| 5. Flexibility | Linear programming (LP) of a battery, hourly vs 15 minutes |
| 6. Forecast | Gradient boosting on the 15-minute price against a naive baseline |
| 7–8. Analysis and figures | Tables in `results/`, charts in `figures/` |

### 1. ENTSO-E data

Day-ahead prices, actual solar generation and actual load for Switzerland (CH) and Germany-Luxembourg (DE_LU) are downloaded from the [ENTSO-E Transparency Platform](https://transparency.entsoe.eu/).

For Switzerland, ENTSO-E publishes solar generation and load **only as hourly averages**. To use them together with 15-minute prices, each average is placed at the centre of its hour and linearly interpolated to the centre of each quarter-hour. These rows are flagged `interpolated = 1` in the database.

![Interpolation of CH solar data](figures/00_interpolazione_solare.png)

Quality checks: 53 clearly wrong CH load values (~90 MW instead of 6–8 GW) are interpolated; the missing DE_LU days (20 Nov and 19 Dec) are excluded from the comparisons; all keys are in UTC to handle the daylight-saving change.

### 2. Database and SQL analysis

The data are loaded into **SQLite** with primary keys, `CHECK` constraints and indexes. The hourly Swiss prices before 4 November are "exploded" over the four quarter-hours with a **recursive CTE**, so that all analyses work on the same grid:

```sql
CREATE VIEW v_prices_15min AS
WITH RECURSIVE q(n) AS (SELECT 0 UNION ALL SELECT n + 1 FROM q WHERE n < 3)
SELECT p.zone, p.delivery_date, p.hour_local,
       CASE WHEN p.resolution_min = 60 THEN q.n + 1 ELSE p.quarter END AS quarter,
       ...
FROM prices p JOIN q ON (p.resolution_min = 60 OR q.n = 0);
```

| Query | SQL technique | What it computes |
|---|---|---|
| [`01_daily_kpi.sql`](sql/queries/01_daily_kpi.sql) | `GROUP BY`, aggregates, `CASE` | Daily mean, min, max, range and standard deviation |
| [`02_intra_hour_spread.sql`](sql/queries/02_intra_hour_spread.sql) | CTE, nested `GROUP BY` | Max − min spread of the 4 quarters of each hour |
| [`03_quarter_profile.sql`](sql/queries/03_quarter_profile.sql) | Window function `AVG() OVER (PARTITION BY …)` | Deviation of each quarter from the mean of its hour |
| [`04_ch_vs_de.sql`](sql/queries/04_ch_vs_de.sql) | CTE, `JOIN … USING` | CH − DE spread before and after the switch |
| [`05_pv_capture_price.sql`](sql/queries/05_pv_capture_price.sql) | Window function, weighted average | PV capture price at 15 min and hourly |

### 3. Value of flexibility

For each day after 4 November, I solve a **linear programming** problem (HiGHS solver via `scipy.optimize.linprog`) for a 1 MW / 2 MWh battery, with 88 % round-trip efficiency and at most 1.5 cycles per day. Two strategies, both settled at the real 15-minute prices:

- **hourly schedule**: optimised on the hourly mean and constant over the four quarters, as in an hourly market;
- **15-minute schedule**: free quarter-hour by quarter-hour.

The revenue difference isolates the value of the granularity alone. On the best day (7 December) the 15-minute schedule earns 505 EUR against 279:

![Example battery schedule](figures/06_batteria_esempio.png)

### 4. Forecast

A `HistGradientBoostingRegressor` (scikit-learn) predicts the CH price of each quarter-hour from the prices of the previous day and of the previous week, the calendar, solar generation and load. It is validated on the last 3 weeks and compared with the naive forecast "same quarter-hour as yesterday".

---

## Results

### Before and after the switch

Before 4 November the Swiss price is an hourly step; afterwards it closely follows the German 15-minute profile.

![Example days](figures/01_giorni_esempio.png)

### The price moves within the hour

The Swiss intra-hour spread is highest in the ramp hours: morning (6–7 h), mid-morning (9–10 h) and afternoon (15–16 h), with values up to 40 EUR/MWh.

![Intra-hour spread](figures/02_spread_intra_orario.png)

### The "sawtooth" profile

On average, in the hours when demand rises (5–7 h, 14–17 h) the first quarter-hour is 12–21 EUR/MWh below the mean of the hour and the last one 11–20 above it. In the hours when demand falls the pattern is reversed. The price then "jumps" at the change of hour. A hypothesis still to be verified: part of the supply still follows hourly schedules, starting with cross-border capacity, which is still allocated hourly.

![Sawtooth profile](figures/03_dente_di_sega.png)

### More value for flexibility

Over 49 days the battery earns 6,173 EUR with the hourly schedule and 8,222 EUR with the 15-minute one (+33 %). The gain is positive every day, but 61 % of it is concentrated in 9 days: the first week of the new market and the price peaks of 3–7 December.

![Value of flexibility](figures/04_valore_flessibilita.png)

### Forecast: peaks remain hard to predict

The model follows normal days well, but it does not anticipate the peaks above 700 EUR/MWh in early December (a cold spell with little wind), which depend on factors not included among the features (weather, gas, imports).

![Forecast](figures/05_previsione.png)

---

## Quick start

### Locally

```bash
git clone https://github.com/edomone/Ch-dayahead-15-min.git
cd Ch-dayahead-15-min
pip install -r requirements.txt

# test run with simulated data (no token needed)
python ch_dayahead_15min.py --synthetic

# real data: a free ENTSO-E token is needed
#   Windows (PowerShell):  $env:ENTSOE_API_KEY="your-token"
#   macOS / Linux:         export ENTSOE_API_KEY="your-token"
python ch_dayahead_15min.py --end 2026-12-22
```

Options: `--synthetic` (simulated data), `--skip-download` (reuse the CSV files already downloaded), `--start` and `--end` (analysis period). The token is obtained by registering on the Transparency Platform and requesting API access from transparency@entsoe.eu (subject: "RESTful API access").

### On Google Colab

Open [`notebooks/analisi_colab.ipynb`](https://colab.research.google.com/github/edomone/Ch-dayahead-15-min/blob/main/notebooks/analisi_colab.ipynb), store the token in *Secrets* (🔑 icon) as `ENTSOE_API_KEY` and run *Runtime → Run all*.

The notebook [`notebooks/analisi.ipynb`](notebooks/analisi.ipynb) walks through the analysis step by step, with the SQL queries and the results.

---

## Repository structure

```
Ch-dayahead-15-min/
├── ch_dayahead_15min.py      # all the code: data, database, SQL, models, figures
├── sql/                      # SQL schema and queries (readable copy of those in the script)
├── notebooks/
│   ├── analisi.ipynb         # step-by-step analysis (run on real data)
│   └── analisi_colab.ipynb   # Google Colab version
├── docs/                     # PDF write-up of method and results
├── figures/                  # charts
├── results/                  # CSV result tables
└── data/raw/                 # downloaded data (not versioned)
```

## Limitations and next steps

- **Short, winter-only period.** With 49 days at 15 minutes, the before/after comparisons mix the effect of granularity with that of the season. They should be repeated with 2027 data, when there will be more solar generation.
- **CH solar generation and load are only hourly**, interpolated to quarter-hours. Coverage of Swiss PV on ENTSO-E is probably partial.
- **The battery is ideal**: perfect foresight, no effect on prices, no degradation. The result is therefore an upper bound.
- **The forecast** uses actual solar generation and load instead of forecasts. Natural next steps are to use the ENTSO-E day-ahead forecasts, add weather and gas prices, and compare with IT-NORD and FR.

## Author

**Edoardo Moneta** – MSc in Energy Engineering, Politecnico di Milano · [LinkedIn](#) · [GitHub](https://github.com/edomone)
