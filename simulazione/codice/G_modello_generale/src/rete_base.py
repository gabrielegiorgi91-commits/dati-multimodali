#!/usr/bin/env python3
"""Step 1 of the general model: how connected the zones of Rome are when everything runs.

For every zone and departure time, the earliest arrival at every other zone (generale.Net). No
interruption here. --radius is the longest walk of a change, in metres along the streets: the walks are
measured up to 800 m (osm_walks.py, pairs within 800 m in a straight line), so larger values are refused.

Output, one folder per (day, radius):
  rete.json       size of the network and summary for each departure
  zone.csv        one row per zone and departure: zones reached, median minutes, zones within 30 and 60 min
  arrivi.npz      arrival times, one matrix per departure (-1 = not reached within 90 minutes)
Zones weigh the same: these are connections between places, not passengers.
"""
from __future__ import annotations

import argparse
import json
import multiprocessing as mp
import os
import time
from collections import Counter
from pathlib import Path

import numpy as np
import pandas as pd

from generale import BOARDINGS, HORIZON, Net, WIDTH, feed

NET = None


def _row(x):
    return NET.origin(*x)


def matrix(net, t, workers=1):
    """Rows of the matrix without interruptions, in parallel where the system can fork (the cloud)."""
    global NET
    NET = net
    todo = [(i, t) for i in range(net.Z)]
    if workers > 1 and 'fork' in mp.get_all_start_methods():
        with mp.get_context('fork').Pool(workers) as pool:
            return pool.map(_row, todo, chunksize=8)
    return [_row(x) for x in todo]


def summary(net, arr, t):
    """(summary of the departure, table of the zones); the zone itself is never counted."""
    m = np.where(arr >= 0, (arr - t) / 60.0, np.nan)
    np.fill_diagonal(m, np.nan)
    n = net.Z - 1
    med = lambda v: round(float(np.median(v)), 2) if len(v) else None
    rows = []
    for i, z in enumerate(net.zones):
        out, into = m[i][~np.isnan(m[i])], m[:, i][~np.isnan(m[:, i])]
        rows.append(dict(zona=i, nome=z['name'], lat=z['lat'], lon=z['lon'], fermate=len(z['stops']), passaggi=z['calls'],
                         partenza=t, raggiunte=len(out), raggiunta_da=len(into), minuti_mediana=med(out),
                         entro_30=int((out <= 30).sum()), entro_60=int((out <= 60).sum())))
    ok = m[~np.isnan(m)]
    return dict(partenza=t, coppie=net.Z * n, collegate=len(ok), quota=round(len(ok) / (net.Z * n), 4),
                minuti_mediana=med(ok), entro_30=round(float((ok <= 30).sum()) / (net.Z * n), 4),
                entro_60=round(float((ok <= 60).sum()) / (net.Z * n), 4),
                zone_isolate=sum(r['raggiunte'] == 0 for r in rows)), rows


def size(net):
    modes = Counter((feed(t.route_id), t.mode) for t in net.trips)
    lines = Counter((f, m) for f, m, _ in {(feed(t.route_id), t.mode, t.route_id) for t in net.trips})
    return dict(corse={f'{f}/{m}': n for (f, m), n in sorted(modes.items())},
                linee={f'{f}/{m}': n for (f, m), n in sorted(lines.items())},
                corse_totali=len(net.trips), fermate_nelle_zone=len(net.dest), zone=net.Z, cammini=getattr(net, 'kept', None))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--date', required=True)
    ap.add_argument('--radius', type=int, default=400)
    ap.add_argument('--rail-change', type=int, default=300, help='seconds to change from a train to another (assumption)')
    ap.add_argument('--station-profile', choices=('veloce', 'centrale', 'lento'), default='centrale', help='times inside the stations (B3_percorsi)')
    ap.add_argument('--hours', type=float, nargs='+', default=[8.0])
    ap.add_argument('--workers', type=int, default=os.cpu_count())
    ap.add_argument('--out', type=Path, required=True)
    a = ap.parse_args(argv)
    if not 0 < a.radius <= 800:
        ap.error('--radius: the walks are measured up to 800 m')
    a.out.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    net = Net.load(a.date, radius=a.radius, rail_change=a.rail_change, profile=a.station_profile)
    rep = dict(giorno=a.date, raggio_m=a.radius, cambio_treni_s=a.rail_change, profilo_stazioni=a.station_profile, larghezza_zona_m=WIDTH, orizzonte_s=HORIZON, salite_massime=BOARDINGS,
               rete=size(net), secondi_rete=round(time.time() - t0, 1), partenze=[])
    tables, arrays = [], {}
    for h in a.hours:
        t, t0 = int(h * 3600), time.time()
        arr = np.stack([r[0] for r in matrix(net, t, a.workers)])
        s, rows = summary(net, arr, t)
        rep['partenze'].append(dict(s, secondi=round(time.time() - t0, 1)))
        tables += rows
        arrays[f't{t}'] = arr
    pd.DataFrame(tables).to_csv(a.out / 'zone.csv', index=False)
    np.savez_compressed(a.out / 'arrivi.npz', **arrays)
    (a.out / 'rete.json').write_text(json.dumps(rep, ensure_ascii=False, indent=1), encoding='utf-8')
    print(json.dumps(rep, ensure_ascii=False))


if __name__ == '__main__':
    main()
