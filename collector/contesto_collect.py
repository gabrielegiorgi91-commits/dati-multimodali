#!/usr/bin/env python3
"""
Raccolta delle informazioni di CONTESTO che possono spiegare le perturbazioni
del trasporto pubblico a Roma (eventi, cortei, cantieri, scioperi, meteo,
guasti sulla rete ferroviaria).

Principio: si archiviano subito le informazioni EFFIMERE, cioe' quelle che le
fonti sovrascrivono o cancellano (avvisi in corso, stato delle linee, previsioni
meteo come erano note in quel momento). Cio' che e' ricostruibile a posteriori
(meteo osservato, calendari delle partite, bollettini della Protezione Civile)
non viene interrogato qui ma e' registrato nell'inventario dei dataset.

Fonti (verificate il 02/12/2026 dal browser dell'utente, salvo dove indicato):
  rsm_infomobilita  Roma Servizi per la Mobilita', API WordPress, tipo
                    "infomobilita" (deviazioni in corso e in agenda;
                    2298 elementi dal 25/08/2025)
  rsm_comunicati    idem, tipo "comunicato" (cortei, scioperi, eventi)
  rsm_alert         idem, tipo "alert"
  rsm_primo_piano   idem, tipo "primo-piano" (cantieri, chiusure)
  vt_infomobilita   ViaggiaTreno/RFI, avvisi di circolazione nazionali con
                    ora di inizio evento e aggiornamenti
  (mit_scioperi     RSS MIT degli scioperi: escluso, irraggiungibile da GitHub)
  cotral_treni      Cotral, stato in tempo reale di Metromare e Roma-Viterbo
                    (pagina pubblica "Treni in tempo reale")
  cotral_modifiche  Cotral, elenco delle modifiche al servizio
  meteo_previsioni  Open-Meteo, condizioni correnti e previsioni orarie su
                    10 punti dell'area servita (verificato dal workflow
                    prova-fonti: 10 punti restituiti)

Inoltre harvest_wp() scarica una volta al giorno l'archivio COMPLETO dei tipi
WordPress di RSM, con paginazione: fornisce la storia degli avvisi anche per
il periodo precedente all'avvio della raccolta.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import html.parser
import io
import json
import os
import re
import sys
import tarfile
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

USER_AGENT = ("tesi-master-disd-sapienza/1.0 (archivio di ricerca non commerciale; "
              "https://github.com/gabrielegiorgi91-commits/dati-multimodali)")

RSM_WP = "https://romamobilita.it/wp-json/wp/v2"
WP_FIELDS = "id,date,date_gmt,modified,modified_gmt,link,title,content,categories,class_list"

# Punti meteo: nome -> (lat, lon). Coprono centro, periferie e i capolinea
# della rete regionale (Cotral, FL), dove il meteo puo' differire da Roma.
METEO_POINTS = {
    "roma_centro": (41.9028, 12.4964),
    "roma_nord": (41.9950, 12.4800),
    "roma_est": (41.8530, 12.6040),
    "roma_sud_eur": (41.8320, 12.4680),
    "ostia": (41.7320, 12.2780),
    "fiumicino_aeroporto": (41.8000, 12.2390),
    "castelli_frascati": (41.8080, 12.6800),
    "tivoli": (41.9630, 12.7980),
    "viterbo": (42.4170, 12.1050),
    "civitavecchia": (42.0930, 11.7960),
}
METEO_CURRENT = ("temperature_2m,precipitation,rain,showers,snowfall,weather_code,"
                 "cloud_cover,wind_speed_10m,wind_gusts_10m,visibility")
METEO_HOURLY = ("temperature_2m,precipitation_probability,precipitation,rain,showers,"
                "snowfall,weather_code,wind_speed_10m,wind_gusts_10m,visibility")


def meteo_url(points=METEO_POINTS) -> str:
    lat = ",".join(f"{v[0]:.4f}" for v in points.values())
    lon = ",".join(f"{v[1]:.4f}" for v in points.values())
    return ("https://api.open-meteo.com/v1/forecast?"
            f"latitude={lat}&longitude={lon}&current={METEO_CURRENT}"
            f"&hourly={METEO_HOURLY}&past_days=1&forecast_days=2&timezone=UTC")


def wp_recent(kind: str, n: int = 30) -> str:
    return f"{RSM_WP}/{kind}?per_page={n}&orderby=modified&order=desc&_fields={WP_FIELDS}"


# User-Agent breve per ViaggiaTreno: lo stesso dei tabelloni, che dai server
# di GitHub funziona; con l'User-Agent esteso la richiesta riceveva 403
# (workflow prova-fonti, 02/12/2026).
VT_HEADERS = {"User-Agent": "tesi-master-disd-sapienza/1.0 (archivio di ricerca)"}

# nome -> (url, periodo in secondi, tipo di normalizzazione, estensione
#          [, intestazioni aggiuntive])
SOURCES = {
    "rsm_infomobilita": (wp_recent("infomobilita"), 300, "raw", "json"),
    "rsm_comunicati": (wp_recent("comunicato", 20), 1800, "raw", "json"),
    "rsm_alert": (wp_recent("alert", 20), 1800, "raw", "json"),
    "rsm_primo_piano": (wp_recent("primo-piano", 20), 1800, "raw", "json"),
    "vt_infomobilita": ("http://www.viaggiatreno.it/infomobilita/resteasy/viaggiatreno/"
                        "infomobilitaRSS/false", 300, "html", "html", VT_HEADERS),
    # mit_scioperi: RSS https://scioperi.mit.gov.it/mit2/public/scioperi/rss
    # funziona dal browser in Italia ma va in timeout dai server di GitHub
    # (prova-fonti, 02/12/2026, sia http sia https). Non e' raccolto qui: gli
    # scioperi si ricostruiscono a posteriori con la ricerca avanzata del MIT;
    # quelli che toccano Roma compaiono anche negli avvisi RSM.
    "cotral_treni": ("https://cotralspa.it/treni-in-tempo-reale/", 300, "html", "html"),
    "cotral_modifiche": ("https://cotralspa.it/modifiche-al-servizio/", 900, "html", "html"),
    "meteo_previsioni": (meteo_url(), 3600, "raw", "json"),
}

MANIFEST_FIELDS = ["fetch_utc", "source", "url", "http_status", "error", "bytes",
                   "sha256", "content_hash", "stored", "member", "elapsed_ms"]


# ---------------------------------------------------------------------------
# Normalizzazione: l'impronta che decide se salvare si calcola sul CONTENUTO
# informativo, non sui byte. Le pagine HTML cambiano a ogni richiesta per
# token, script e orari di generazione: senza normalizzazione si salverebbe
# tutto, anche quando l'avviso e' identico.
class _TextExtractor(html.parser.HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "head", "template"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self._skip += 1

    def handle_endtag(self, tag):
        if tag in self.SKIP and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip and data.strip():
            self.parts.append(" ".join(data.split()))


def html_text(data: bytes) -> str:
    p = _TextExtractor()
    p.feed(data.decode("utf-8", errors="replace"))
    p.close()
    return "\n".join(p.parts)


def normalize(kind: str, data: bytes) -> bytes:
    if kind == "html":
        return html_text(data).encode("utf-8")
    if kind == "rss":
        # la data di generazione del canale cambia a ogni richiesta:
        # si considera solo la parte dagli elementi <item> in poi
        i = data.find(b"<item")
        return data[i:] if i >= 0 else data
    return data


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def stamp(dt: datetime) -> str:
    return dt.strftime("%Y%m%dT%H%M%SZ")


def fetch(url: str, timeout: float, headers: dict | None = None):
    """Restituisce (status, contenuto, errore, intestazioni)."""
    h = {"User-Agent": USER_AGENT}
    h.update(headers or {})
    req = urllib.request.Request(url, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = resp.read()
            if resp.headers.get("Content-Encoding") == "gzip":
                data = gzip.decompress(data)
            return resp.status, data, "", dict(resp.headers)
    except urllib.error.HTTPError as e:
        return e.code, b"", f"HTTPError {e.code}", {}
    except Exception as e:  # rete, timeout, DNS: registrato, non fatale
        return None, b"", f"{type(e).__name__}: {e}", {}


class CtxArchive:
    def __init__(self, outdir: str, session_stamp: str):
        os.makedirs(outdir, exist_ok=True)
        self.tar_path = os.path.join(outdir, f"ctx_{session_stamp}.tar.gz")
        self.csv_path = os.path.join(outdir, f"ctx_{session_stamp}.csv")
        self._tar = tarfile.open(self.tar_path, "w:gz")
        self._f = open(self.csv_path, "w", newline="", encoding="utf-8")
        self._w = csv.DictWriter(self._f, fieldnames=MANIFEST_FIELDS)
        self._w.writeheader()
        self._last: dict[str, str] = {}
        self._lock = threading.Lock()

    def add(self, source, url, when, status, data, error, elapsed_ms, kind, ext):
        row = {k: "" for k in MANIFEST_FIELDS}
        row.update(fetch_utc=when.isoformat(timespec="seconds"), source=source, url=url,
                   http_status="" if status is None else status, error=error,
                   bytes=len(data), elapsed_ms=elapsed_ms, stored=0)
        if data and not error:
            ch = hashlib.sha256(normalize(kind, data)).hexdigest()
            row.update(sha256=hashlib.sha256(data).hexdigest(), content_hash=ch)
            with self._lock:
                if self._last.get(source) != ch:
                    member = f"{source}/{stamp(when)}_{ch[:12]}.{ext}"
                    info = tarfile.TarInfo(name=member)
                    info.size = len(data)
                    info.mtime = int(when.timestamp())
                    self._tar.addfile(info, io.BytesIO(data))
                    self._last[source] = ch
                    row.update(stored=1, member=member)
        with self._lock:
            self._w.writerow(row)
            self._f.flush()
        return row

    def close(self):
        self._tar.close()
        self._f.close()


def run(outdir: str, duration_s: float, sources: dict = SOURCES, timeout_s: float = 30,
        tick_s: float = 10, log=print, stop_event: threading.Event | None = None):
    """Interroga ogni fonte con il proprio periodo per duration_s secondi.
    Ogni fonte e' interrogata subito all'avvio, poi a ogni periodo."""
    start = utc_now()
    arch = CtxArchive(outdir, stamp(start))
    rows: list[dict] = []
    next_due = {name: 0.0 for name in sources}
    deadline = time.monotonic() + duration_s
    try:
        while time.monotonic() < deadline and not (stop_event and stop_event.is_set()):
            for name, spec in sources.items():
                url, period, kind, ext = spec[:4]
                headers = spec[4] if len(spec) > 4 else None
                now_m = time.monotonic()
                if now_m < next_due[name]:
                    continue
                next_due[name] = now_m + period
                when = utc_now()
                status, data, err, _ = fetch(url, timeout_s, headers)
                ms = int((time.monotonic() - now_m) * 1000)
                rows.append(arch.add(name, url, when, status, data, err, ms, kind, ext))
            time.sleep(tick_s)
    finally:
        arch.close()
    ok = sum(1 for r in rows if not r["error"])
    st = sum(int(r["stored"]) for r in rows)
    log(f"contesto: {ok}/{len(rows)} richieste riuscite, {st} versioni salvate")
    return arch.tar_path, arch.csv_path, rows


# ---------------------------------------------------------------------------
# Archivio completo giornaliero delle pubblicazioni WordPress di RSM.
WP_TYPES = ["infomobilita", "comunicato", "alert", "primo-piano", "trasporti-e-mobilita"]


def harvest_wp(outpath: str, base: str = RSM_WP, types=WP_TYPES, per_page: int = 100,
               pause_s: float = 1.0, timeout_s: float = 60, log=print) -> dict:
    """Scrive un JSONL.gz con tutti gli elementi dei tipi indicati.
    Restituisce {tipo: (elementi scaricati, totale dichiarato dal server)}.
    Solleva RuntimeError se una pagina fallisce: un archivio parziale non deve
    sembrare completo."""
    report = {}
    with gzip.open(outpath, "wt", encoding="utf-8") as out:
        for t in types:
            page, n, total, pages = 1, 0, None, 1
            while page <= pages:
                url = (f"{base}/{t}?per_page={per_page}&page={page}&orderby=date"
                       f"&order=asc&_fields={WP_FIELDS}")
                status, data, err, hdr = fetch(url, timeout_s)
                if err or status != 200:
                    raise RuntimeError(f"{t} pagina {page}: {err or status}")
                hdr = {k.lower(): v for k, v in hdr.items()}
                total = int(hdr.get("x-wp-total", "0") or 0)
                pages = int(hdr.get("x-wp-totalpages", "1") or 1)
                for item in json.loads(data.decode("utf-8")):
                    item["_tipo"] = t
                    out.write(json.dumps(item, ensure_ascii=False) + "\n")
                    n += 1
                page += 1
                time.sleep(pause_s)
            report[t] = (n, total)
            log(f"archivio WordPress RSM, {t}: {n} elementi (dichiarati {total})")
    return report


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--outdir", default="out_ctx")
    p.add_argument("--duration-min", type=float, default=0.2,
                   help="durata; con il valore predefinito ogni fonte e' letta una volta")
    p.add_argument("--harvest", action="store_true", help="scarica l'archivio WordPress completo")
    p.add_argument("--only", action="append", choices=sorted(SOURCES), help="limita alle fonti indicate")
    p.add_argument("--timeout-s", type=float, default=30)
    a = p.parse_args(argv)
    if a.harvest:
        day = utc_now().strftime("%Y%m%d")
        os.makedirs(a.outdir, exist_ok=True)
        harvest_wp(os.path.join(a.outdir, f"rsm_wp_{day}.jsonl.gz"))
        return 0
    sources = {k: v for k, v in SOURCES.items() if not a.only or k in a.only}
    _, _, rows = run(a.outdir, a.duration_min * 60, sources, timeout_s=a.timeout_s)
    for r in rows:
        print(f"{r['source']:18s} http={r['http_status']!s:4s} byte={r['bytes']:>8} "
              f"errore={r['error'] or '-'}")
    return 0 if any(not r["error"] for r in rows) else 2


if __name__ == "__main__":
    sys.exit(main())
