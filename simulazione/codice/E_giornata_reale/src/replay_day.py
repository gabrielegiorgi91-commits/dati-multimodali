#!/usr/bin/env python3
"""E - replay of a real day (2/12/2026): what happens to a passenger who trusts the
timetable, one who uses real-time information, and an oracle, on the network as it
actually ran (vehicle positions collected by the author).

Passengers (same OD, same departure time, all on the conditional network):
  orario                plans on the timetable at departure and follows that plan
  orario_ripianifica    plans on the timetable, re-plans at every stop where it lands
  tempo_reale_fisso     plans on the real-time view at departure, follows the plan
  tempo_reale           plans on the real-time view, re-plans at every stop (view as
                        known at that moment: AVL passages up to then, delays
                        propagated unchanged)
  oracolo               earliest arrival on the realized network (lower bound)

Execution happens on the realized network. A planned ride means "line L from stop b
to stop a": the passenger boards the first vehicle of line L that leaves b after they
are ready and reaches a (not necessarily the planned vehicle) - what a person does.

Two realized networks bound what the AVL cannot tell: 'keep' (bus trips never seen
ran on schedule) and 'drop' (bus trips never seen, on lines that were tracked, did
not run). Metro and most trams have no AVL: they run on schedule in both.
With --multimodal (16/12/2026) the network is RSM, Cotral buses and railways and Trenitalia regional
trains (modi_day.py): observed trains and Cotral buses, cancelled trains and the real interruptions of
every mode are in the realized network; the real-time view has the positions, the delays and the
cancellations of the station boards. Published closures of metro and railways are not given to the
passengers: the report lists those active in the window (none on 10/12 from 11:00).
Objective of the planner unchanged (earliest arrival = min sum of excess times).
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import random
import sys
import time
from bisect import bisect_left
from collections import OrderedDict, defaultdict
from functools import partial
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
import real_day as rd  # noqa: E402

BBOX = (12.42, 41.82, 12.57, 41.95)
POLICIES = ('orario', 'orario_ripianifica', 'tempo_reale_fisso', 'tempo_reale', 'oracolo')


def sha(p):
    h = hashlib.sha256()
    with open(p, 'rb') as f:
        for b in iter(lambda: f.read(1 << 20), b''):
            h.update(b)
    return h.hexdigest()


def hav(a, b):
    la1, lo1, la2, lo2 = map(math.radians, (a['lat'], a['lon'], b['lat'], b['lon']))
    x = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 2 * 6371000 * math.asin(math.sqrt(x))


class Executor:
    """Boards the first vehicle of a line that reaches the planned alighting stop."""

    def __init__(self, net, line=lambda r: r):
        self.net = net
        self.line = line                         # multimodal: modi_day.line
        idx = defaultdict(list)
        for s, bs in net.boardings.items():
            for ti, pos, dep in bs:
                idx[(line(net.trips[ti].route_id), s)].append((dep, ti, pos))
        self.idx = {k: sorted(v) for k, v in idx.items()}
        self.deps = {k: [x[0] for x in v] for k, v in self.idx.items()}

    def ride(self, route, b, a, ready, limit):
        key = (self.line(route), b)
        if key not in self.idx:
            return None
        lst = self.idx[key]
        for dep, ti, pos in lst[bisect_left(self.deps[key], ready):]:
            if dep > limit:
                return None
            tr = self.net.trips[ti]
            for j in range(pos + 1, len(tr.stops)):
                c = tr.stops[j]
                if c.stop == a and c.dropoff == 0:
                    if c.arr > dep:                  # same rule as the router: no zero-time rides
                        return dep, c.arr, tr.trip_id
                    break
        return None


def execute(ex, router_at, o, d, t0, replan, settings, max_travel):
    """Passenger loop. router_at(now) returns the router the passenger consults."""
    from composition import FRESH
    K, buf = settings['max_boardings'], settings['buffer_sec']

    def plan(where, now, phase, lag, k):
        r = router_at(now)
        r.K = k
        p = r.route_many(where, now, [d], lag, initial_phase=phase)[d]
        return p if p['status'] == 'found' else None

    where, now, phase, lag, boards, replans, wait = o, t0, FRESH, False, 0, 0, buf
    p = plan(where, now, phase, lag, K)
    if p is None:
        return dict(status='no_plan')
    promised, legs, rides = p['arrival_sec'], list(p['legs']), []
    while where != d:
        if not legs:
            return dict(status='plan_exhausted', promised=promised)
        l = legs.pop(0)
        if l['type'] == 'walk':
            now += l['arrival'] - l['departure']
            phase, lag, wait = l['phase_after'], True, buf
        else:
            r = ex.ride(l['route_id'], where, l['to'], now + (wait if lag else 0), t0 + max_travel)
            if r is None:
                return dict(status='line_not_available', promised=promised, failed_route=l['route_id'])
            dep, now, tid = r
            boards += 1
            rides.append(dict(route=l['route_id'], planned_trip=l['trip_id'], trip=tid, planned_dep=l['departure'],
                              dep=dep, arr=now))
            r = router_at(now)
            phase, lag = r.after_ride(l['mode']), True
            wait = r.lag(phase) if hasattr(r, 'lag') else buf      # longer between two trains (train_change.py)
        where = l['to']
        if now > t0 + max_travel:
            return dict(status='too_long', promised=promised)
        if replan and where != d:
            q = plan(where, now, phase, lag, max(0, K - boards))
            if q is not None:
                legs, replans = list(q['legs']), replans + 1
    return dict(status='arrived', arrival=now, promised=promised, boards=boards, replans=replans,
                same_vehicles=all(x['trip'] == x['planned_trip'] for x in rides), rides=rides)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--root', type=Path, required=True)
    ap.add_argument('--out', type=Path, required=True)
    ap.add_argument('--date', default='20261202')
    ap.add_argument('--requests', type=int, default=200)
    ap.add_argument('--from-h', type=float, default=11.0)
    ap.add_argument('--to-h', type=float, default=14.5)
    ap.add_argument('--min-km', type=float, default=2.0)
    ap.add_argument('--max-km', type=float, default=8.0)
    ap.add_argument('--seed', type=int, default=20261202)
    ap.add_argument('--time-profile', default='centrale')
    ap.add_argument('--unobserved', choices=['keep', 'drop'], default='keep')
    ap.add_argument('--refresh', type=int, default=60, help='real-time view refresh (s)')
    ap.add_argument('--plan-horizon', type=int, default=7200,
                    help='search horizon of every router, oracle included (s). Requests are kept only if the '
                         'oracle arrives within the thesis horizon (settings, 5400 s): a planner whose view '
                         'predicts a little more than that must still be able to recommend something.')
    ap.add_argument('--multimodal', action='store_true')
    ap.add_argument('--rail-change', type=int, default=300, help='--multimodal: seconds to change from a train to another')
    ap.add_argument('--engine', choices=('attuale', 'veloce'), default='attuale',
                    help='veloce: searches by G_modello_generale/motore_veloce/router_veloce.py (same itineraries, compiled)')
    ap.add_argument('--d-results', type=Path, help='D_previsione folder of the day (default: D_previsione/results)')
    ap.add_argument('--bbox', type=float, nargs=4, default=BBOX, metavar=('LON0', 'LAT0', 'LON1', 'LAT1'))
    ap.add_argument('--count-only', action='store_true',
                    help='only count why candidate requests were kept or discarded (selection audit)')
    a = ap.parse_args(argv)
    root = a.root.resolve()
    a.out.mkdir(parents=True, exist_ok=True)
    rd._paths(root)
    from mode_network import ModeIndex
    from rail_guard import RailGuardRouter
    from train_change import TrainChangeRouter
    cfg = json.loads((root / 'C1_perturbazioni/docs/scenarios.json').read_text())
    settings = cfg['settings']
    t_start = time.time()
    zpath = Path.home() / f'disd_data/static/rsm_static_gtfs_{a.date}.zip'
    if a.multimodal:
        import modi_day as md
        from delays import static_used
        zpath = static_used(a.d_results, a.date)
        sched, seqmap = md.network(root, zpath, a.date)
        modes = md.load(root, a.date, sched, seqmap)
    else:
        sched, seqmap = rd.scheduled(root, zpath, a.date)
    idx = ModeIndex(sched)
    foot, anchors, kept = (rd.footpaths_multimodal(root, idx, a.time_profile, rail_change=a.rail_change) if a.multimodal
                           else rd.footpaths(root, idx, a.time_profile))
    pfile = (a.d_results or root / 'D_previsione/results') / 'observed_passages.parquet'
    obs, obs_audit = rd.observations(pd.read_parquet(pfile), a.date, seqmap)
    rail, window = None, (a.from_h * 3600, 24 * 3600)
    if a.multimodal:
        more, rail, obs_audit['modes'] = rd.service_modes(root, a.date, seqmap)
        obs = {**obs, **more}
        window = dict(urban=window, cotral_bus=window)
    print('observations', obs_audit, flush=True)
    real, prov = rd.realized(root, sched, seqmap, obs, a.unobserved, window, rail)
    if a.multimodal:
        real = rd.interrupt(real, modes.truth, seqmap)
    feed = rd.RealtimeFeed(sched, seqmap, obs, rail)

    def proj(n):
        p = idx.project(n)
        p.foot = foot
        return p

    def router(n):
        make = partial(TrainChangeRouter, rail_change=a.rail_change) if a.multimodal else RailGuardRouter
        if a.engine == 'veloce':
            sys.path.insert(0, str(root / 'G_modello_generale/motore_veloce'))
            from router_veloce import VeloceRouter
            make = partial(VeloceRouter, rail_change=a.rail_change) if a.multimodal else VeloceRouter
        return make(n, surface_anchors=anchors, policy='exploratory', max_boardings=settings['max_boardings'],
                               horizon_sec=a.plan_horizon, buffer_sec=settings['buffer_sec'],
                               max_edge_m=settings['max_edge_m'])

    S, R = proj(sched), proj(real)
    rS, rR = router(S), router(R)
    ex = Executor(R, md.line) if a.multimodal else Executor(R)
    views = OrderedDict()

    def rt_router(now):
        k = int(now // a.refresh * a.refresh)
        if k not in views:
            views[k] = router(proj(feed.view(k, after=a.plan_horizon + 1800)))
            if len(views) > 6:
                views.popitem(last=False)
        views.move_to_end(k)
        return views[k]

    print(f'networks ready {time.time() - t_start:.0f}s', kept, prov, flush=True)
    # endpoints: stops in the pilot area with at least 4 departures/hour in the window
    lo, hi = a.from_h * 3600, a.to_h * 3600 + 3600
    cnt = defaultdict(int)
    for s, bs in R.boardings.items():
        cnt[s] = sum(lo <= b[2] <= hi for b in bs)
    meta = idx.stops
    ends = sorted(s for s, c in cnt.items() if c >= 4 * (hi - lo) / 3600
                  and a.bbox[0] <= meta[s]['lon'] <= a.bbox[2] and a.bbox[1] <= meta[s]['lat'] <= a.bbox[3])
    rng = random.Random(a.seed)
    reqs, tries = [], 0
    while len(reqs) < a.requests * 3 and tries < a.requests * 200:
        tries += 1
        o, d = rng.sample(ends, 2)
        km = hav(meta[o], meta[d]) / 1000
        if a.min_km <= km <= a.max_km:
            reqs.append((o, d, int(rng.uniform(a.from_h, a.to_h) * 3600), round(km, 2)))
    reqs.sort(key=lambda r: r[2])
    print(f'endpoints {len(ends)} candidate requests {len(reqs)}', flush=True)
    max_travel = 3 * 3600
    rows = []
    selection = defaultdict(int)                      # why candidates were not kept (audit)
    for i, (o, d, t0, km) in enumerate(reqs):
        rR.K = settings['max_boardings']
        orc = rR.route_many(o, t0, [d])[d]
        if orc['status'] != 'found' or orc['arrival_sec'] - t0 > settings['horizon_sec']:
            selection['oracle_no_path' if orc['status'] != 'found' else 'oracle_over_90min'] += 1
            if a.count_only and orc['status'] != 'found':
                rS.K = settings['max_boardings']      # is it the network or the day? the timetable answers
                selection['of_which_timetable_no_path'] += rS.route_many(o, t0, [d])[d]['status'] != 'found'
            continue
        if a.count_only:
            selection['kept'] += 1
            if selection['kept'] >= a.requests:
                break
            continue
        row = dict(origin=o, destination=d, origin_name=meta[o]['name'], destination_name=meta[d]['name'], depart=t0,
                   km=km, oracolo=orc['arrival_sec'], oracolo_boards=orc['boardings'],
                   oracolo_modes='+'.join(orc['modes_used']))
        if a.multimodal:
            feeds = lambda p: '+'.join(sorted({l['route_id'].split(':')[0] for l in p['legs'] if l['type'] == 'ride'}))
            rS.K = settings['max_boardings']
            p = rS.route_many(o, t0, [d])[d]
            row['oracolo_reti'], row['orario_reti'] = feeds(orc), feeds(p) if p['status'] == 'found' else None
        for pol in POLICIES[:-1]:
            rf = (lambda now: rS) if pol.startswith('orario') else rt_router
            res = execute(ex, rf, o, d, t0, pol in ('orario_ripianifica', 'tempo_reale'), settings, max_travel)
            row[pol + '_status'] = res['status']
            row[pol] = res.get('arrival')
            row[pol + '_promised'] = res.get('promised')
            row[pol + '_replans'] = res.get('replans')
            row[pol + '_same_vehicles'] = res.get('same_vehicles')
        # invariant: nobody beats the oracle (recorded, checked at the end)
        row['oracle_violation'] = '+'.join(p for p in POLICIES[:-1] if row[p] is not None and row[p] < row['oracolo'])
        if row['oracle_violation']:
            print('ORACLE VIOLATION', row, flush=True)
        rows.append(row)
        if len(rows) % 20 == 0:
            print(len(rows), i, f'{time.time() - t_start:.0f}s', flush=True)
        if len(rows) >= a.requests:
            break
    if a.count_only:
        selection['tried'] = i + 1
        print('selection', dict(selection), flush=True)
        (a.out / 'selezione_richieste.json').write_text(json.dumps(dict(selection), indent=1), encoding='utf-8')
        return
    with open(a.out / 'requests.csv', 'w', newline='', encoding='utf-8') as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    df = pd.DataFrame(rows)
    summ = {}
    common = (df[[p + '_status' for p in POLICIES[:-1]]] == 'arrived').all(axis=1)
    for pol in POLICIES[:-1]:
        c = df[common]
        summ.setdefault('_common_requests', int(common.sum()))
        summ[pol + '_common'] = dict(excess_vs_oracle_mean_min=round(float(((c[pol] - c.oracolo) / 60).mean()), 2),
                                     share_equal_oracle=round(float((c[pol] == c.oracolo).mean()), 3))
    for pol in POLICIES[:-1]:
        ok = df[df[pol + '_status'] == 'arrived']
        ex_min = (ok[pol] - ok.oracolo) / 60
        late = (ok[pol] - ok[pol + '_promised']) / 60
        summ[pol] = dict(arrived=int(len(ok)), failed=int(len(df) - len(ok)),
                         failures=df.loc[df[pol + '_status'] != 'arrived', pol + '_status'].value_counts().to_dict(),
                         excess_vs_oracle_mean_min=round(float(ex_min.mean()), 2),
                         excess_vs_oracle_median_min=round(float(ex_min.median()), 2),
                         excess_vs_oracle_p90_min=round(float(ex_min.quantile(.9)), 2),
                         share_equal_oracle=round(float((ex_min == 0).mean()), 3),
                         share_over_10min=round(float((ex_min > 10).mean()), 3),
                         arrival_minus_promise_mean_min=round(float(late.mean()), 2),
                         share_later_than_promise_5min=round(float((late > 5).mean()), 3))
    rep = dict(date=a.date, requests=len(df), candidates_tried=len(reqs), window_h=[a.from_h, a.to_h],
               distance_km=[a.min_km, a.max_km], seed=a.seed, endpoints=len(ends), unobserved=a.unobserved,
               time_profile=a.time_profile, refresh_s=a.refresh, plan_horizon_s=a.plan_horizon,
               request_horizon_s=settings['horizon_sec'], footpaths=kept, provenance_calls=prov,
               observation_audit=obs_audit,
               static_sha256=sha(zpath), passages_sha256=sha(pfile), runtime_sec=round(time.time() - t_start),
               summary=summ, oracle_violations=int((df.oracle_violation != '').sum()),
               **(dict(multimodal=True, bbox=list(a.bbox), network=sched.stats, interruptions=real.stats.get('interruptions'),
                       closures_in_window=[e.id for e in modes.closures if e.t0 < hi + 7200 and e.t1 > lo])
                  if a.multimodal else {}),
               scope='RSM, Cotral buses and railways, Trenitalia regional trains; realized times from vehicle positions and '
                     'station boards; metro, Cotral railways and untracked trips on schedule; no crowding/capacity; '
                     'boarding the first vehicle of the planned line (Cotral buses and trains: of the operator)'
                     if a.multimodal else 'conditional urban network of 2/12 (no FS/Cotral); realized times from AVL vehicle positions; '
                     'metro and untracked trips on schedule; tram AVL partial; no crowding/capacity; '
                     'boarding the first vehicle of the planned line')
    (a.out / 'report.json').write_text(json.dumps(rep, indent=1, ensure_ascii=False), encoding='utf-8')
    print(json.dumps(summ, indent=1))
    if rep['oracle_violations']:
        raise SystemExit(f"{rep['oracle_violations']} requests beat the oracle: executor and router disagree")


if __name__ == '__main__':
    main()
