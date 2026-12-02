#!/usr/bin/env python3
"""
Raccolta continua in un'unica esecuzione lunga di GitHub Actions.

Motivazione (verificata il 02/12/2026): gli avvii pianificati (cron) di GitHub
sono risultati inaffidabili su questo repository: in 22 ore sono partite 2
esecuzioni su circa 70 previste. Questo script raccoglie in modo continuo per
alcune ore e, alla fine, il workflow avvia da solo l'esecuzione successiva
(catena di workflow_dispatch), senza dipendere dal cron.

In ogni blocco orario:
  - flussi GTFS-Realtime RSM ogni 60 s (thread principale);
  - tabelloni Trenitalia ai minuti 12 e 42 (thread secondario);
  - al termine del blocco: verifica, cifratura, pubblicazione, manifest.
Una volta al giorno, quando servono:
  - dopo le 03:00 UTC: GTFS statici RSM e Cotral;
  - dopo le 22:45 UTC: andamento dei treni visti nel giorno.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rsm_collect          # noqa: E402
import viaggiatreno_collect as vt  # noqa: E402

REPO = os.environ.get("GITHUB_REPOSITORY", "")
HERE = os.path.dirname(os.path.abspath(__file__))


def log(msg):
    print(f"[{datetime.now(timezone.utc).isoformat(timespec='seconds')}] {msg}", flush=True)


def sh(args, check=False):
    r = subprocess.run(args, capture_output=True, text=True)
    if r.stdout.strip():
        print(r.stdout.strip(), flush=True)
    if r.returncode != 0:
        print(r.stderr.strip(), flush=True)
        if check:
            raise RuntimeError(f"comando fallito: {' '.join(args)}")
    return r


def today_tag():
    return "raw-" + datetime.now(timezone.utc).strftime("%Y-%m-%d")


def release_assets(tag):
    r = subprocess.run(["gh", "api", f"repos/{REPO}/releases/tags/{tag}",
                        "--jq", "[.assets[].name]"], capture_output=True, text=True)
    if r.returncode != 0:
        return []
    try:
        return json.loads(r.stdout)
    except ValueError:
        return []


def publish(tag, files, manifests):
    files = [f for f in files if os.path.exists(f)]
    if files:
        sh(["bash", os.path.join(HERE, "publish.sh"), tag, *files])
    manifests = [m for m in manifests if os.path.exists(m)]
    if manifests:
        sh(["bash", os.path.join(HERE, "commit_manifests.sh"), *manifests])


def boards_thread(outdir, stop_at, done_slots):
    """Tabelloni ai minuti 12 e 42 di ogni ora, fino a stop_at."""
    while datetime.now(timezone.utc) < stop_at:
        now = datetime.now(timezone.utc)
        slot = (now.strftime("%Y%m%d%H"), 12 if now.minute < 42 else 42)
        if now.minute in (12, 13, 14, 42, 43, 44) and slot not in done_slots:
            done_slots.add(slot)
            try:
                vt.run_boards(outdir, timeout=30)
            except Exception as e:  # non deve interrompere la raccolta RSM
                log(f"tabelloni: errore {type(e).__name__}: {e}")
        time.sleep(20)


def daily_static():
    day = datetime.now(timezone.utc).strftime("%Y%m%d")
    if datetime.now(timezone.utc).hour < 3:
        return
    if any(n.startswith(f"rsm_static_gtfs_{day}") for n in release_assets("static-gtfs")):
        return
    log("GTFS statici del giorno")
    d = "out_static"
    shutil.rmtree(d, ignore_errors=True)
    sh([sys.executable, os.path.join(HERE, "fetch_static.py"), "--outdir", d])
    publish("static-gtfs", sorted(glob.glob(f"{d}/*_static_gtfs_*")), [])


def daily_trains():
    now = datetime.now(timezone.utc)
    if (now.hour, now.minute) < (22, 45):
        return
    tag = today_tag()
    names = release_assets(tag)
    if any(n.startswith("vt_andamento_") for n in names):
        return
    log("andamento dei treni del giorno")
    k = "keys"
    shutil.rmtree(k, ignore_errors=True)
    os.makedirs(k)
    sh(["gh", "release", "download", tag, "-R", REPO, "--pattern", "vt_treni_*.csv.enc", "--dir", k])
    for f in glob.glob(f"{k}/*.enc"):
        sh(["openssl", "enc", "-d", "-aes-256-cbc", "-pbkdf2", "-iter", "200000",
            "-pass", "env:ARCHIVE_KEY", "-in", f, "-out", f[:-4]])
    d = "out_trains"
    shutil.rmtree(d, ignore_errors=True)
    tar, man, n, ok = vt.run_trains([f"{k}/vt_treni_*.csv"], d, timeout=30)
    log(f"andamenti: {ok}/{n}")
    publish(tag, [tar, man], [man])


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("--hours", type=float, default=5.5)
    p.add_argument("--block-min", type=float, default=55)
    a = p.parse_args(argv)
    if not os.environ.get("ARCHIVE_KEY"):
        log("ARCHIVE_KEY mancante: interrompo")
        return 2
    end = datetime.now(timezone.utc) + timedelta(hours=a.hours)
    done_slots = set()
    block = 0
    while datetime.now(timezone.utc) < end - timedelta(minutes=3):
        block += 1
        outdir = f"out_{block:02d}"
        shutil.rmtree(outdir, ignore_errors=True)
        os.makedirs(outdir)
        dur = min(a.block_min * 60, (end - datetime.now(timezone.utc)).total_seconds() - 120)
        if dur < 60:
            break
        stop_at = datetime.now(timezone.utc) + timedelta(seconds=dur)
        tb = threading.Thread(target=boards_thread, args=(outdir, stop_at, done_slots), daemon=True)
        tb.start()
        log(f"blocco {block}: raccolta RSM per {dur/60:.1f} min")
        tar, man, rows = rsm_collect.run(rsm_collect.DEFAULT_FEEDS, outdir, dur, 60, 30)
        tb.join(timeout=120)
        ok = sum(1 for r in rows if not r["error"])
        log(f"blocco {block}: RSM {ok}/{len(rows)} richieste riuscite")
        sh([sys.executable, os.path.join(HERE, "verify_archive.py"), outdir])
        files = sorted(glob.glob(f"{outdir}/rt_*") + glob.glob(f"{outdir}/vt_*"))
        manifests = sorted(glob.glob(f"{outdir}/rt_*.csv") + glob.glob(f"{outdir}/vt_tabelloni_*.csv"))
        publish(today_tag(), files, manifests)
        for task in (daily_static, daily_trains):
            try:
                task()
            except Exception as e:
                log(f"{task.__name__}: errore {type(e).__name__}: {e}")
    log("fine dell'esecuzione")
    return 0


if __name__ == "__main__":
    sys.exit(main())
