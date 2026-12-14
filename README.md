# Archivio dati multimodale di Roma — tesi Master DISD

Raccolta automatica, su GitHub Actions, dei dati necessari a costruire la rete
multimodale di Roma e lo storico delle perturbazioni. Tutti gli archivi sono
**cifrati** prima della pubblicazione: nel repository pubblico restano in chiaro
solo il codice e i manifest (metadati senza contenuto).

## Fonti e frequenze (URL e formati verificati il 01-02/12/2026)

Dal 02/12/2026 tutto è raccolto dal workflow `raccolta-continua` (esecuzioni di
circa 5,5 ore che si avviano a catena). Gli altri workflow restano per avvii manuali.

| Workflow | Fonte | Che cosa | Frequenza |
| --- | --- | --- | --- |
| `rsm-realtime` | Roma Servizi per la Mobilità | avvisi di servizio (tutta la rete), aggiornamenti corse e posizioni veicoli (flotte Atac e Roma TPL) | ogni 60 s |
| `gtfs-statici` | RSM (Atac, Troiani, SAP, BIS, TUSCIA) e Cotral | orari programmati GTFS | 1 volta al giorno |
| `trenitalia-tabelloni` | ViaggiaTreno | partenze e arrivi di circa 20 stazioni dell'area romana; elenco dei treni visti | ogni 30 min |
| `raccolta-continua` | BusOne (ripubblica dati Cotral) | posizioni GPS dei bus Cotral, GTFS-Realtime; uso personale non commerciale dichiarato | ogni 60 s |
| `raccolta-continua` | Cotral, pagina Open Data | GTFS statico ferroviario (Metromare, Roma-Viterbo) | 1 volta al giorno |
| `raccolta-continua` | RSM, API WordPress | avvisi di infomobilità (deviazioni in corso e in agenda), comunicati, alert, primo piano | 5-30 min; archivio completo 1 volta al giorno |
| `raccolta-continua` | ViaggiaTreno/RFI | avvisi di circolazione ferroviaria con ora di inizio evento | ogni 5 min |
| `raccolta-continua` | Cotral | stato in tempo reale delle ferrovie; elenco modifiche al servizio | 5 / 15 min |
| `raccolta-continua` | HSL, Helsinki (CC BY 4.0, attribuzione «Helsingin seudun liikenne HSL») | posizioni dei veicoli (bus, tram, metro, treni, traghetti) e avvisi; aggiornamenti delle corse | 60 s; aggiornamenti ogni 300 s |
| `raccolta-continua` | BusOne (ripubblica dati ANM, Napoli) | posizioni dei bus, filobus e tram ANM, GTFS-Realtime; uso personale non commerciale dichiarato | ogni 60 s |
| `raccolta-continua` | HSL; BusOne per ANM | orari programmati GTFS di Helsinki e Napoli (per Napoli quello di BusOne, i cui trip_id coincidono con le posizioni) | 1 volta al giorno |
| `raccolta-continua` | Open-Meteo | meteo corrente e previsioni orarie su 10 punti | ogni ora |
| `trenitalia-andamento` | ViaggiaTreno | andamento fermata per fermata (orari previsti e reali, ritardi, soppressioni, cause) di tutti i treni visti nel giorno | ogni sera 23:50 (ora di Roma, inverno) |

URL principali:

- https://romamobilita.it/sites/default/files/rome_rtgtfs_service_alerts_feed.pb
- https://romamobilita.it/sites/default/files/rome_rtgtfs_trip_updates_feed.pb
- https://romamobilita.it/sites/default/files/rome_rtgtfs_vehicle_positions_feed.pb
- https://romamobilita.it/sites/default/files/rome_static_gtfs.zip
- http://travel.mob.cotralspa.it:7777/GTFS/GTFS_COTRAL.zip
- http://www.viaggiatreno.it/infomobilita/resteasy/viaggiatreno/ (partenze, arrivi, andamentoTreno)
- https://realtime.hsl.fi/realtime/{vehicle-positions,service-alerts,trip-updates}/v2/hsl (dal 13/12/2026)
- https://infopalvelut.storage.hsldev.com/gtfs/hsl.zip (dal 13/12/2026)
- https://proxy.busone.app/anm/gtfs-rt/vehicle-positions.pb e https://proxy.busone.app/anm/gtfs.zip (dal 13/12/2026)

## Dove finiscono i dati

- Release `raw-AAAA-MM-GG` (data UTC): archivi orari `rt_*.tar.gz.enc`, tabelloni
  `vt_tabelloni_*.tar.gz.enc`, elenchi treni `vt_treni_*.csv.enc`, andamenti
  `vt_andamento_*.tar.gz.enc`, con i rispettivi manifest cifrati.
- Release `static-gtfs`: `rsm_static_gtfs_AAAAMMGG.zip.enc`, `cotral_static_gtfs_AAAAMMGG.zip.enc`.
- Release `raw-AAAA-MM-GG`: archivi di contesto `ctx_*.tar.gz.enc` (una versione per
  ogni cambiamento del contenuto di ciascuna fonte).
- Release `contesto`: archivio completo giornaliero `rsm_wp_AAAAMMGG.jsonl.gz.enc`.
- Release `static-gtfs`: anche `cotral_ferro_static_gtfs_AAAAMMGG.zip.enc`.
- Release `static-gtfs`: dal 13/12/2026 anche `hsl_static_gtfs_AAAAMMGG.zip.enc` e `anm_busone_static_gtfs_AAAAMMGG.zip.enc`.
- Negli archivi `rt_*`: dal 13/12/2026 anche le cartelle `hsl_*` e `anm_vehicle_positions`.
- Cartella `manifests/`: manifest in chiaro (istanti, esiti HTTP, dimensioni, impronte SHA-256).

## Messa in funzione

1. Crea su GitHub un repository **pubblico** e carica il contenuto di questa cartella,
   compresa la cartella nascosta `.github`. Pubblico perché Actions è gratuito senza
   limite di minuti solo sui repository pubblici; i dati restano illeggibili perché cifrati.
2. Settings → Actions → General → Workflow permissions → **Read and write permissions** → Save.
3. Settings → Secrets and variables → Actions → New repository secret:
   nome `ARCHIVE_KEY`, valore una frase lunga che scegli tu (almeno 20 caratteri).
   **Conservala**: senza di essa gli archivi non sono più leggibili.
4. Scheda Actions: abilita i workflow; lancia a mano `rsm-realtime` con durata `3`,
   poi `gtfs-statici` e `trenitalia-tabelloni`.
5. Controlla che le esecuzioni siano verdi e che in Releases compaiano `raw-<data>` e `static-gtfs`.

## Decifrare e verificare

    openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 -pass pass:LA_TUA_CHIAVE -in FILE.enc -out FILE
    python collector/verify_archive.py cartella_con_i_file_decifrati

Su Windows `openssl` è incluso in Git for Windows (Git Bash).

## Simulazione E5 (tesi)

Dal 14/12/2026 il workflow `simulazione-e5` esegue in cloud la simulazione E5 della tesi.
Il simulatore viene diviso in fette parallele; codice e istruzioni sono in `simulazione/`.
I dati in ingresso sono cifrati nel ramo `dati-cloud`. I risultati sono cifrati nella release `e5-risultati`.

## Limiti noti

- GitHub può ritardare o saltare avvii pianificati; tra due sessioni orarie restano
  alcuni minuti senza campioni. I manifest rendono visibili le lacune.
- ViaggiaTreno non è un servizio documentato: può cambiare formato o limitare le richieste.
  L'andamento di un treno è disponibile solo nel giorno di circolazione.
- Con l'ora legale (da fine marzo) l'orario del workflow serale va anticipato di un'ora.
- Non raccolti in tempo reale, da ricostruire a posteriori: meteo osservato
  (Open-Meteo archive), scioperi (ricerca avanzata dell'Osservatorio MIT: l'RSS non
  è raggiungibile da GitHub), calendari delle partite, bollettini della Protezione Civile.
- Le aziende avvertono che i dati servono all'informazione in tempo reale e non
  descrivono in modo esaustivo il servizio erogato: è un limite da dichiarare nella tesi.

## Test

    python -m unittest discover -s tests -v     # 10 test, nessuna rete esterna
