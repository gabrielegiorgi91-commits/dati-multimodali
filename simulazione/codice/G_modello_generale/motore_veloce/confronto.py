#!/usr/bin/env python3
"""The fast engine against the engine of the thesis on all the zones of a day: every label, in the cloud.

For every zone of departure of the slice and every situation, both engines search from the zone at `--hour`, and for
every stop of the zones the arrival and the path (runs, boarding and alighting positions, walks) are compared.
Situations: the network without interruptions at 90 minutes and at 3 hours, and every chosen case of the catalogue
(catalogo.py: --include, --sample, --lines, --together, with the same meaning and the same draws) at 3 hours.

--slice k/K takes the zones k, k+K, k+2K...   --zones N takes only the first N of them (a short trial).
Output: confronto.csv (one row per situation and zone), differenze.jsonl (the first differences of every search, if any),
corsa.json (totals and times). The times of the two engines are taken in the same process, one after the other."""
from __future__ import annotations

import argparse
import csv
import json
import multiprocessing as mp
import os
import random
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import numpy as np

import generale as G
import veloce as V
from catalogo import KINDS, catalogue, line_case, ready

CTX = None
SHOWN = 3                      # differences written per search


def one(i):
    """One zone of departure in the situation of CTX."""
    net, network, R, rt, t, horizon = CTX
    seeds = net.zones[i]['stops']
    c = time.perf_counter()
    old = rt.route_from_seeds(seeds[0], t, net.dest, {s: G.Label(s, t) for s in seeds})
    told, c = time.perf_counter() - c, time.perf_counter()
    best, lab, P = V.search(R, [R.index[s] for s in seeds], t, horizon, G.BOARDINGS, G.BUFFER, net.rail_change)
    tnew = time.perf_counter() - c
    reached = arrivals = paths = 0
    shown = []
    for d in net.dest:
        k, o = R.index[d], old[d]
        a = -1 if best[k] == V.INF else int(best[k])
        b = -1 if o is None else int(o.when)
        reached += b >= 0
        if a == b and a < 0:
            continue
        mine = [(1, network.trips[x].trip_id, y, z) if kind == V.RIDE else (2, R.ids[x], R.ids[s], w) for kind, s, w, x, y, z in V.legs(P, int(lab[k]))] if a >= 0 else None
        his = [(1, g['trip_id'], g['board_pos'], g['alight_pos']) if g['type'] == 'ride' else (2, g['from'], g['to'], g['arrival']) for g in G.legs(o)] if b >= 0 else None
        if a != b:
            arrivals += 1
        elif mine != his:
            paths += 1
        else:
            continue
        if len(shown) < SHOWN:
            shown.append(dict(zona=i, fermata=d, arrivo_attuale=b, arrivo_nuovo=a, percorso_attuale=his, percorso_nuovo=mine))
    return dict(zona=i, fermate=len(net.dest), raggiunte=reached, arrivi_diversi=arrivals, percorsi_diversi=paths,
                secondi_attuale=round(told, 4), secondi_nuovo=round(tnew, 5), etichette=len(P) - 1), shown


def compare(net, network, t, horizon, zones, workers):
    global CTX
    c = time.time()
    R = V.Rete(network, net.anchors)
    build = time.time() - c
    CTX = (net, network, R, G.router(network, net.anchors, net.rail_change, horizon=horizon), t, horizon)
    if workers > 1 and 'fork' in mp.get_all_start_methods():
        with mp.get_context('fork').Pool(workers) as pool:          # after CTX: the children find it ready
            out = pool.map(one, zones, chunksize=4)
    else:
        out = [one(i) for i in zones]
    return out, build


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--date', required=True)
    ap.add_argument('--hour', type=float, default=8)
    ap.add_argument('--minutes', type=float, default=120)
    ap.add_argument('--radius', type=int, default=400)
    ap.add_argument('--rail-change', type=int, default=300)
    ap.add_argument('--station-profile', choices=('veloce', 'centrale', 'lento'), default='centrale')
    ap.add_argument('--sample', default='', help='kind=number,...')
    ap.add_argument('--include', nargs='*', default=[])
    ap.add_argument('--together', nargs='*', default=[])
    ap.add_argument('--lines', nargs='*', default=[])
    ap.add_argument('--slice', default='0/1')
    ap.add_argument('--zones', type=int, default=0)
    ap.add_argument('--seed', type=int, default=17)
    ap.add_argument('--workers', type=int, default=os.cpu_count())
    ap.add_argument('--out', type=Path, required=True)
    a = ap.parse_args(argv)
    a.out.mkdir(parents=True, exist_ok=True)
    t, t1, clock = int(a.hour * 3600), int(a.hour * 3600) + int(a.minutes * 60), time.time()
    net = G.Net.load(a.date, radius=a.radius, rail_change=a.rail_change, profile=a.station_profile)
    load = time.time() - clock
    # the cases, chosen as catalogo.py does
    every, rnd = catalogue(net, t, t1, a.seed), random.Random(a.seed)
    want = {k: int(v) for k, v in (x.split('=') for x in a.sample.split(',') if x)}
    if set(want) - set(KINDS) or set(a.include) - {c['id'] for c in every}:
        ap.error('unknown kind or case id')
    cases = [c for c in every if c['id'] in a.include]
    for k in KINDS:
        pool = [c for c in every if c['tipo'] == k and c['id'] not in a.include]
        cases += rnd.sample(pool, min(want.get(k, 0), len(pool)))
    lines = [line_case(net, r, t, t1) for r in a.lines]
    cases += lines
    by = {c['id']: c for c in (*every, *lines)}
    for x in a.together:
        ids = x.split('++')
        if len(ids) < 2 or len(set(ids)) < len(ids) or set(ids) - set(by):
            ap.error(f'--together {x}: at least two different case ids of this catalogue')
        parts = [by[i] for i in ids]
        cases.append(dict(id='insieme|' + x, tipo='insieme', nome=' + '.join(c['nome'] for c in parts), inizio=t, fine=t1,
                          fermate=sorted({s for c in parts for s in c['fermate']}), parti=parts))
    k, K = map(int, a.slice.split('/'))
    zones = list(range(net.Z))[k::K]
    if a.zones:
        zones = zones[:a.zones]
    # the first call compiles the search, before the children are made
    clock = time.time()
    R0 = V.Rete(net.base, net.anchors)
    V.search(R0, [R0.index[net.zones[zones[0]]['stops'][0]]], t, 60)
    first = time.time() - clock
    todo = [('senza guasti, 90 minuti', 'base', net.base, G.HORIZON, 0), ('senza guasti, 3 ore', 'base', net.base, G.AFTER, 0)]
    for c in cases:
        cut, hits = net.apply(ready(c))
        todo.append((c['id'], c['tipo'], cut, G.AFTER, len(hits)))
    rep = dict(giorno=a.date, partenza=t, minuti=a.minutes, raggio_m=a.radius, cambio_treni_s=a.rail_change, profilo_stazioni=a.station_profile, seme=a.seed,
               fetta=a.slice, zone=net.Z, zone_di_partenza=len(zones), fermate=len(net.dest), corse=len(net.trips), compilato=V.COMPILED, processi=a.workers,
               secondi_rete=round(load, 1), secondi_prima_chiamata=round(first, 1), situazioni=[])
    clock = time.time()
    with open(a.out / 'confronto.csv', 'w', newline='', encoding='utf-8') as f, open(a.out / 'differenze.jsonl', 'w', encoding='utf-8') as g:
        w = None
        for name, kind, network, horizon, hit in todo:
            c = time.time()
            out, build = compare(net, network, t, horizon, zones, a.workers)
            rows = [r for r, _ in out]
            for r, shown in out:
                row = dict(situazione=name, tipo=kind, orizzonte=horizon, **r)
                if w is None:
                    w = csv.DictWriter(f, list(row))
                    w.writeheader()
                w.writerow(row)
                g.writelines(json.dumps(dict(situazione=name, orizzonte=horizon, **x), ensure_ascii=False) + '\n' for x in shown)
            f.flush()
            tot = lambda key: sum(r[key] for r in rows)
            rep['situazioni'].append(dict(situazione=name, tipo=kind, orizzonte=horizon, corse_colpite=hit, ricerche=len(rows), confronti=tot('fermate'), raggiunte=tot('raggiunte'),
                                          arrivi_diversi=tot('arrivi_diversi'), percorsi_diversi=tot('percorsi_diversi'), secondi_attuale=round(tot('secondi_attuale'), 1),
                                          secondi_nuovo=round(tot('secondi_nuovo'), 2), secondi_vettori=round(build, 2), secondi_di_orologio=round(time.time() - c, 1)))
    S = rep['situazioni']
    rep.update(ricerche=sum(s['ricerche'] for s in S), confronti=sum(s['confronti'] for s in S), arrivi_diversi=sum(s['arrivi_diversi'] for s in S),
               percorsi_diversi=sum(s['percorsi_diversi'] for s in S), secondi_attuale=round(sum(s['secondi_attuale'] for s in S), 1),
               secondi_nuovo=round(sum(s['secondi_nuovo'] for s in S), 1), secondi_confronto=round(time.time() - clock, 1))
    (a.out / 'corsa.json').write_text(json.dumps(rep, ensure_ascii=False, indent=1), encoding='utf-8')
    print(json.dumps({k: v for k, v in rep.items() if k != 'situazioni'}, ensure_ascii=False))
    for s in S:
        print(json.dumps(s, ensure_ascii=False))


if __name__ == '__main__':
    main()
