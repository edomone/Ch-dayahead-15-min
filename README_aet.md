# ⚡ Day-Ahead svizzero a 15 minuti: cosa cambia?

> ⚠️ **BOZZA – risultati da dati sintetici.** Le figure e i numeri attuali vengono da un generatore sintetico che serve solo a provare la pipeline. Prima di pubblicare, rieseguire con i dati reali ENTSO-E (vedi [Avvio rapido](#avvio-rapido)) e aggiornare la sezione [Risultati](#risultati).

Dal **giorno di consegna 4 novembre 2026** il mercato Day-Ahead svizzero (asta EPEX SPOT delle 11:00) fissa i prezzi **ogni 15 minuti invece che ogni ora**: da 24 a 96 prezzi al giorno. Nei mercati UE accoppiati (SDAC) lo stesso passaggio è avvenuto il 1° ottobre 2025.

Questo progetto analizza con dati pubblici **cosa si vede nei prezzi dopo il passaggio** e **quanto vale la flessibilità** che la nuova granularità permette di sfruttare.

## Domande di ricerca

1. **Variabilità intra-oraria:** quanto oscilla il prezzo all'interno della stessa ora? È un'informazione che il mercato orario non esprimeva.
2. **Profilo "a dente di sega":** i quarti d'ora seguono uno schema sistematico (es. legato alle rampe di fotovoltaico e carico)?
3. **CH vs Germania:** com'è cambiato lo spread con DE_LU, che era già a 15 minuti?
4. **Fotovoltaico:** quanto cambia il *capture price* del FV se valutato a 15 minuti invece che su base oraria?
5. **Valore della flessibilità:** quanto guadagna in più una batteria (o un carico flessibile) programmata a 15 minuti rispetto a un programma orario?
6. **Previsione:** quanto migliora un modello ML rispetto a una previsione naive sul prezzo a 15 minuti?

## Struttura della repository

```
ch-dayahead-15min/
├── run_all.py                # esegue l'intera pipeline
├── src/
│   ├── config.py             # periodo, zone, parametri batteria
│   ├── fetch_entsoe.py       # download prezzi, solare e carico (ENTSO-E API)
│   ├── synthetic_data.py     # dati sintetici con la stessa struttura (per test)
│   ├── build_db.py           # caricamento in SQLite
│   ├── flexibility.py        # ottimizzazione LP della batteria (scipy/HiGHS)
│   ├── forecast.py           # baseline naive + gradient boosting
│   └── analysis.py           # query SQL, figure, tabelle
├── sql/
│   ├── schema.sql            # tabelle, vincoli, indici, vista su griglia a 15 min
│   └── queries/              # un file .sql per ogni analisi
├── notebooks/analisi.ipynb   # racconto dell'analisi passo per passo
├── figures/                  # grafici generati
└── results/                  # tabelle CSV generate
```

## Metodo

**Dati.** Dalla [ENTSO-E Transparency Platform](https://transparency.entsoe.eu/): prezzi Day-Ahead (12.1.D), generazione solare effettiva (B16) e carico effettivo per le zone `CH` e `DE_LU`, da settembre 2026 a oggi.

**Database.** I dati vengono caricati in SQLite. I prezzi CH precedenti al 4.11 sono orari: la vista `v_prices_15min` li "esplode" sui quattro quarti d'ora con una CTE ricorsiva, così tutte le analisi lavorano sulla stessa griglia. La griglia viene poi materializzata in una tabella indicizzata (`prices_15min`) per rendere veloci i join.

**Analisi in SQL** (`sql/queries/`):

| Query | Tecniche SQL | Cosa calcola |
|---|---|---|
| `01_daily_kpi.sql` | `GROUP BY`, aggregati, `CASE` | Media, min, max, range e deviazione standard giornalieri |
| `02_intra_hour_spread.sql` | CTE, `GROUP BY` annidati | Spread max−min dei 4 quarti per ogni ora |
| `03_quarter_profile.sql` | Window function `AVG() OVER (PARTITION BY …)` | Scostamento medio di ogni quarto dalla media dell'ora |
| `04_ch_vs_de.sql` | CTE, `JOIN … USING` | Spread CH − DE prima e dopo il passaggio |
| `05_pv_capture_price.sql` | Window function, prodotto pesato | Capture price FV a 15 min vs orario |

**Valore della flessibilità.** Per ogni giorno risolvo un problema di programmazione lineare (HiGHS via `scipy.optimize.linprog`) per una batteria da 1 MW / 2 MWh (η = 88 %, max 1,5 cicli/giorno), con due strategie valutate sugli stessi prezzi a 15 minuti:
- **orario:** programma costante nell'ora, ottimizzato sulla media oraria;
- **15 min:** programma libero quarto d'ora per quarto d'ora.

La differenza di ricavo misura il valore aggiunto della granularità.

**Previsione.** Gradient boosting (`HistGradientBoostingRegressor`) con prezzo D-1 e D-7 dello stesso quarto, media del giorno prima, calendario, solare e carico. Viene confrontato con la previsione naive "stesso quarto d'ora di ieri" sulle ultime 3 settimane.

## Risultati

> *Da compilare con i dati reali.* Valori indicativi dalla prova con dati sintetici:

| Indicatore | Valore (sintetico) |
|---|---|
| Spread medio intra-orario CH dopo il 4.11 | ~14 EUR/MWh |
| Ricavo extra batteria, programma a 15 min vs orario | ~23 EUR/giorno per MW |
| MAE previsione: naive D-1 → gradient boosting | 10,1 → 7,2 EUR/MWh |

![Giorni di esempio](figures/01_giorni_esempio.png)
![Spread intra-orario](figures/02_spread_intra_orario.png)
![Dente di sega](figures/03_dente_di_sega.png)
![Valore della flessibilità](figures/04_valore_flessibilita.png)
![Previsione](figures/05_previsione.png)

## Avvio rapido

**Senza installare nulla:** apri [`notebooks/analisi_colab.ipynb`](https://colab.research.google.com/github/<utente>/ch-dayahead-15min/blob/main/notebooks/analisi_colab.ipynb) in Google Colab, salva il token nei *Secrets* come `ENTSOE_API_KEY` e fai *Runtime → Run all*.

**In locale:**

```bash
git clone https://github.com/<utente>/ch-dayahead-15min.git
cd ch-dayahead-15min
pip install -r requirements.txt

# 1) Prova con dati sintetici (nessun token necessario)
python run_all.py --synthetic

# 2) Dati reali: token gratuito ENTSO-E
#    (registrazione su transparency.entsoe.eu, poi richiesta "Restful API access")
export ENTSOE_API_KEY="il-tuo-token"
python run_all.py
```

## Limiti e sviluppi futuri

- Il periodo dopo il passaggio è breve (poche settimane) e invernale, con poco fotovoltaico: le conclusioni andranno riviste con i dati del 2027.
- La previsione usa solare e carico **effettivi** come proxy: per un confronto corretto vanno sostituiti con le previsioni day-ahead (disponibili su ENTSO-E).
- La batteria è una *price-taker* con previsione perfetta: è un limite superiore del valore, non un ricavo realizzabile.
- Possibili estensioni: carico industriale flessibile (es. pompe di calore, processi spostabili), confronto con IT-NORD e FR, effetto dell'introduzione dei 15 minuti nelle aste di capacità transfrontaliere.

## Autore

**Edoardo Moneta** – Laurea magistrale in Ingegneria Energetica, Politecnico di Milano · [LinkedIn](#) · [GitHub](#)
