#!/usr/bin/env python3
"""Step 2 of the general model: the catalogue of the possible interruptions of one day, one at a time.

What is interrupted (generale.py), from `--hour` for `--minutes`:
  stazione  every metro and railway station of the area           tratta  every section between two neighbouring stations
  strada    the street closed in every zone with buses or trams              of metro, tram and railways that touches the area
  corsa     a sample of train runs                                fermata a sample of bus and tram stops
  salto     a sample of single stops skipped by one run
Samples are uniform draws with a fixed seed among what runs in the time window. The traveller leaves at `--hour`.
A tram section served in one direction only has verso_unico = true.

--sample stazione=5,strada=10 draws that many cases of each kind (a trial) instead of the whole catalogue;
--include adds cases by id; --slice k/K takes one part of the catalogue, for K machines.
--together idA++idB closes the cases idA and idB at once (tipo 'insieme', id 'insieme|idA++idB'): what the sum of the two rows misses.
--lines adds whole lines not running (id 'linea|<route id>'), alone and for --together.
--stages computes one case after the other, each with all the processes, the zones with more trips hit first, and writes
in every row after how many seconds 50, 80, 90 and 100% of the answer was there (`tappe`).
--engine veloce searches with the fast engine (G_modello_generale/motore_veloce, it needs numba): the same numbers, sooner.
Output: casi.jsonl (what is interrupted), esiti.jsonl (Net.effect), zone.npz (counts per zone: `righe`), corsa.json."""
from __future__ import annotations

import argparse
import json
import multiprocessing as mp
import os
import random
import time
from pathlib import Path

import numpy as np

from generale import HORIZON, Net, feed, norm
from rete_base import matrix

KINDS = ('stazione', 'tratta', 'strada', 'corsa', 'fermata', 'salto')
TRAINS = (('urban', 'metro'), ('cotral_rail', 'rail'), ('trenitalia', 'rail'))
DRAWS = dict(corsa=150, fermata=150, salto=150)
ROWS = ['colpite_da', 'isolate_da', 'peggiorate_da', 'secondi_da', 'colpite_verso', 'isolate_verso', 'peggiorate_verso', 'secondi_verso',
        'danneggiate_brevi_da', 'danneggiate_brevi_verso']


def catalogue(net, t0, t1, seed=17, draws=DRAWS):
    """Every case, in a fixed order that does not depend on the machine."""
    S, inside, out = net.base.stops, lambda c: t0 <= c.arr < t1 or t0 <= c.dep < t1, []

    def add(kind, key, name, stops, **more):
        stops = sorted(stops)
        out.append(dict(id=f'{kind}|{key}', tipo=kind, nome=name, inizio=t0, fine=t1, fermate=stops,
                        lat=round(float(np.mean([S[s]['lat'] for s in stops])), 5), lon=round(float(np.mean([S[s]['lon'] for s in stops])), 5), **more))

    served = {c.stop for t in net.trips for c in t.stops if inside(c)}
    for fd, mode in TRAINS:
        _, shown, stops = net.places(fd, mode)
        for p in sorted(shown):
            if stops[p] & served & set(net.zone_of):
                add('stazione', f'{fd}|{mode}|{p}', shown[p], stops[p], gestore=fd, modo=mode)
    for fd, mode in (*TRAINS, ('urban', 'tram')):
        of, shown, _ = net.places(fd, mode)
        used = {(a.stop, b.stop) for t in net.trips if t.mode == mode and feed(t.route_id) == fd for a, b in zip(t.stops, t.stops[1:]) if a.dep < t1 and b.arr >= t0}
        for (a, b), pairs in sorted(net.elementary(fd, mode).items()):
            near = {s for p in pairs for s in p if of[norm(S[s]['name'])] in (a, b)}
            if pairs & used and near & set(net.zone_of):
                ways = {(of[norm(S[x]['name'])], of[norm(S[y]['name'])]) for x, y in pairs if x in near and y in near}
                add('tratta', f'{fd}|{mode}|{a}|{b}', f'{shown[a]} - {shown[b]}', near, gestore=fd, modo=mode, coppie=sorted(pairs), verso_unico=len(ways) < 2)
    road, last = {}, t0 + HORIZON
    runs, calls = [], []
    for t in net.trips:
        if t.mode in ('bus', 'tram'):
            for i, c in enumerate(t.stops):
                if c.stop in net.zone_of and inside(c):
                    road.setdefault(net.zone_of[c.stop], set()).add(c.stop)
                    if 0 < i < len(t.stops) - 1 and t0 <= c.dep < last:
                        calls.append((t.trip_id, c.stop))
        elif t.mode == 'rail' and sum(c.stop in net.zone_of and t0 <= c.dep < last for c in t.stops) >= 2:
            runs.append(t.trip_id)
    for z, stops in sorted(road.items()):
        k = net.zones[z]
        add('strada', f"{k['q']},{k['r']}", k['name'], {s for s in k['stops'] if s in stops}, zona=z)
    at, rnd = net.trip_index, random.Random(seed)
    pick = lambda kind, pool: sorted(rnd.sample(sorted(set(pool)), min(draws.get(kind, 0), len(set(pool)))))
    for k in pick('corsa', runs):
        t = net.trips[at[k]]
        add('corsa', k, f"{S[t.stops[0].stop]['name']} {t.stops[0].dep // 3600}:{t.stops[0].dep // 60 % 60:02} - {S[t.stops[-1].stop]['name']}",
            [c.stop for c in t.stops if c.stop in net.zone_of], gestore=feed(t.route_id), modo='rail', corsa=k, linea=t.route_id)
    for s in pick('fermata', [s for v in road.values() for s in v]):
        add('fermata', s, S[s]['name'], [s])
    for k, s in pick('salto', calls):
        t = net.trips[at[k]]
        add('salto', f'{k}|{s}', S[s]['name'], [s], gestore=feed(t.route_id), modo=t.mode, corsa=k, linea=t.route_id)
    if len({c['id'] for c in out}) != len(out):
        raise ValueError('repeated case id')
    return out


def ready(case):
    return {**case, 'fermate': set(case['fermate']), 'coppie': {tuple(p) for p in case.get('coppie', ())}}


def _case(x):
    case, t, check = x
    row, zones = NET.effect(ready(case), t, check=check)
    return {**row, 'tipo': case['tipo']}, zones


def line_case(net, route, t0, t1):
    """A whole line not running in the window."""
    stops = sorted({c.stop for x in net.trips if x.route_id == route for c in x.stops if (t0 <= c.arr < t1 or t0 <= c.dep < t1) and c.stop in net.zone_of})
    if not stops:
        raise ValueError(f'line {route}: no run in the window at the stops of the zones')
    S = net.base.stops
    return dict(id=f'linea|{route}', tipo='linea', nome=route, inizio=t0, fine=t1, fermate=stops, linea=route,
                lat=round(float(np.mean([S[s]['lat'] for s in stops])), 5), lon=round(float(np.mean([S[s]['lon'] for s in stops])), 5))


def run(net, cases, t, workers, check, out, stages=False):
    global NET
    NET = net
    todo, rows, zones = [(c, t, check) for c in cases], [], []
    with open(out / 'esiti.jsonl', 'w', encoding='utf-8') as f:
        def keep(results):
            for r, z in results:
                rows.append(r)
                zones.append(z)
                f.write(json.dumps(r, ensure_ascii=False) + '\n')
                f.flush()
        if stages:
            for c in cases:
                row, z = net.effect(ready(c), t, check=check, first=True, workers=workers)
                keep([({**row, 'tipo': c['tipo']}, z)])
        elif workers > 1 and 'fork' in mp.get_all_start_methods():
            with mp.get_context('fork').Pool(workers) as pool:
                keep(pool.imap_unordered(_case, todo))
        else:
            keep(map(_case, todo))
    np.savez_compressed(out / 'zone.npz', id=np.array([r['id'] for r in rows]), righe=np.array(ROWS), zone=np.array(zones, np.int32).reshape(-1, len(ROWS), net.Z))
    return rows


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
    ap.add_argument('--together', nargs='*', default=[], help='idA++idB: those cases closed at once')
    ap.add_argument('--lines', nargs='*', default=[], help='route ids: whole lines not running')
    ap.add_argument('--stages', action='store_true', help='one case at a time, most hit zones first, with the times of the answer')
    ap.add_argument('--slice', default='0/1')
    ap.add_argument('--seed', type=int, default=17)
    ap.add_argument('--check', type=int, default=0, help='zones not touched to recompute in each case')
    ap.add_argument('--workers', type=int, default=os.cpu_count())
    ap.add_argument('--list', action='store_true', help='only write the cases')
    ap.add_argument('--engine', choices=('attuale', 'veloce'), default='attuale')
    ap.add_argument('--out', type=Path, required=True)
    a = ap.parse_args(argv)
    a.out.mkdir(parents=True, exist_ok=True)
    t, clock = int(a.hour * 3600), time.time()
    cls = Net
    if a.engine == 'veloce':
        import sys
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'motore_veloce'))
        from generale_veloce import NetVeloce as cls
    net = cls.load(a.date, radius=a.radius, rail_change=a.rail_change, profile=a.station_profile)
    every = catalogue(net, t, t + int(a.minutes * 60), a.seed)
    count = lambda cs: {k: sum(c['tipo'] == k for c in cs) for k in KINDS}
    cases, rnd = every, random.Random(a.seed)
    if a.sample or a.include or a.together or a.lines:
        want = {k: int(v) for k, v in (x.split('=') for x in a.sample.split(',') if x)}
        if set(want) - set(KINDS) or set(a.include) - {c['id'] for c in every}:
            ap.error('unknown kind or case id')
        cases = [c for c in every if c['id'] in a.include]
        for k in KINDS:
            pool = [c for c in every if c['tipo'] == k and c['id'] not in a.include]
            cases += rnd.sample(pool, min(want.get(k, 0), len(pool)))
        lines = [line_case(net, r, t, t + int(a.minutes * 60)) for r in a.lines]
        cases += lines
        by = {c['id']: c for c in (*every, *lines)}
        for x in a.together:
            ids = x.split('++')
            if len(ids) < 2 or len(set(ids)) < len(ids) or set(ids) - set(by):
                ap.error(f'--together {x}: at least two different case ids of this catalogue')
            parts = [by[i] for i in ids]
            cases.append(dict(id='insieme|' + x, tipo='insieme', nome=' + '.join(c['nome'] for c in parts), inizio=t, fine=t + int(a.minutes * 60),
                              fermate=sorted({s for c in parts for s in c['fermate']}), lat=round(float(np.mean([c['lat'] for c in parts])), 5),
                              lon=round(float(np.mean([c['lon'] for c in parts])), 5), parti=parts))
    cases = sorted(cases, key=lambda c: c['id'])
    rnd.shuffle(cases)                                     # every slice gets a mix of heavy and light cases
    k, K = map(int, a.slice.split('/'))
    cases = cases[k::K]
    with open(a.out / 'casi.jsonl', 'w', encoding='utf-8') as f:
        f.writelines(json.dumps(c, ensure_ascii=False) + '\n' for c in cases)
    rep = dict(giorno=a.date, partenza=t, minuti=a.minutes, raggio_m=a.radius, cambio_treni_s=a.rail_change, profilo_stazioni=a.station_profile, seme=a.seed,
               fetta=a.slice, catalogo=count(every), casi=count(cases), zone=net.Z, secondi_rete=round(time.time() - clock, 1))
    if a.together or a.lines:
        rep.update(insieme=sum(c['tipo'] == 'insieme' for c in cases), linee=sum(c['tipo'] == 'linea' for c in cases))
    rep['a_tappe'], rep['motore'] = a.stages, a.engine
    if not a.list:
        clock = time.time()
        net.set_before(t, matrix(net, t, a.workers))
        rep['secondi_base'], clock = round(time.time() - clock, 1), time.time()
        rows = run(net, cases, t, a.workers, a.check, a.out, a.stages)
        rep.update(secondi_casi=round(time.time() - clock, 1), processi=a.workers, secondi_di_calcolo=round(sum(r['secondi'] for r in rows), 1),
                   anticipi=sum(r['anticipi'] for r in rows), controllate=sum(r['controllate'] for r in rows), diverse=sum(r['diverse'] for r in rows))
    (a.out / 'corsa.json').write_text(json.dumps(rep, ensure_ascii=False, indent=1), encoding='utf-8')
    print(json.dumps(rep, ensure_ascii=False))
    if rep.get('anticipi') or rep.get('diverse'):
        raise SystemExit('ERROR: an interruption made something faster, or changed zones it does not touch')


if __name__ == '__main__':
    main()
