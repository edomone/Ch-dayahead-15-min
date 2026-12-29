# ⚡ Day-Ahead svizzero a 15 minuti: cosa cambia?

![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)
![SQL](https://img.shields.io/badge/SQL-SQLite-003B57?logo=sqlite&logoColor=white)
![Dati](https://img.shields.io/badge/Dati-ENTSO--E-1F5F8B)
![Licenza](https://img.shields.io/badge/Licenza-MIT-lightgrey)

Dal **giorno di consegna 4 novembre 2026** l'asta Day-Ahead svizzera (EPEX SPOT, ore 11:00) fissa il prezzo dell'energia **ogni 15 minuti invece che ogni ora**: si passa da 24 a 96 prezzi al giorno. Nei mercati UE accoppiati (SDAC) lo stesso passaggio è avvenuto il 1° ottobre 2025.

Questo progetto usa i dati pubblici ENTSO-E per rispondere a due domande:
1. **Che cosa si vede nei prezzi** dopo il passaggio?
2. **Quanto vale la flessibilità** che la nuova granularità permette di sfruttare?

📄 Prospetto completo di metodo, dati e risultati: [`docs/Prospetto_DayAhead_CH_15min.pdf`](docs/Prospetto_DayAhead_CH_15min.pdf)

---

## In breve

| Indicatore (dati ENTSO-E, 01.09 – 22.12.2026) | Valore |
|---|---|
| Variazione media del prezzo CH **dentro la stessa ora** (max − min dei 4 quarti) | **25,6 EUR/MWh** (DE_LU: 21,0) |
| Quota della varianza del prezzo CH interna all'ora | **8,2 %** (DE_LU: 1,5 %) |
| Ricavo extra di una batteria 1 MW / 2 MWh con programma a 15 min invece che orario | **+33 %** (+41,8 EUR/giorno) |
| Capture price del fotovoltaico valutato a 15 min invece che su base oraria | **da −0,8 a −1,5 EUR/MWh** |
| Errore di previsione (MAE) del prezzo CH: naive D-1 → gradient boosting | 33,5 → 32,0 EUR/MWh (**−4 %**) |

---

## L'idea in una figura

Con il mercato orario ogni ora aveva un solo prezzo (in grigio). Ora ogni quarto d'ora ha il suo (in blu), e dentro la stessa ora le differenze possono essere grandi: nell'esempio, tra le 16:00 e le 17:00 il prezzo passa da circa 360 a oltre 530 EUR/MWh.

![Concetto: prezzi orari contro prezzi a 15 minuti](figures/00_concetto_15min.png)

Il progetto misura questa variazione in modo sistematico, la confronta con la Germania (già a 15 minuti) e si chiede chi ci guadagna e chi ci perde.

---

## Come funziona

![Pipeline del progetto](figures/00_pipeline.png)

Tutto il codice è nel file unico **[`ch_dayahead_15min.py`](ch_dayahead_15min.py)**, diviso in sezioni:

| Sezione | Cosa fa |
|---|---|
| 1. Configurazione | Periodo, zone di offerta (CH, DE_LU), parametri della batteria |
| 2. SQL | Schema del database e le 5 query di analisi (copia leggibile in [`sql/`](sql/)) |
| 3. Dati | Download da ENTSO-E con `entsoe-py` oppure dati sintetici per i test |
| 4. Database | Pulizia, griglia comune a 15 minuti, caricamento in SQLite |
| 5. Flessibilità | Ottimizzazione lineare (LP) di una batteria, orario vs 15 minuti |
| 6. Previsione | Gradient boosting sul prezzo a 15 minuti contro una baseline naive |
| 7–8. Analisi e figure | Tabelle in `results/`, grafici in `figures/` |

### 1. Dati ENTSO-E

Dalla [ENTSO-E Transparency Platform](https://transparency.entsoe.eu/) vengono scaricati prezzi Day-Ahead, produzione solare effettiva e carico effettivo di Svizzera (CH) e Germania-Lussemburgo (DE_LU).

Per la Svizzera, ENTSO-E pubblica solare e carico **solo come medie orarie**. Per usarli insieme ai prezzi a 15 minuti, ogni media viene assegnata al centro dell'ora e interpolata linearmente al centro di ciascun quarto d'ora. Le righe ottenute così sono marcate `interpolated = 1` nel database.

![Interpolazione del solare CH](figures/00_interpolazione_solare.png)

Controlli di qualità applicati: 53 valori di carico CH palesemente errati (~90 MW invece di 6–8 GW) vengono interpolati; i giorni mancanti di DE_LU (20.11 e 19.12) sono esclusi dai confronti; tutte le chiavi sono in UTC per gestire il cambio d'ora.

### 2. Database e analisi in SQL

I dati vengono caricati in **SQLite** con chiavi primarie, vincoli `CHECK` e indici. I prezzi orari svizzeri precedenti al 4.11 vengono "esplosi" sui quattro quarti d'ora con una **CTE ricorsiva**, così tutte le analisi lavorano sulla stessa griglia:

```sql
CREATE VIEW v_prices_15min AS
WITH RECURSIVE q(n) AS (SELECT 0 UNION ALL SELECT n + 1 FROM q WHERE n < 3)
SELECT p.zone, p.delivery_date, p.hour_local,
       CASE WHEN p.resolution_min = 60 THEN q.n + 1 ELSE p.quarter END AS quarter,
       ...
FROM prices p JOIN q ON (p.resolution_min = 60 OR q.n = 0);
```

| Query | Tecnica SQL | Cosa calcola |
|---|---|---|
| [`01_daily_kpi.sql`](sql/queries/01_daily_kpi.sql) | `GROUP BY`, aggregati, `CASE` | Media, min, max, range e deviazione standard giornalieri |
| [`02_intra_hour_spread.sql`](sql/queries/02_intra_hour_spread.sql) | CTE, `GROUP BY` annidati | Spread max − min dei 4 quarti di ogni ora |
| [`03_quarter_profile.sql`](sql/queries/03_quarter_profile.sql) | Window function `AVG() OVER (PARTITION BY …)` | Scostamento di ogni quarto dalla media della sua ora |
| [`04_ch_vs_de.sql`](sql/queries/04_ch_vs_de.sql) | CTE, `JOIN … USING` | Spread CH − DE prima e dopo il passaggio |
| [`05_pv_capture_price.sql`](sql/queries/05_pv_capture_price.sql) | Window function, media pesata | Capture price FV a 15 min e orario |

### 3. Valore della flessibilità

Per ogni giorno dopo il 4.11 risolvo un problema di **programmazione lineare** (solver HiGHS via `scipy.optimize.linprog`) per una batteria da 1 MW / 2 MWh, con rendimento round-trip dell'88 % e al massimo 1,5 cicli al giorno. Due strategie, entrambe pagate ai prezzi reali a 15 minuti:

- **programma orario**: ottimizzato sulla media oraria e costante nei quattro quarti, come in un mercato orario;
- **programma a 15 minuti**: libero quarto d'ora per quarto d'ora.

La differenza di ricavo isola il valore della sola granularità. Nel giorno migliore (7 dicembre) il programma a 15 minuti incassa 505 EUR contro 279:

![Esempio di programma della batteria](figures/06_batteria_esempio.png)

### 4. Previsione

Un `HistGradientBoostingRegressor` (scikit-learn) prevede il prezzo CH di ogni quarto d'ora a partire dai prezzi del giorno prima e della settimana prima, dal calendario, dal solare e dal carico. È validato sulle ultime 3 settimane e confrontato con la previsione naive "stesso quarto d'ora di ieri".

---

## Risultati

### Prima e dopo il passaggio

Prima del 4 novembre il prezzo svizzero è un gradino orario; dopo segue da vicino il profilo tedesco a 15 minuti.

![Giorni di esempio](figures/01_giorni_esempio.png)

### Il prezzo si muove dentro l'ora

Lo spread intra-orario svizzero è più alto nelle ore di rampa: mattino (6–7 h), metà mattina (9–10 h) e pomeriggio (15–16 h), con valori fino a 40 EUR/MWh.

![Spread intra-orario](figures/02_spread_intra_orario.png)

### Il profilo "a dente di sega"

In media, nelle ore in cui la domanda sale (5–7 h, 14–17 h) il primo quarto d'ora è 12–21 EUR/MWh sotto la media dell'ora e l'ultimo 11–20 sopra. Nelle ore di discesa lo schema si inverte. Il prezzo poi "salta" al cambio d'ora. Un'ipotesi da verificare: una parte dell'offerta segue ancora programmi orari, a partire dalla capacità transfrontaliera, ancora allocata su base oraria.

![Dente di sega](figures/03_dente_di_sega.png)

### Più valore alla flessibilità

Su 49 giorni la batteria incassa 6 173 EUR con il programma orario e 8 222 EUR con quello a 15 minuti (+33 %). Il guadagno è positivo ogni giorno, ma il 61 % si concentra in 9 giorni: la prima settimana del nuovo mercato e i picchi di prezzo del 3–7 dicembre.

![Valore della flessibilità](figures/04_valore_flessibilita.png)

### Previsione: i picchi restano difficili

Il modello segue bene i giorni normali, ma non anticipa i picchi oltre 700 EUR/MWh di inizio dicembre (ondata di freddo con poco vento), che dipendono da fattori non inclusi tra le variabili (meteo, gas, import).

![Previsione](figures/05_previsione.png)

---

## Avvio rapido

### In locale

```bash
git clone https://github.com/<utente>/ch-dayahead-15min.git
cd ch-dayahead-15min
pip install -r requirements.txt

# prova con dati simulati (nessun token necessario)
python ch_dayahead_15min.py --synthetic

# dati reali: serve un token gratuito ENTSO-E
#   Windows (PowerShell):  $env:ENTSOE_API_KEY="il-tuo-token"
#   macOS / Linux:         export ENTSOE_API_KEY="il-tuo-token"
python ch_dayahead_15min.py --end 2026-12-22
```

Opzioni: `--synthetic` (dati simulati), `--skip-download` (riusa i CSV già scaricati), `--start` e `--end` (periodo di analisi). Il token si ottiene registrandosi sulla Transparency Platform e chiedendo l'accesso API a transparency@entsoe.eu (oggetto: "RESTful API access").

### Su Google Colab

Apri [`notebooks/analisi_colab.ipynb`](https://colab.research.google.com/github/<utente>/ch-dayahead-15min/blob/main/notebooks/analisi_colab.ipynb), salva il token nei *Secrets* (icona 🔑) come `ENTSOE_API_KEY` e fai *Runtime → Run all*.

Il notebook [`notebooks/analisi.ipynb`](notebooks/analisi.ipynb) ripercorre l'analisi passo per passo, con le query SQL e i risultati.

---

## Struttura della repository

```
ch-dayahead-15min/
├── ch_dayahead_15min.py      # tutto il codice: dati, database, SQL, modelli, figure
├── sql/                      # schema e query SQL (copia leggibile di quelle nello script)
├── notebooks/
│   ├── analisi.ipynb         # analisi passo per passo (eseguito sui dati reali)
│   └── analisi_colab.ipynb   # versione per Google Colab
├── docs/                     # prospetto PDF di metodo e risultati
├── figures/                  # grafici
├── results/                  # tabelle CSV dei risultati
└── data/raw/                 # dati scaricati (non versionati)
```

## Limiti e sviluppi futuri

- **Periodo breve e invernale.** Con 49 giorni a 15 minuti, i confronti prima/dopo mescolano l'effetto della granularità con quello della stagione. Andranno ripetuti con i dati del 2027, quando ci sarà più fotovoltaico.
- **Solare e carico CH solo orari**, interpolati sui quarti d'ora. La copertura del fotovoltaico svizzero su ENTSO-E è probabilmente parziale.
- **La batteria è ideale**: previsione perfetta, nessun effetto sui prezzi, nessun degrado. Il risultato è quindi un limite superiore.
- **La previsione** usa solare e carico effettivi al posto delle previsioni. Gli sviluppi naturali sono usare le previsioni day-ahead ENTSO-E, aggiungere meteo e prezzo del gas, e confrontare con IT-NORD e FR.

## Autore

**Edoardo** – Laurea magistrale in Ingegneria Energetica, Politecnico di Milano · [LinkedIn](#) · [GitHub](#)
