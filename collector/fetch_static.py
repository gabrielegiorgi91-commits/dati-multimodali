#!/usr/bin/env python3
"""
Scarica una copia giornaliera dei GTFS statici e ne registra l'impronta.
Serve ad allineare i trip_id dei flussi realtime con la versione della rete
programmata in vigore quel giorno (i trip_id cambiano tra versioni).

Fonti (URL verificati il 01/12/2026):
  rsm     Roma Servizi per la Mobilita': operatori Atac, Troiani, SAP, BIS, TUSCIA
  cotral  Cotral, bus (link pubblicato su cotralspa.it/open-data, verificato
          il 02/12/2026)
  cotral_ferro  Cotral, ferrovie Metromare e Roma-Civita Castellana-Viterbo
          (stessa pagina Open Data, verificato il 02/12/2026)
  hsl     Helsinki, HSL (aggiunto il 13/12/2026)
  anm_busone  Napoli, ANM via BusOne (aggiunto il 13/12/2026)

Uso:  python fetch_static.py --outdir out [--source rsm --source cotral]
Produce: <fonte>_static_gtfs_<YYYYMMDD>.zip e .sha256 ; codice di uscita 1 se
una fonte fallisce o se mancano i file GTFS obbligatori.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import sys
import urllib.request
import zipfile
from datetime import datetime, timezone

SOURCES = {
    "rsm": "https://romamobilita.it/sites/default/files/rome_static_gtfs.zip",
    "cotral": "http://travel.mob.cotralspa.it:7777/GTFS/GTFS_COTRAL.zip",
    "cotral_ferro": "http://travel.mob.cotralspa.it:7777/GTFS/GTFS_FERRO.zip",
    # Helsinki, HSL, CC BY 4.0 (indirizzo del catalogo dev.hsl.fi, che reindirizza qui)
    "hsl": "https://infopalvelut.storage.hsldev.com/gtfs/hsl.zip",
    # Napoli, ANM, orario ripubblicato da BusOne: deve essere quello di BusOne perche'
    # i trip_id delle posizioni coincidano (verificato il 13/12/2026: 100%)
    "anm_busone": ("https://proxy.busone.app/anm/gtfs.zip", {
        "X-BusOne-Client": "tesi-master-disd-sapienza (github.com/gabrielegiorgi91-commits/dati-multimodali)",
        "X-BusOne-Use": "personal"}),
}
USER_AGENT = "tesi-master-disd-sapienza/1.0 (archivio di ricerca, 1 download al giorno)"
REQUIRED = {"agency.txt", "stops.txt", "routes.txt", "trips.txt", "stop_times.txt"}


def download(name: str, spec, outdir: str, day: str) -> bool:
    url, extra = (spec if isinstance(spec, tuple) else (spec, {}))
    try:
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **extra})
        with urllib.request.urlopen(req, timeout=180) as r:
            data = r.read()
    except Exception as e:
        print(f"[ERRORE] {name}: {type(e).__name__}: {e}")
        return False
    path = os.path.join(outdir, f"{name}_static_gtfs_{day}.zip")
    with open(path, "wb") as f:
        f.write(data)
    try:
        with zipfile.ZipFile(path) as z:
            names = {n.split("/")[-1] for n in z.namelist()}
    except zipfile.BadZipFile:
        print(f"[ERRORE] {name}: il file scaricato non e' uno ZIP valido")
        return False
    digest = hashlib.sha256(data).hexdigest()
    with open(path[:-4] + ".sha256", "w") as f:
        f.write(f"{digest}  {os.path.basename(path)}\n")
    missing = REQUIRED - names
    print(f"[{'OK' if not missing else 'ATTENZIONE'}] {name}: {len(data)} byte, "
          f"sha256={digest[:16]}..., file GTFS={len(names)}"
          + (f", mancanti={sorted(missing)}" if missing else ""))
    return not missing


def main(argv=None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--outdir", default="out")
    p.add_argument("--source", action="append", choices=sorted(SOURCES))
    a = p.parse_args(argv)
    os.makedirs(a.outdir, exist_ok=True)
    day = datetime.now(timezone.utc).strftime("%Y%m%d")
    results = [download(s, SOURCES[s], a.outdir, day) for s in (a.source or sorted(SOURCES))]
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
