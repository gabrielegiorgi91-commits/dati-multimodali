# Simulazione E5 in cloud

Esegue su GitHub Actions la simulazione E5 della tesi (decisori a confronto durante le
interruzioni reali di Roma), divisa in fette che girano in parallelo.

## Che cosa c'è qui

| Percorso | Che cos'è |
|---|---|
| `codice/` | copia del codice del simulatore, con la stessa struttura della cartella di lavoro locale. Si aggiorna con `cloud/copia_codice.sh`, non a mano. |
| `richieste/<nome>.json` | una richiesta per file. Aggiungerne una su `main` avvia il workflow `simulazione-e5`. |
| `piano.py` | legge la richiesta, la controlla e prepara un lavoro per ogni coppia (giorno, fetta). |
| `prendi_dati.sh` | prepara i dati di una fetta, controllando le impronte. |
| `esegui_fetta.py` | lancia il simulatore con `--shard K/N`. |
| `unisci_risultati.py` | unisce le fette di ogni giorno (`unisci_fette.py`) e scrive le tabelle (`e5_tabella.py`). |
| `requisiti.txt` | versioni dei pacchetti, le stesse dell'ambiente locale. |

**Rete generale (17/12/2026).** Altri due workflow, con ingressi dal ramo `dati-rete` (`ingressi_rete.sh`) e risultati nella stessa release:
`rete_base/<nome>.json` calcola la rete senza interruzioni; `catalogo/<nome>.json` (`catalogo.py`) calcola l'effetto delle interruzioni possibili, una alla volta.

## Dati

Niente dati in chiaro nel repository: in chiaro ci sono solo il codice e i log, che riportano esiti e tempi ma non i dati.

- **Ingressi:** il ramo `dati-cloud` contiene un pacchetto cifrato con `ARCHIVE_KEY`, diviso in parti da 45 MB e accompagnato dalle impronte SHA-256. Lo prepara `cloud/prepara_pacchetto.sh`. Contiene:
  - i file di `D_previsione/results_giorni` per i giorni dal 2 all'11 dicembre 2026;
  - i file fissi del modello di rete.
- **Orari GTFS:** vengono dalla release `static-gtfs`. Il workflow verifica che l'impronta coincida con quella della copia locale usata in tesi, altrimenti si ferma.
- **Uscite delle fette:** sono cifrate prima di diventare artefatti del workflow e si cancellano dopo 3 giorni.
- **Risultati:** vanno nella release `e5-risultati`, nel file `<nome>.tar.enc`, cifrato. In locale si scaricano e si decifrano con `cloud/scarica_risultati.sh <nome>`.

## Richiesta

```json
{
  "descrizione": "testo libero",
  "giorni": ["20261204", "20261205"],
  "viaggiatori": 100,
  "fette": 10,
  "semi": [101],
  "durate_da": ["20261202", "20261203", "20261207"],
  "cartella_d": "results_giorni/{giorno}",
  "dalle_ore": 5,
  "limita_episodi": 40
}
```

- **Lavori:** uno per ogni (giorno, seme, fetta). Ogni seme estrae `viaggiatori` viaggiatori indipendenti.
- **`semi`:** può essere sostituito da `"seed": 101` per un solo seme.
- **`durate_da`** è facoltativo. Se manca, le durate sono stimate sullo stesso giorno escludendo ogni volta l'episodio, come nel Monte Carlo del cap. 10.
- **`cartella_d`** è facoltativo. Indica la cartella sotto `D_previsione/` e il valore predefinito è `results_giorni/{giorno}`. Per il cap. 10 si usa `results_corretto_20261202`.
- **`limita_episodi`** è facoltativo e serve solo per le prove.
- **`citta`** è facoltativo (dal 15/12/2026): `roma` (predefinita), `helsinki` o `napoli`. Il simulatore gira con `DISD_CITTA` e la `cartella_d` predefinita diventa `results_citta/<citta>/{giorno}`.
- **`multimodale`** (dal 16/12/2026): `true` usa la rete con metro, Cotral e treni regionali, le interruzioni vere e gli avvisi pubblicati di ogni modo. Solo Roma. Con questo campo si possono usare:
  - `modi`: `{giorno: [modi]}`, il tipo di interruzione incontrata dai viaggiatori (`bus`, `metro`, `ferrovie_cotral`, `treni`, `bus_cotral`). Predefinito `bus`. I risultati dei modi diversi da `bus` sono in `<modo>/`;
  - `viaggiatori_modo`: `{modo: numero}`, dove diverso da `viaggiatori`;
  - `e4`: `{"giorno": ..., "richieste": ...}`, esegue `replay_day.py` nei due limiti (`e4_keep/`, `e4_drop/`).
- **Vincoli:**
  - `durate_da` non può contenere giorni simulati;
  - `fette` non può superare `viaggiatori`;
  - giorni × semi × fette non può superare 256.
- **Lavori in parallelo:** al massimo 18 alla volta. GitHub ne consente 20 per account, e due restano liberi per la raccolta dati.
- **Uscita:**
  - `<giorno>/seme_<s>/`: fette unite e tabella del seme;
  - `<giorno>/mc_requests_tutti_i_semi.csv` e `<giorno>/tabella.txt`: tutti i semi del giorno insieme;
  - `tabella_tutti_i_giorni.txt`: tutti i giorni insieme, se sono più di uno.

## Perché il risultato è uguale a quello locale

- Ogni fetta ripete identica la selezione dei viaggiatori, poi simula solo il proprio blocco consecutivo nell'ordine dell'esecuzione intera.
- `PYTHONHASHSEED=0` fissa l'ordine degli insiemi di Python.
- `unisci_fette.py` si ferma se le fette non hanno selezionato esattamente gli stessi viaggiatori: confronta l'impronta SHA-256 dell'elenco.
- Prova del 14/12/2026, 11 dicembre, 6 viaggiatori, 2 fette: tabella, riepilogo e tracce sono identici all'esecuzione intera. Cambiano solo i tempi di calcolo.

## Cammini OSM delle altre città (workflow `cammini-osm`, dal 15/12/2026)

`simulazione/cammini_osm/<nome>.json` avvia il calcolo dei cammini a piedi sulle strade di OpenStreetMap fra le fermate di Helsinki e Napoli (`codice/E_giornata_reale/src/osm_walks.py --city`). Gira in cloud perché il PC locale non ha memoria sufficiente per leggere gli estratti OSM.

- **Ingressi:**
  - l'estratto datato di Geofabrik (pubblico, ODbL);
  - l'orario della release `static-gtfs`.

  Entrambi vengono controllati con le impronte SHA-256 scritte nella richiesta.
- **Risultati:** nella release `e5-risultati`, file `<nome>_<citta>.tar.enc`, cifrato. In locale si scaricano con `cloud/scarica_risultati.sh <nome>_<citta>`.
