#!/usr/bin/env python3
"""
Raccoglitore dei dati Trenitalia (FL1-FL8, Leonardo Express, regionali e
nazionali) per le stazioni dell'area romana, tramite il servizio ViaggiaTreno.

ViaggiaTreno non e' un servizio documentato ne' rilasciato con licenza aperta:
per questo gli archivi prodotti vanno cifrati prima della pubblicazione
(si veda il workflow) e usati solo a fini di ricerca.

Formati verificati il 01/12/2026 dal browser dello studente:
  autocompletaStazione/ROMA                -> righe "NOME|CODICE"
  partenze/<COD>/<data JS>  e  arrivi/...  -> lista JSON dei treni del tabellone
                                              (finestra di circa un'ora)
  andamentoTreno/<codOrigine>/<numero>/<mezzanotte ms> -> JSON con l'array
        "fermate" (programmata, arrivo_teorico, arrivoReale, partenzaReale,
        ritardoArrivo, ritardoPartenza, actualFermataType) e i campi
        provvedimento, tipoTreno, anormalita, provvedimenti, motivoRitardoPrevalente.
  <data JS> e' Date.toString() senza la parte tra parentesi,
  es. "Tue Dec 01 2026 10:18:46 GMT+0100".

Modalita':
  boards  scarica partenze e arrivi di tutte le stazioni configurate e produce
          l'elenco dei treni visti (vt_treni_<istante>.csv)
  trains  scarica l'andamento completo dei treni elencati nei CSV indicati,
          limitandosi al giorno di circolazione richiesto (di norma oggi)
"""
from __future__ import annotations

import argparse
import csv
import glob
import gzip
import hashlib
import io
import json
import os
import sys
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
    ROME = ZoneInfo("Europe/Rome")
except Exception:  # pragma: no cover
    ROME = timezone.utc

BASE = "http://www.viaggiatreno.it/infomobilita/resteasy/viaggiatreno/"
USER_AGENT = "tesi-master-disd-sapienza/1.0 (archivio di ricerca)"

# Codici verificati con autocompletaStazione/ROMA e andamentoTreno il 01/12/2026
STAZIONI_VERIFICATE = {
    "ROMA TERMINI": "S08409", "ROMA AURELIA": "S08025", "ROMA BALDUINA": "S08327",
    "ROMA CASILINA": "S08674", "ROMA MONTE MARIO": "S08322",
    "ROMA NOMENTANA LL": "S08236", "ROMA NOMENTANA LM": "S08232",
    "ROMA OSTIENSE": "S08406", "ROMA PIGNETO": "S08033", "ROMA PRENESTINA": "S08500",
    "ROMA S.FILIPPO NERI": "S08325", "ROMA S.PIETRO": "S08323",
    "ROMA TIBURTINA": "S08217", "ROMA TRASTEVERE": "S08405",
    "ROMA TUSCOLANA": "S08408", "ROMA ANAGNINA": "S08050",
    "FIUMICINO AEROPORTO": "S08411", "PARCO LEONARDO": "S08412",
}
# Stazioni aggiuntive risolte a runtime per nome esatto (quelle non trovate
# vengono registrate nel manifest e saltate, senza interrompere la raccolta)
STAZIONI_DA_RISOLVERE = ["CIAMPINO", "PONTE GALERIA", "MURATELLA", "MAGLIANA",
                         "VILLA BONELLI", "TORRICOLA", "CAPANNELLE", "SETTEBAGNI",
                         "FIDENE", "NUOVO SALARIO", "VAL D'ALA", "LUNGHEZZA",
                         "SALONE", "TOR SAPIENZA", "LA STORTA", "OLGIATA",
                         "CESANO DI ROMA", "TOR DI QUINTO", "VIGNA CLARA"]

MANIFEST = ["fetch_utc", "kind", "key", "url", "http_status", "error", "bytes",
            "sha256", "n_items", "member", "elapsed_ms"]
TRAIN_FIELDS = ["codOrigine", "numeroTreno", "dataPartenzaTreno",
                "categoriaDescrizione", "codiceCliente", "visto_in", "visto_utc"]


def js_date(dt: datetime) -> str:
    """Rappresentazione di Date.toString() di JavaScript (senza nome del fuso)."""
    return dt.strftime("%a %b %d %Y %H:%M:%S") + " GMT" + dt.strftime("%z")


def fetch(url: str, timeout: float, retries: int = 2):
    last = ""
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        t0 = time.monotonic()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, r.read(), "", int((time.monotonic() - t0) * 1000)
        except urllib.error.HTTPError as e:
            last = f"HTTPError {e.code}"
            status = e.code
            if e.code < 500:
                return status, b"", last, int((time.monotonic() - t0) * 1000)
        except Exception as e:
            last, status = f"{type(e).__name__}: {e}", None
        time.sleep(1.5 * (attempt + 1))
    return status, b"", last, 0


class Store:
    def __init__(self, outdir, prefix, stamp):
        os.makedirs(outdir, exist_ok=True)
        self.tar_path = os.path.join(outdir, f"{prefix}_{stamp}.tar.gz")
        self.csv_path = os.path.join(outdir, f"{prefix}_{stamp}.csv")
        self.tar = tarfile.open(self.tar_path, "w:gz")
        self.f = open(self.csv_path, "w", newline="", encoding="utf-8")
        self.w = csv.DictWriter(self.f, fieldnames=MANIFEST)
        self.w.writeheader()

    def add(self, kind, key, url, when, status, data, error, elapsed, n_items=""):
        row = dict(fetch_utc=when.isoformat(timespec="seconds"), kind=kind, key=key,
                   url=url, http_status="" if status is None else status, error=error,
                   bytes=len(data), sha256="", n_items=n_items, member="",
                   elapsed_ms=elapsed)
        if data and not error:
            row["sha256"] = hashlib.sha256(data).hexdigest()
            member = f"{kind}/{key}/{when.strftime('%Y%m%dT%H%M%SZ')}.json"
            info = tarfile.TarInfo(member)
            info.size = len(data)
            info.mtime = int(when.timestamp())
            self.tar.addfile(info, io.BytesIO(data))
            row["member"] = member
        self.w.writerow(row)
        self.f.flush()
        return row

    def close(self):
        self.tar.close()
        self.f.close()


def resolve_stations(timeout, store: Store) -> dict:
    stations = dict(STAZIONI_VERIFICATE)
    for name in STAZIONI_DA_RISOLVERE:
        url = BASE + "autocompletaStazione/" + urllib.parse.quote(name)
        when = datetime.now(timezone.utc)
        status, data, err, el = fetch(url, timeout)
        found = ""
        if data and not err:
            for line in data.decode("utf-8", "replace").splitlines():
                if "|" in line:
                    n, c = line.rsplit("|", 1)
                    if n.strip().upper() == name.upper():
                        found = c.strip()
        store.add("risoluzione", name.replace(" ", "_").replace("'", ""), url, when,
                  status, data, err if found or err else "nome non trovato", el,
                  n_items=found)
        if found:
            stations[name] = found
    return stations


def run_boards(outdir, timeout, pause_s=0.3, resolve=True, base=None):
    global BASE
    if base:
        BASE = base
    now_utc = datetime.now(timezone.utc)
    stamp = now_utc.strftime("%Y%m%dT%H%M%SZ")
    store = Store(outdir, "vt_tabelloni", stamp)
    stations = resolve_stations(timeout, store) if resolve else dict(STAZIONI_VERIFICATE)
    seen = {}
    try:
        for name, code in stations.items():
            for ep in ("partenze", "arrivi"):
                when = datetime.now(timezone.utc)
                url = BASE + f"{ep}/{code}/" + urllib.parse.quote(js_date(when.astimezone(ROME)))
                status, data, err, el = fetch(url, timeout)
                n = ""
                if data and not err:
                    try:
                        items = json.loads(data)
                        n = len(items)
                        for it in items:
                            k = (it.get("codOrigine"), it.get("numeroTreno"),
                                 it.get("dataPartenzaTreno"))
                            if all(k) and k not in seen:
                                seen[k] = {"codOrigine": k[0], "numeroTreno": k[1],
                                           "dataPartenzaTreno": k[2],
                                           "categoriaDescrizione": (it.get("categoriaDescrizione") or "").strip(),
                                           "codiceCliente": it.get("codiceCliente"),
                                           "visto_in": code,
                                           "visto_utc": when.isoformat(timespec="seconds")}
                    except ValueError:
                        err = "JSON non valido"
                store.add(ep, code, url, when, status, data, err, el, n_items=n)
                time.sleep(pause_s)
    finally:
        store.close()
    treni_path = os.path.join(outdir, f"vt_treni_{stamp}.csv")
    with open(treni_path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=TRAIN_FIELDS)
        w.writeheader()
        w.writerows(seen.values())
    return store.tar_path, store.csv_path, treni_path, len(seen)


def rome_midnight_ms(day: datetime) -> int:
    d = day.astimezone(ROME)
    mid = datetime(d.year, d.month, d.day, tzinfo=ROME)
    return int(mid.timestamp() * 1000)


def circulation_days(now: datetime) -> set:
    """Giorno di circolazione accettato quando --day-ms non e' indicato: oggi
    secondo l'ora di Roma. ViaggiaTreno serve l'andamento di un treno solo fino
    alla mezzanotte di Roma del suo giorno: dopo risponde 204 senza contenuto
    (verificato sui manifest dal 5 al 15/12/2026: 99% di risposte prima della
    mezzanotte, 3% dopo). Accettare anche "ieri", come dal 5/12, non serviva:
    la raccolta va fatta prima della mezzanotte (vedi continuo.py)."""
    return {rome_midnight_ms(now)}


def run_trains(keys_globs, outdir, timeout, day_ms=None, pause_s=0.25, base=None, now=None,
               deadline=None):
    """deadline: istante (UTC) oltre il quale non si fanno altre richieste; i treni
    rimasti sono registrati nel manifest con errore "oltre la scadenza"."""
    global BASE
    if base:
        BASE = base
    days = {day_ms} if day_ms else circulation_days(now or datetime.now(timezone.utc))
    keys = {}
    for pattern in keys_globs:
        for path in glob.glob(pattern):
            with open(path, newline="", encoding="utf-8") as f:
                for r in csv.DictReader(f):
                    d = int(r["dataPartenzaTreno"])
                    if d in days:
                        keys[(r["codOrigine"], r["numeroTreno"], d)] = r
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    store = Store(outdir, "vt_andamento", stamp)
    ok = 0
    try:
        for (orig, num, day) in sorted(keys):
            when = datetime.now(timezone.utc)
            url = BASE + f"andamentoTreno/{orig}/{num}/{day}"
            if deadline is not None and when >= deadline:
                store.add("andamento", f"{orig}_{num}", url, when, "", b"", "oltre la scadenza", 0, n_items="")
                continue
            status, data, err, el = fetch(url, timeout)
            n = ""
            if data and not err:
                try:
                    n = len(json.loads(data).get("fermate") or [])
                    ok += 1
                except (ValueError, AttributeError):
                    err = "JSON non valido"
            store.add("andamento", f"{orig}_{num}", url, when, status, data, err, el, n_items=n)
            time.sleep(pause_s)
    finally:
        store.close()
    return store.tar_path, store.csv_path, len(keys), ok


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("mode", choices=["boards", "trains"])
    p.add_argument("--outdir", default="out")
    p.add_argument("--timeout-s", type=float, default=30)
    p.add_argument("--keys", nargs="*", default=[], help="CSV vt_treni_* (modalita' trains)")
    p.add_argument("--day-ms", type=int, default=None)
    a = p.parse_args(argv)
    if a.mode == "boards":
        tar, man, treni, n = run_boards(a.outdir, a.timeout_s)
        print(f"{tar}\n{man}\n{treni}\nTreni distinti visti: {n}")
        return 0 if n > 0 else 2
    tar, man, n, ok = run_trains(a.keys, a.outdir, a.timeout_s, a.day_ms)
    print(f"{tar}\n{man}\nTreni richiesti: {n}, andamenti scaricati: {ok}")
    return 0 if (n == 0 or ok > 0) else 2


if __name__ == "__main__":
    sys.exit(main())
