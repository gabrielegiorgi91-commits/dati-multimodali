#!/usr/bin/env python3
"""Riepiloghi per il workflow prova-fonti: solo strutture e conteggi."""
from __future__ import annotations

import csv
import glob
import io
import json
import os
import sys
import tarfile
import time
import zipfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import contesto_collect as ctx  # noqa: E402
import rsm_collect  # noqa: E402


def contesto(d):
    tar = glob.glob(os.path.join(d, "ctx_*.tar.gz"))[0]
    with tarfile.open(tar) as t:
        for m in t.getmembers():
            data = t.extractfile(m).read()
            src = m.name.split("/")[0]
            if src == "meteo_previsioni":
                continue
            if m.name.endswith(".json"):
                j = json.loads(data)
                print(f"{src}: {len(j)} elementi; piu' recente modificato "
                      f"{j[0].get('modified') if j else '-'}")
            else:
                text = ctx.normalize("html" if m.name.endswith(".html") else "rss", data)
                print(f"{src}: {len(data)} byte, testo normalizzato {len(text)} byte")
    # meteo: numero di punti restituiti
    for m in tarfile.open(tar).getmembers():
        if m.name.startswith("meteo_previsioni/"):
            j = json.loads(tarfile.open(tar).extractfile(m).read())
            pts = j if isinstance(j, list) else [j]
            print(f"meteo: {len(pts)} punti; variabili correnti {sorted(pts[0].get('current', {}))}")


def gtfs(path):
    with zipfile.ZipFile(path) as z:
        print("file:", sorted(z.namelist()))
        routes = list(csv.DictReader(io.TextIOWrapper(z.open("routes.txt"), "utf-8-sig")))
        for r in routes:
            print("  linea:", r.get("route_id"), r.get("route_short_name"), r.get("route_long_name"),
                  "tipo", r.get("route_type"))
        for name in ("calendar.txt", "calendar_dates.txt"):
            if name in z.namelist():
                rows = list(csv.DictReader(io.TextIOWrapper(z.open(name), "utf-8-sig")))
                keys = [k for k in ("start_date", "end_date", "date") if rows and k in rows[0]]
                for k in keys:
                    vals = sorted(r[k] for r in rows)
                    print(f"  {name} {k}: {vals[0]} .. {vals[-1]} ({len(rows)} righe)")
        trips = sum(1 for _ in z.open("trips.txt")) - 1
        print("  corse:", trips)


def busone():
    url, hdr, _ = rsm_collect.feed_spec(rsm_collect.COTRAL_FEEDS["cotral_vehicle_positions"])
    for i in range(3):
        st, data, err, _ = rsm_collect.fetch(url, 25, hdr)
        ts, n = rsm_collect.summarize_feed(data) if data else (None, None)
        age = int(time.time() - ts) if ts else None
        print(f"lettura {i + 1}: http={st} errore={err or '-'} byte={len(data)} "
              f"entita={n} eta_header_s={age}")
        time.sleep(30)


if __name__ == "__main__":
    if sys.argv[1] == "--gtfs":
        gtfs(sys.argv[2])
    elif sys.argv[1] == "--busone":
        busone()
    else:
        contesto(sys.argv[1])
