#!/usr/bin/env python3
"""
Raccoglitore dei flussi GTFS-Realtime di Roma Servizi per la Mobilita' (RSM).

Scopo scientifico: costruire uno storico verificabile di avvisi di servizio,
aggiornamenti delle corse e posizioni dei veicoli, che per Roma non risulta
disponibile pubblicamente. I file .pb vengono conservati GREZZI (byte per byte)
per garantire la riproducibilita': ogni elaborazione successiva parte da qui.

Solo libreria standard di Python (>= 3.9): nessuna dipendenza da installare.

Uso tipico (una sessione di 54 minuti, un campione ogni 60 secondi):
    python rsm_collect.py --duration-min 54 --interval-s 60 --outdir out

Prodotti in --outdir:
    rt_<YYYYMMDDTHHMMSSZ>.tar.gz   snapshot grezzi, uno per feed e istante
    rt_<YYYYMMDDTHHMMSSZ>.csv      manifest: una riga per ogni tentativo
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import os
import sys
import tarfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

DEFAULT_FEEDS = {
    "service_alerts": "https://romamobilita.it/sites/default/files/rome_rtgtfs_service_alerts_feed.pb",
    "trip_updates": "https://romamobilita.it/sites/default/files/rome_rtgtfs_trip_updates_feed.pb",
    "vehicle_positions": "https://romamobilita.it/sites/default/files/rome_rtgtfs_vehicle_positions_feed.pb",
}

# Cotral non pubblica un flusso GTFS-Realtime ufficiale (verificato il
# 02/12/2026: la pagina Open Data di Cotral offre solo i GTFS statici).
# BusOne ripubblica le posizioni GPS dei bus Cotral nel formato standard; e'
# gratuito per uso personale/non commerciale e chiede ai client automatici di
# identificarsi con le intestazioni seguenti. Si raccolgono SOLO le posizioni
# (dato misurato), non i trip update (orari stimati da un modello di BusOne).
# Uso autorizzato dall'utente il 02/12/2026.
BUSONE_HEADERS = {
    "X-BusOne-Client": "tesi-master-disd-sapienza (github.com/gabrielegiorgi91-commits/dati-multimodali)",
    "X-BusOne-Use": "personal",
}
COTRAL_FEEDS = {
    "cotral_vehicle_positions": ("https://proxy.busone.app/cotral/gtfs-rt/vehicle-positions.pb",
                                 BUSONE_HEADERS),
}
# Altre citta' per verificare che il metodo si trasferisca (scelta con criteri
# scritti, 13/12/2026; vedi docs/altre_citta/CRITERI.md nel progetto della tesi).
# Helsinki: flussi ufficiali di HSL (Helsingin seudun liikenne), licenza CC BY 4.0
# (attribuzione: "Helsingin seudun liikenne HSL"). Posizioni e avvisi ogni 60 s;
# aggiornamenti delle corse ogni 300 s (circa 760 kB per istantanea).
HELSINKI_FEEDS = {
    "hsl_vehicle_positions": "https://realtime.hsl.fi/realtime/vehicle-positions/v2/hsl",
    "hsl_service_alerts": "https://realtime.hsl.fi/realtime/service-alerts/v2/hsl",
    "hsl_trip_updates": ("https://realtime.hsl.fi/realtime/trip-updates/v2/hsl", {}, 300),
}
# Napoli: ANM non pubblica un flusso GTFS-Realtime ufficiale; BusOne ne
# ripubblica le posizioni (come per Cotral). Solo posizioni, non i trip update.
# Uso autorizzato dall'utente il 13/12/2026.
NAPOLI_FEEDS = {
    "anm_vehicle_positions": ("https://proxy.busone.app/anm/gtfs-rt/vehicle-positions.pb",
                              BUSONE_HEADERS),
}
ALL_FEEDS = {**DEFAULT_FEEDS, **COTRAL_FEEDS, **HELSINKI_FEEDS, **NAPOLI_FEEDS}

USER_AGENT = "tesi-master-disd-sapienza/1.0 (archivio di ricerca, polling 60s)"

MANIFEST_FIELDS = [
    "fetch_utc",          # istante della richiesta (ISO 8601, UTC)
    "feed",               # nome logico del feed
    "url",
    "http_status",        # codice HTTP, oppure vuoto se errore di rete
    "error",              # descrizione dell'errore, vuota se successo
    "bytes",              # dimensione del contenuto scaricato
    "sha256",             # impronta del contenuto
    "feed_header_ts",     # FeedHeader.timestamp (POSIX), se leggibile
    "entity_count",       # numero di FeedEntity (campo 2) nel messaggio
    "stored",             # 1 se salvato nell'archivio, 0 se duplicato o errore
    "member",             # percorso del file dentro l'archivio
    "last_modified",      # intestazione HTTP Last-Modified
    "elapsed_ms",         # durata della richiesta
]


# ---------------------------------------------------------------------------
# Lettura minima del formato wire di Protocol Buffers.
# Serve solo per estrarre FeedHeader.timestamp e contare le entita', senza
# dipendere dalla libreria protobuf. La decodifica completa avverra' in fase
# di analisi con gtfs-realtime-bindings.
# ---------------------------------------------------------------------------
class ProtobufError(ValueError):
    pass


def read_varint(buf: bytes, pos: int) -> tuple[int, int]:
    """Legge un varint a partire da pos; restituisce (valore, nuova posizione)."""
    result = 0
    shift = 0
    while True:
        if pos >= len(buf):
            raise ProtobufError("varint troncato")
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not b & 0x80:
            return result, pos
        shift += 7
        if shift > 63:
            raise ProtobufError("varint troppo lungo")


def iter_fields(buf: bytes):
    """Itera i campi di primo livello: (numero campo, tipo wire, valore)."""
    pos = 0
    n = len(buf)
    while pos < n:
        key, pos = read_varint(buf, pos)
        field_no, wire_type = key >> 3, key & 0x07
        if wire_type == 0:            # varint
            value, pos = read_varint(buf, pos)
        elif wire_type == 1:          # 64 bit
            if pos + 8 > n:
                raise ProtobufError("campo 64 bit troncato")
            value, pos = buf[pos:pos + 8], pos + 8
        elif wire_type == 2:          # length-delimited
            length, pos = read_varint(buf, pos)
            if pos + length > n:
                raise ProtobufError("campo length-delimited troncato")
            value, pos = buf[pos:pos + length], pos + length
        elif wire_type == 5:          # 32 bit
            if pos + 4 > n:
                raise ProtobufError("campo 32 bit troncato")
            value, pos = buf[pos:pos + 4], pos + 4
        else:
            raise ProtobufError(f"tipo wire non supportato: {wire_type}")
        yield field_no, wire_type, value


def summarize_feed(buf: bytes) -> tuple[int | None, int | None]:
    """FeedMessage: campo 1 = header, campo 2 = entity (ripetuto).
    FeedHeader: campo 3 = timestamp (uint64).
    Restituisce (header_timestamp, numero_entita'); (None, None) se illeggibile."""
    try:
        header_ts = None
        entities = 0
        for field_no, wire_type, value in iter_fields(buf):
            if field_no == 1 and wire_type == 2:
                for f2, w2, v2 in iter_fields(value):
                    if f2 == 3 and w2 == 0:
                        header_ts = v2
            elif field_no == 2 and wire_type == 2:
                entities += 1
        return header_ts, entities
    except ProtobufError:
        return None, None


# ---------------------------------------------------------------------------
# Scaricamento e archiviazione
# ---------------------------------------------------------------------------
def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def stamp(dt: datetime) -> str:
    return dt.strftime("%Y%m%dT%H%M%SZ")


def feed_spec(spec) -> tuple[str, dict, float | None]:
    """Un feed e' un URL, oppure (URL, intestazioni aggiuntive), oppure
    (URL, intestazioni, periodo in secondi). Senza periodo: a ogni ciclo."""
    if isinstance(spec, (tuple, list)):
        return spec[0], dict(spec[1]), (float(spec[2]) if len(spec) > 2 else None)
    return spec, {}, None


def fetch(url: str, timeout: float, headers: dict | None = None) -> tuple[int | None, bytes, str, str]:
    """Restituisce (status, contenuto, errore, last_modified)."""
    h = {"User-Agent": USER_AGENT}
    h.update(headers or {})
    req = urllib.request.Request(url, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = resp.read()
            return resp.status, data, "", resp.headers.get("Last-Modified", "") or ""
    except urllib.error.HTTPError as e:
        return e.code, b"", f"HTTPError {e.code}", ""
    except Exception as e:  # rete, timeout, DNS: registrato, non fatale
        return None, b"", f"{type(e).__name__}: {e}", ""


class Archive:
    """Archivio tar.gz in scrittura progressiva con manifest CSV."""

    def __init__(self, outdir: str, session_stamp: str):
        os.makedirs(outdir, exist_ok=True)
        self.tar_path = os.path.join(outdir, f"rt_{session_stamp}.tar.gz")
        self.csv_path = os.path.join(outdir, f"rt_{session_stamp}.csv")
        self._tar = tarfile.open(self.tar_path, "w:gz")
        self._csv_f = open(self.csv_path, "w", newline="", encoding="utf-8")
        self._csv = csv.DictWriter(self._csv_f, fieldnames=MANIFEST_FIELDS)
        self._csv.writeheader()
        self._last_hash: dict[str, str] = {}

    def add(self, feed: str, url: str, when: datetime, status, data: bytes,
            error: str, last_modified: str, elapsed_ms: int) -> dict:
        row = {k: "" for k in MANIFEST_FIELDS}
        row.update(fetch_utc=when.isoformat(timespec="seconds"), feed=feed, url=url,
                   http_status="" if status is None else status, error=error,
                   bytes=len(data), last_modified=last_modified, elapsed_ms=elapsed_ms,
                   stored=0)
        if data and not error:
            digest = hashlib.sha256(data).hexdigest()
            header_ts, n_ent = summarize_feed(data)
            row.update(sha256=digest,
                       feed_header_ts="" if header_ts is None else header_ts,
                       entity_count="" if n_ent is None else n_ent)
            if self._last_hash.get(feed) != digest:     # salva solo se cambiato
                member = f"{feed}/{stamp(when)}_{digest[:12]}.pb"
                info = tarfile.TarInfo(name=member)
                info.size = len(data)
                info.mtime = int(when.timestamp())
                self._tar.addfile(info, io.BytesIO(data))
                self._last_hash[feed] = digest
                row.update(stored=1, member=member)
        self._csv.writerow(row)
        self._csv_f.flush()
        return row

    def close(self):
        self._tar.close()
        self._csv_f.close()


def run(feeds: dict, outdir: str, duration_s: float, interval_s: float,
        timeout_s: float, log=print) -> tuple[str, str, list[dict]]:
    start = utc_now()
    archive = Archive(outdir, stamp(start))
    rows: list[dict] = []
    deadline = time.monotonic() + duration_s
    cycle = 0
    due: dict[str, float] = {}          # prossimo istante utile per i feed con periodo proprio
    try:
        while True:
            t0 = time.monotonic()
            for feed, spec in feeds.items():
                url, headers, period = feed_spec(spec)
                if period is not None:
                    if t0 < due.get(feed, 0.0):
                        continue
                    due[feed] = t0 + period - min(1.0, 0.1 * period)   # tolleranza sul ritmo dei cicli
                when = utc_now()
                t_req = time.monotonic()
                status, data, error, lm = fetch(url, timeout_s, headers)
                elapsed = int((time.monotonic() - t_req) * 1000)
                rows.append(archive.add(feed, url, when, status, data, error, lm, elapsed))
            cycle += 1
            stored = sum(int(r["stored"]) for r in rows)
            log(f"[{utc_now().isoformat(timespec='seconds')}] ciclo {cycle}: "
                f"{stored} snapshot salvati, {sum(1 for r in rows if r['error'])} errori")
            next_t = t0 + interval_s
            if next_t >= deadline:
                break
            time.sleep(max(0.0, next_t - time.monotonic()))
    finally:
        archive.close()
    return archive.tar_path, archive.csv_path, rows


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--outdir", default="out")
    p.add_argument("--duration-min", type=float, default=54.0)
    p.add_argument("--interval-s", type=float, default=60.0)
    p.add_argument("--timeout-s", type=float, default=30.0)
    p.add_argument("--feed", action="append", metavar="NOME=URL",
                   help="sostituisce i feed predefiniti (ripetibile)")
    a = p.parse_args(argv)
    feeds = DEFAULT_FEEDS
    if a.feed:
        feeds = dict(item.split("=", 1) for item in a.feed)
    tar_path, csv_path, rows = run(feeds, a.outdir, a.duration_min * 60,
                                   a.interval_s, a.timeout_s)
    ok = sum(1 for r in rows if not r["error"])
    print(f"Archivio: {tar_path}\nManifest: {csv_path}\n"
          f"Richieste riuscite: {ok}/{len(rows)}")
    # codice di uscita non nullo solo se TUTTE le richieste sono fallite
    return 0 if ok > 0 else 2


if __name__ == "__main__":
    sys.exit(main())
