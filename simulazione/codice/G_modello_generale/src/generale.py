#!/usr/bin/env python3
"""The general multimodal network of Rome, from the timetables, and the effect of one interruption on it.

Network   every operator in one timetable network: RSM buses, trams and metro, Cotral buses and railways,
          Trenitalia regional trains (modi_day.network), with the documented station links and the walks
          along the streets within `radius` m (real_day.footpaths_multimodal) and the changes between trains
          after `rail_change` s (train_change.py). It is the network of the real
          days, without anything observed: typical days are ordinary service days.
Zones     hexagons 1 km wide over the served stops of the Rome area, every operator included. Leaving a
          zone = being at any of its stops at the departure time (access not counted); reaching it = the
          earliest arrival at any of its stops. At most 4 boardings and 90 minutes, as in the thesis.
          With an interruption the same pairs are followed for 3 hours (AFTER), so that a trip that goes from 88 to
          91 minutes is 3 minutes late and not lost. A pair is `peggiorate` when it arrives more than 5 minutes later,
          `isolate` when it does not arrive in 3 hours, `danneggiate` in either case; `oltre` counts the arrivals
          after 90 minutes or never. Trips of up to 45 minutes (SHORT) are also counted apart (`brevi`).
          All pairs of zones weigh the same: there is no demand data, so pairs are not passengers.
Interruption (known in advance, the best that rerouting can do)
  stazione  station of metro or railway closed, every platform with that name and operator: the trains
            run through without stopping
  tratta    section between two neighbouring stations (metro, tram, railways), both directions: no
            vehicle crosses it; the runs are split and keep going on the two sides. An express train that
            skips stations crosses every section in between (`elementary`)
  strada    street closed in one zone: the buses skip its stops and go on with their timetable (no
            detour time: we have no observed value); the trams, on rails, are split around them
  fermata   one bus or tram stop suspended: the vehicles pass without stopping
  salto     one run that does not serve one stop
  linea     one bus or tram line not running
  corsa     one train run cancelled
  The window is [start, end), on the scheduled times at the stops involved; it does not count for corsa and salto.
  Two names are one place when the same line serves both, no run serves both and they are within SAME_PLACE m:
  the two directions of a tram stop, or Metronia and Porta Metronia (`places`).
An interruption only takes boardings, alightings and rides away: it never makes anything possible that
was not. Hence arrivals can only be equal or later (checked on every case, `anticipi` must be 0), and
only the zones with a fastest path that uses something taken away need a new search (`verifica`
recomputes some of the others and they must not change).
"""
from __future__ import annotations

import math
import multiprocessing as mp
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'E_giornata_reale/src'), str(ROOT / 'D_previsione/src')]
import real_day as rd  # noqa: E402

rd._paths(ROOT)
import modi_day as md  # noqa: E402
from mode_network import ModeIndex  # noqa: E402
from network import Label, Network, StopCall, Trip  # noqa: E402
from train_change import RAIL_CHANGE, TrainChangeRouter  # noqa: E402

CLOSED = rd.CLOSED
HORIZON, BOARDINGS, BUFFER, MAX_EDGE = 5400, 4, 45, 900      # settings of the thesis (C1 scenarios.json)
AFTER = 10800                  # how long a trip is followed when something is interrupted
SHORT = 2700                   # a short trip, without interruptions
WIDTH = 1000.0                 # zone width, m
WORSE = 300                    # a pair is worse when it takes more than 5 more minutes
SAME_PLACE = 150               # m between two names of the same place
DETOUR = 1.15                  # an A-C ride goes through B if A-B-C is at most this much longer
LAT0, LON0 = 41.9, 12.5
KX, KY = math.cos(math.radians(LAT0)) * 111320.0, 110540.0
RAIL = ('metro', 'rail')
STATIONS = 'E_giornata_reale/results_interruzioni/osm_posizioni_stazioni.csv'


class Router(TrainChangeRouter):
    """The router of the thesis, with the changes between trains (train_change.py), returning the labels instead of the written itineraries: with every
    stop of Rome as a destination, writing them all costs more than finding them."""

    def result(self, origin, d, at, label):
        return label


def router(net, anchors, rail_change=RAIL_CHANGE, cls=Router, horizon=HORIZON):
    return cls(net, surface_anchors=anchors, policy='exploratory', max_boardings=BOARDINGS, horizon_sec=horizon,
               buffer_sec=BUFFER, max_edge_m=MAX_EDGE, rail_change=rail_change)


def xy(lat, lon):
    return (lon - LON0) * KX, (lat - LAT0) * KY


def hexagon(x, y, w=WIDTH):
    """Pointy-top hexagon (axial q, r) of width w, flat to flat, containing (x, y)."""
    s = w / math.sqrt(3)
    q, r = (math.sqrt(3) / 3 * x - y / 3) / s, (2 / 3 * y) / s
    c = (q, -q - r, r)
    n = [round(v) for v in c]
    d = [abs(a - b) for a, b in zip(n, c)]
    k = d.index(max(d))
    n[k] = -sum(n[j] for j in range(3) if j != k)
    return n[0], n[2]


def center(q, r, w=WIDTH):
    s = w / math.sqrt(3)
    return LAT0 + s * 1.5 * r / KY, LON0 + s * math.sqrt(3) * (q + r / 2) / KX


def feed(i):
    return i.split(':', 1)[0]


def norm(name):
    return ''.join(c for c in str(name).upper() if c.isalnum())


def place_stations(net, csv):
    """The railway stations at their position on OpenStreetMap: up to 620 m from that of the timetables, enough to put
    nine of them in the wrong zone. Returns how many were placed."""
    import pandas as pd
    at = {(a, b): (float(x), float(y)) for a, b, x, y in pd.read_csv(csv)[['gestore', 'nome', 'lat', 'lon']].itertuples(index=False)}
    n = 0
    for s, m in net.stops.items():
        p = at.get((feed(s), m['name']))
        if p:
            m['lat'], m['lon'] = p
            n += 1
    return n


_CTX = None                    # (network, what one zone needs) of the case being computed, for the processes that share its zones


def _zone(i):
    net, ctx = _CTX
    return net.replan(ctx, i)


class Net:
    """Network of one service day, its zones and the arrivals without interruptions."""

    def __init__(self, net, foot, anchors, idx, date='', box=rd.BOX, names=None, rail_change=RAIL_CHANGE):
        self.date, self.raw, self.foot, self.anchors, self.idx = date, net, foot, anchors, idx
        self.names, self.rail_change = names or {}, rail_change
        self.base = self.project(net)
        self.trips = self.base.trips
        self.trip_index = {t.trip_id: i for i, t in enumerate(self.trips)}
        self.lines = [line(t, self.base.stops) for t in self.trips]
        self.router = router(self.base, anchors, rail_change)
        calls = Counter(c.stop for t in self.trips for c in t.stops)
        groups = defaultdict(list)
        for s in sorted(calls):
            m = self.base.stops[s]
            if box[0] <= m['lat'] <= box[1] and box[2] <= m['lon'] <= box[3]:
                groups[hexagon(*xy(m['lat'], m['lon']))].append(s)
        self.zones = []
        for (q, r), stops in sorted(groups.items()):
            main = max(stops, key=lambda s: (calls[s], s))
            la, lo = center(q, r)
            self.zones.append(dict(q=q, r=r, lat=round(la, 6), lon=round(lo, 6), name=self.base.stops[main]['name'],
                                   stops=stops, calls=sum(calls[s] for s in stops)))
        self.Z = len(self.zones)
        self.zone_of = {s: i for i, z in enumerate(self.zones) for s in z['stops']}
        self.dest = sorted(self.zone_of)
        self.before = {}

    @classmethod
    def load(cls, date, root=ROOT, static=rd.STATIC, radius=400, rail_change=RAIL_CHANGE, profile='centrale'):
        """profile: times inside the stations, 'veloce', 'centrale' or 'lento' (B3_percorsi: modelled, not measured)."""
        import zipfile
        import pandas as pd
        urban = static / f'rsm_static_gtfs_{date}.zip'
        net, _ = md.network(root, urban, date)
        place_stations(net, root / STATIONS)
        idx = ModeIndex(net)
        foot, anchors, kept = rd.footpaths_multimodal(root, idx, profile, radius=radius, rail_change=rail_change)
        names = {}
        for f, p in {'urban': urban, **rd.feed_files(date, static)}.items():
            r = pd.read_csv(zipfile.ZipFile(p).open('routes.txt'), dtype=str)
            for a, b in zip(r.route_id, r.route_short_name.fillna(r.route_id) if 'route_short_name' in r else r.route_id):
                names[f'{f}:{a}'] = b
        n = cls(net, foot, anchors, idx, date, names=names, rail_change=rail_change)
        n.kept = kept
        return n

    def line_of(self, trip_id):
        """Line of a run, or of a piece of a run split by an interruption (`cut` adds #2, #3...)."""
        k = self.trip_index.get(trip_id)
        return self.lines[self.trip_index[trip_id.rpartition('#')[0]] if k is None else k]

    def project(self, net):
        p = self.idx.project(net)
        p.foot = self.foot
        return p

    # ------------------------------------------------------------------ searches
    def search(self, rt, i, t):
        """(arrivals at every zone, label of each) leaving zone i at t; -1 = not within the horizon."""
        stops = self.zones[i]['stops']
        res = rt.route_from_seeds(stops[0], t, self.dest, {s: Label(s, t) for s in stops})
        arr, lab = np.full(self.Z, -1, np.int32), [None] * self.Z
        for s, l in res.items():
            if l is not None:
                z = self.zone_of[s]
                if arr[z] < 0 or l.when < arr[z]:
                    arr[z], lab[z] = l.when, l
        return arr, lab

    def origin(self, i, t):
        """Row of the matrix without interruptions: arrivals, and the rides (run, boarding and alighting
        position) of each fastest path, with the number of rides per destination."""
        arr, lab = self.search(self.router, i, t)
        rides, n = [], np.zeros(self.Z, np.int32)
        for j, l in enumerate(lab):
            r = [(self.trip_index[g['trip_id']], g['board_pos'], g['alight_pos']) for g in legs(l) if g['type'] == 'ride']
            rides += r
            n[j] = len(r)
        return arr, n, np.array(rides, np.int32).reshape(-1, 3)

    def set_before(self, t, rows):
        arr = np.stack([r[0] for r in rows])
        ptr = np.concatenate([[0], np.cumsum(np.concatenate([r[1] for r in rows]))])
        rides = np.concatenate([r[2] for r in rows])
        pair = np.repeat(np.arange(self.Z * self.Z), np.diff(ptr))          # pair of zones of each ride
        self.before[t] = dict(arr=arr, ptr=ptr, rides=rides, pair=pair)
        return self.before[t]

    # ------------------------------------------------------------------ one interruption
    def hits_of(self, case):
        """{run index: (rule, positions)} of one interruption. Rules: 'salta' the vehicle does not serve those
        calls; 'taglia' nobody rides across position p -> p + 1; 'via' the run is not there; 'attorno' a tram
        does not pass there. 'insieme' = several interruptions at once (case['parti']): a run hit by more than
        one keeps the union of the positions of each rule ('misto' = more than one rule: ((rule, positions), ...))."""
        if case['tipo'] == 'insieme':
            hits = {}
            for part in case['parti']:
                for k, h in self.hits_of(part).items():
                    hits[k] = merge(hits.get(k), h)
            return dict(sorted(hits.items()))
        t0, t1 = case['inizio'], case['fine']
        inside = lambda c: t0 <= c.arr < t1 or t0 <= c.dep < t1
        stops, kind, hits = set(case.get('fermate', ())), case['tipo'], {}
        pairs = {tuple(p) for p in case.get('coppie', ())}
        for k, t in enumerate(self.trips):
            if kind not in ('corsa', 'salto') and (t.stops[0].dep >= t1 or t.stops[-1].arr < t0):
                continue
            if kind == 'corsa':
                if t.trip_id == case['corsa']:
                    hits[k] = ('via', ())
            elif kind == 'salto':
                if t.trip_id == case['corsa']:
                    hits[k] = ('salta', tuple(i for i, c in enumerate(t.stops) if c.stop in stops))
            elif kind == 'linea':
                if t.route_id == case['linea'] and any(map(inside, t.stops)):
                    hits[k] = ('via', ())
            elif kind == 'tratta':
                if t.mode == case['modo'] and feed(t.route_id) == case['gestore']:
                    p = tuple(i for i, (a, b) in enumerate(zip(t.stops, t.stops[1:])) if (a.stop, b.stop) in pairs
                              and a.dep < t1 and b.arr >= t0)
                    if p:
                        hits[k] = ('taglia', p)
            else:
                if (kind == 'stazione' and t.mode != case['modo']) or (kind in ('strada', 'fermata') and t.mode not in ('bus', 'tram')):
                    continue
                p = tuple(i for i, c in enumerate(t.stops) if c.stop in stops and inside(c))
                if p:
                    hits[k] = ('attorno' if kind == 'strada' and t.mode == 'tram' else 'salta', p)
        return hits

    def apply(self, case):
        """(network with the interruption, {run index: (rule, positions)}); the rules are in hits_of."""
        hits = self.hits_of(case)
        n = Network()
        n.stops, n.foot = self.base.stops, self.foot
        n.trips, touched = list(self.trips), set()
        extra = []
        for k, (rule, pos) in hits.items():
            t = self.trips[k]
            touched |= {c.stop for c in t.stops}
            pieces = cut(t, rule, pos)
            n.trips[k] = pieces[0] if pieces else Trip(t.trip_id, t.route_id, t.mode, [])
            extra += pieces[1:]
        first = len(n.trips)
        n.trips += extra
        # only the stops of the runs changed need a new list of departures
        n.boardings = dict(self.base.boardings)
        new = defaultdict(list)
        for s in touched:
            new[s] = [b for b in self.base.boardings.get(s, ()) if b[0] not in hits]
        for k in [*hits, *range(first, len(n.trips))]:
            for p, c in enumerate(n.trips[k].stops[:-1]):
                if c.pickup == 0:
                    new[c.stop].append((k, p, c.dep))
        n.boardings.update(new)
        return n, hits

    def hit_rides(self, t, hits):
        """Which rides of the fastest paths without interruptions are no longer possible."""
        B = self.before[t]
        R, out = B['rides'], np.zeros(len(B['rides']), bool)
        if not hits:
            return out
        keys = np.fromiter(hits, np.int64)
        for x in np.where(np.isin(R[:, 0], keys))[0]:
            rule, pos = hits[int(R[x, 0])]
            b, a = int(R[x, 1]), int(R[x, 2])
            out[x] = any(r == 'via' or (r == 'salta' and (b in q or a in q)) or
                         (r == 'taglia' and any(b <= p < a for p in q)) or
                         (r == 'attorno' and any(b <= p <= a for p in q)) for r, q in (pos if rule == 'misto' else ((rule, pos),)))
        return out

    def replan(self, ctx, i):
        """One zone of departure with the interruption: (arrivals, lines lost, lines used instead, trips on foot)."""
        B, t, hit, bad, rt, long = ctx
        runs, lost_lines, new_lines, on_foot = B['rides'][:, 0], Counter(), Counter(), 0
        # same arrivals within 90 minutes; the longer search costs more: only when someone needs it, or very likely will
        near = (B['arr'][i][hit[i]] - t).max() > HORIZON - 900
        a, lab = self.search(long if near else rt, int(i), t)
        if not near and (a[hit[i]] < 0).any():
            a, lab = self.search(long, int(i), t)
        for j in np.where(hit[i])[0]:
            p = i * self.Z + j
            s = slice(B['ptr'][p], B['ptr'][p + 1])
            old = {self.lines[r] for r in runs[s]}
            lost_lines.update({self.lines[r] for r in runs[s][bad[s]]})
            if a[j] >= 0:
                now = {self.line_of(g['trip_id']) for g in legs(lab[j]) if g['type'] == 'ride'}
                new_lines.update(now - old)
                on_foot += not now
        return a, lost_lines, new_lines, on_foot

    def effect(self, case, t, check=0, seed=0, first=False, workers=1):
        """Summary of one interruption for who leaves at t, and the counts per zone.
        first: the zones with more trips hit are recomputed first, and the row says after how many seconds
        50, 80, 90 and 100% of the trips hit (and of those damaged) had their answer (`tappe`);
        workers > 1: the zones of this one case are shared among that many processes (where the system can fork)."""
        global _CTX
        start = time.time()
        B = self.before[t]
        net, hits = self.apply(case)
        bad = self.hit_rides(t, hits)
        hit = np.zeros(self.Z * self.Z, bool)
        hit[B['pair'][bad]] = True
        hit = hit.reshape(self.Z, self.Z)
        np.fill_diagonal(hit, False)
        rt, long, A = (*(router(net, self.anchors, self.rail_change, horizon=h) for h in (HORIZON, AFTER)), B['arr'].copy())
        todo = np.where(hit.any(axis=1))[0]
        if first:
            todo = todo[np.argsort(-hit.sum(axis=1)[todo], kind='stable')]
        lost_lines, new_lines, on_foot = Counter(), Counter(), 0
        ctx, ready, clock = (B, t, hit, bad, rt, long), time.time() - start, []
        pool = None
        if workers > 1 and len(todo) and 'fork' in mp.get_all_start_methods():
            _CTX = (self, ctx)                             # the processes born now see the network with the interruption
            pool = mp.get_context('fork').Pool(workers)
        try:
            for i, (a, lost_i, new_i, foot_i) in zip(todo, pool.imap(_zone, [int(i) for i in todo]) if pool else (self.replan(ctx, i) for i in todo)):
                A[i] = a
                lost_lines.update(lost_i)
                new_lines.update(new_i)
                on_foot += foot_i
                clock.append(time.time() - start)
        finally:
            if pool:
                pool.terminate()
                pool.join()
                _CTX = None
        wrong = 0
        if check:                                     # zones not recomputed: they must not change
            rest = np.setdiff1d(np.arange(self.Z), todo)
            for i in np.random.default_rng(seed).permutation(rest)[:check]:
                wrong += int((self.search(rt, int(i), t)[0] != B['arr'][i]).sum())
        ok = B['arr'] >= 0
        late = np.where(ok & (A >= 0), A - B['arr'], 0)
        lost, worse = ok & (A < 0), late > WORSE
        harm = lost | worse
        reach = hit & (A >= 0)
        # kept for who wants more than the summary (strumento/dal_vivo.py): arrivals with the interruption, pairs hit and damaged,
        # zones recomputed in their order and the second each one was done
        self.last = dict(A=A, hit=hit, harm=harm, lost=lost, todo=todo, clock=list(clock))
        m = late[reach] / 60
        short = ok & (B['arr'] - t <= SHORT)
        np.fill_diagonal(short, False)
        ms = late[reach & short] / 60
        row = dict(id=case['id'], partenza=t, coppie=int(ok.sum() - self.Z), corse=len(hits), zone_ricalcolate=len(todo),
                   colpite=int(hit.sum()), danneggiate=int(harm.sum()), isolate=int(lost.sum()), peggiorate=int(worse.sum()),
                   oltre=int((ok & ((A < 0) | (A - t > HORIZON))).sum()),
                   coppie_brevi=int(short.sum()), colpite_brevi=int((hit & short).sum()), danneggiate_brevi=int((harm & short).sum()),
                   isolate_brevi=int((lost & short).sum()), minuti_medi_brevi=round(float(ms.mean()), 2) if len(ms) else None,
                   minuti_medi=round(float(m.mean()), 2) if len(m) else None,
                   minuti_mediana=round(float(np.median(m)), 2) if len(m) else None,
                   minuti_p90=round(float(np.quantile(m, .9)), 2) if len(m) else None,
                   minuti_totali=round(float(m.sum()), 1), a_piedi=int(on_foot),
                   linee_perse=lost_lines.most_common(12), linee_usate=new_lines.most_common(20),
                   anticipi=int((ok & (A >= 0) & (A < B['arr'])).sum() + (~ok & (A >= 0) & (A - t <= HORIZON)).sum()),
                   controllate=int(min(check, self.Z - len(todo))), diverse=wrong)
        # travel time without interruptions of the pairs hit: what the minutes are to be compared with
        dur = (B['arr'] - t)[hit] / 60
        row['durata_prima'] = round(float(dur.mean()), 2) if len(dur) else None
        if first:                                         # after how many seconds a share of the answer was there
            steps = dict(processi=workers if pool else 1, secondi_prima_delle_ricerche=round(ready, 1))
            for name, per_zone in (('colpite', hit.sum(1)), ('danneggiate', harm.sum(1))):
                done = np.cumsum(per_zone[todo])
                for q in (50, 80, 90, 100):
                    k = int(np.searchsorted(done, done[-1] * q / 100)) if len(done) and done[-1] else None
                    steps[f'{name}_{q}'] = None if k is None else dict(secondi=round(clock[k], 1), zone=k + 1)
            row['tappe'] = steps
        row['secondi'] = round(time.time() - start, 1)
        zones = np.stack([hit.sum(1), lost.sum(1), worse.sum(1), np.where(reach, late, 0).sum(1),
                          hit.sum(0), lost.sum(0), worse.sum(0), np.where(reach, late, 0).sum(0),
                          (harm & short).sum(1), (harm & short).sum(0)]).astype(np.int32)
        return row, zones

    # ------------------------------------------------------------------ what can be interrupted
    def places(self, fd, mode):
        """({name: place}, {place: name shown}, {place: stops}) of one operator and mode; see SAME_PLACE."""
        at, runs, lines, stops, shown = {}, defaultdict(set), defaultdict(set), defaultdict(set), {}
        for k, t in enumerate(self.trips):
            if t.mode == mode and feed(t.route_id) == fd:
                for c in t.stops:
                    m = self.base.stops[c.stop]
                    n = norm(m['name'])
                    at.setdefault(n, xy(m['lat'], m['lon']))
                    shown.setdefault(n, m['name'])
                    runs[n].add(k)
                    lines[n].add(t.route_id)
                    stops[n].add(c.stop)
        of = {n: n for n in at}
        pairs = sorted((math.dist(at[a], at[b]), a, b) for a in at for b in at if a < b and lines[a] & lines[b]
                       and abs(at[a][0] - at[b][0]) <= SAME_PLACE and math.dist(at[a], at[b]) <= SAME_PLACE)
        for _, a, b in pairs:                              # closest first; a place never holds two calls of a run
            x, y = of[a], of[b]
            if x != y and not runs[x] & runs[y]:
                x, y = sorted((x, y), key=lambda n: (-len(runs[n]), n))
                runs[x] |= runs[y]
                stops[x] |= stops[y]
                of = {n: x if p == y else p for n, p in of.items()}
        return of, {p: shown[p] for p in set(of.values())}, {p: stops[p] for p in set(of.values())}

    def elementary(self, fd, mode):
        """{(a, b) pair of station names in alphabetical order: set of (stop, stop) that cross it}, where a and b
        are neighbours. A pair of consecutive calls A-C is not a section of its own when the track
        A-B-C through other stations of the operator is at most DETOUR times longer."""
        import heapq
        of = self.places(fd, mode)[0]
        st, legs_ = {}, defaultdict(set)
        for t in self.trips:
            if t.mode != mode or feed(t.route_id) != fd:
                continue
            for a, b in zip(t.stops, t.stops[1:]):
                x, y = (of[norm(self.base.stops[c.stop]['name'])] for c in (a, b))
                for n, c in ((x, a), (y, b)):
                    m = self.base.stops[c.stop]
                    st.setdefault(n, xy(m['lat'], m['lon']))
                if x != y:
                    legs_[x, y].add((a.stop, b.stop))
        d = lambda a, b: math.hypot(st[a][0] - st[b][0], st[a][1] - st[b][1])
        edges = {tuple(sorted(p)) for p in legs_}
        out, keep = defaultdict(set), set()
        path = {}
        for e in sorted(edges, key=lambda e: d(*e)):           # short sections first: long ones may use them
            near = defaultdict(list)
            for a, b in keep:
                near[a].append(b)
                near[b].append(a)
            best, pq = {e[0]: (0.0, None)}, [(0.0, e[0])]
            while pq:
                w, a = heapq.heappop(pq)
                if a == e[1] or w > best[a][0]:
                    continue
                for b in near[a]:
                    v = w + d(a, b)
                    if v <= DETOUR * max(d(*e), 1.0) and (b not in best or v < best[b][0]):
                        best[b] = (v, a)
                        heapq.heappush(pq, (v, b))
            if e[1] in best:
                x, p = e[1], []
                while best[x][1] is not None:
                    p.append(tuple(sorted((x, best[x][1]))))
                    x = best[x][1]
                path[e] = p
            else:
                keep.add(e)
                path[e] = [e]
        for p, pairs in legs_.items():
            for s in path[tuple(sorted(p))]:
                out[s] |= pairs
        return dict(out)


def line(t, stops):
    """What a traveller calls the line. Almost all the regional trains of Trenitalia have one route code for the whole
    country: their line is the pair of terminal stations, in alphabetical order (both directions together)."""
    if feed(t.route_id) != 'trenitalia':
        return t.route_id
    return 'trenitalia:' + ' - '.join(sorted(stops[t.stops[i].stop]['name'] for i in (0, -1)))


def legs(label):
    out = []
    while label is not None and label.parent is not None:
        out.append(label.leg)
        label = label.parent
    return out[::-1]


def merge(old, new):
    """The rule of a run hit by two interruptions: 'via' wins, the same rule joins its positions, different rules are kept side by side."""
    if old is None:
        return new
    if 'via' in (old[0], new[0]):
        return 'via', ()
    r = {}
    for rule, pos in (old, new):
        for k, q in (pos if rule == 'misto' else ((rule, pos),)):
            r[k] = tuple(sorted(set(r.get(k, ())) | set(q)))
    return next(iter(r.items())) if len(r) == 1 else ('misto', tuple(sorted(r.items())))


def cut(t, rule, pos):
    """Pieces of a run that keep running; the first one keeps its id and the positions of its calls."""
    if rule == 'via':
        return []
    if rule == 'salta':
        return [Trip(t.trip_id, t.route_id, t.mode, [StopCall(c.stop, c.arr, c.dep, CLOSED, CLOSED) if i in pos else c
                                                     for i, c in enumerate(t.stops)])]
    r = dict(pos) if rule == 'misto' else {rule: pos}
    skip, around, across = (set(r.get(k, ())) for k in ('salta', 'attorno', 'taglia'))
    parts, cur = [], []
    for i, c in enumerate(t.stops):
        if i in around:
            parts.append(cur)
            cur = []
            continue
        cur.append(StopCall(c.stop, c.arr, c.dep, CLOSED, CLOSED) if i in skip else c)
        if i in across:
            parts.append(cur)
            cur = []
    parts = [p for p in (*parts, cur) if len(p) >= 2]
    return [Trip(t.trip_id + (f'#{k + 1}' if k else ''), t.route_id, t.mode, p) for k, p in enumerate(parts)]
