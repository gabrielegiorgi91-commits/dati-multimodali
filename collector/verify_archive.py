#!/usr/bin/env python3
"""
Verifica di integrita' di una o piu' coppie archivio/manifest prodotte da
rsm_collect.py. Controlla che:
  1. ogni riga del manifest con stored=1 abbia il file corrispondente nell'archivio;
  2. l'impronta SHA-256 del file coincida con quella del manifest;
  3. l'archivio non contenga file non dichiarati nel manifest.
Riporta inoltre, per feed: richieste, successi, errori, snapshot distinti,
massimo intervallo tra due richieste riuscite (lacune di raccolta).

Uso:  python verify_archive.py DIR_O_FILE [...]
Codice di uscita 0 se tutto coerente, 1 altrimenti.
"""
from __future__ import annotations

import csv
import glob
import hashlib
import os
import sys
import tarfile
from collections import defaultdict
from datetime import datetime


def verify_pair(tar_path: str, csv_path: str) -> tuple[bool, dict]:
    with open(csv_path, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    members = {}
    with tarfile.open(tar_path, "r:gz") as tar:
        for m in tar.getmembers():
            data = tar.extractfile(m).read()
            members[m.name] = hashlib.sha256(data).hexdigest()
    problems = []
    declared = set()
    stats = defaultdict(lambda: {"requests": 0, "ok": 0, "errors": 0, "stored": 0,
                                 "ok_times": []})
    for r in rows:
        s = stats[r.get("feed") or r.get("source")]
        s["requests"] += 1
        if r["error"]:
            s["errors"] += 1
        else:
            s["ok"] += 1
            s["ok_times"].append(datetime.fromisoformat(r["fetch_utc"]))
        if r["stored"] == "1":
            s["stored"] += 1
            declared.add(r["member"])
            got = members.get(r["member"])
            if got is None:
                problems.append(f"manca nell'archivio: {r['member']}")
            elif got != r["sha256"]:
                problems.append(f"impronta diversa: {r['member']}")
    for name in members:
        if name not in declared:
            problems.append(f"file non dichiarato nel manifest: {name}")
    summary = {}
    for feed, s in stats.items():
        times = sorted(s.pop("ok_times"))
        gaps = [(b - a).total_seconds() for a, b in zip(times, times[1:])]
        s["max_gap_s"] = max(gaps) if gaps else None
        summary[feed] = s
    return (not problems), {"problems": problems, "feeds": summary}


def find_pairs(paths):
    pairs = []
    for p in paths:
        cands = (glob.glob(os.path.join(p, "**", "rt_*.tar.gz"), recursive=True)
                 + glob.glob(os.path.join(p, "**", "ctx_*.tar.gz"), recursive=True)) \
            if os.path.isdir(p) else [p]
        for t in sorted(cands):
            c = t[:-len(".tar.gz")] + ".csv"
            pairs.append((t, c))
    return pairs


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        print(__doc__)
        return 1
    all_ok = True
    for t, c in find_pairs(argv):
        if not os.path.exists(c):
            print(f"[ERRORE] manifest mancante per {t}")
            all_ok = False
            continue
        ok, rep = verify_pair(t, c)
        all_ok &= ok
        print(f"{'[OK]' if ok else '[ERRORE]'} {os.path.basename(t)}")
        for feed, s in rep["feeds"].items():
            print(f"    {feed:18s} richieste={s['requests']} ok={s['ok']} "
                  f"errori={s['errors']} salvati={s['stored']} "
                  f"lacuna_max_s={s['max_gap_s']}")
        for msg in rep["problems"]:
            print(f"    - {msg}")
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
