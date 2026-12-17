#!/usr/bin/env python3
"""E - the real day on the multimodal network (16/12/2026): what replay_day.py (E4) and
interruptions_day.py (E5) need, with --multimodal, besides the urban buses.

Network   RSM, Cotral buses and railways, Trenitalia regional trains. Long-distance trains (Frecce,
          Intercity, Eurocity...) are left out: they need a reservation and their own fare, and with
          two stops in Rome a traveller could have used them between Tiburtina and Termini.
Truth     observed times and cancelled trains (real_day.service_modes), then the real interruptions of
          every mode (D_previsione/src/interruzioni_modi.py).
Line      'the first vehicle of the line that goes to a': for Cotral buses (one line per variant, about
          one run every two hours) and for trains it is the first vehicle of the operator that stops at
          b and then at a - what a person at the stop does.
Closures  who reaches a station closed by a published closure sees it at once (gates, signs) and learns
          the whole closure, not its end. Who is already waiting learns it when it starts; who is on board or
          at a stop where the runs end before the closed section learns it there.
          For those who read the notices, what they say (the promised end, the reopening) prevails over what
          was seen in person, from their publication; without notices the closure is believed to last.
Left behind  a Cotral bus or a train seen going by is gone: it is not offered again. Who is put off a train
          before a closed section may board the next one at the same platform. With no trip left within the
          horizon, or after a vehicle that does not come, the traveller looks again every RETRY seconds; the
          journey ends as 'too_long' three hours after the departure.
"""
from __future__ import annotations

import json
import zipfile
from collections import defaultdict
from types import SimpleNamespace

import pandas as pd

import real_day as rd

LOCAL_TRAINS = {'BUS', 'REG', 'RV', 'SFM', 'MET'}
LONG_TRAINS = {'IC', 'ICN', 'FR', 'FA', 'FB', 'EC', 'EN', 'EXP', 'FL'}


def local_train(name):
    """Is this Trenitalia service a local one? The name is '0083_REG' in the timetables up to 12/12/2026 and
    'REG' in the winter one: with the old names only, every train of 13/12 and later was left out without
    a word (found on 17/12/2026). A name never seen stops the run."""
    k = str(name).removeprefix('0083_')
    if k not in LOCAL_TRAINS | LONG_TRAINS:
        raise ValueError(f'unknown Trenitalia service: {name}')
    return k in LOCAL_TRAINS

MODI = ('bus', 'metro', 'ferrovie_cotral', 'treni', 'bus_cotral')       # 'bus': the RSM episodes of E5
NAMES = {'metro': 'metro', 'ferrovie Cotral': 'ferrovie_cotral', 'treni': 'treni', 'bus Cotral': 'bus_cotral'}
BIG = 10 ** 9
RETRY = 600                      # s between two looks when no trip is left, or after a vehicle that does not come


def network(root, urban_zip, date):
    """(network, seqmap) of the day without the long-distance trains."""
    from network import Network
    net, seqmap = rd.scheduled_multimodal(root, urban_zip, date)
    r = pd.read_csv(zipfile.ZipFile(rd.feed_files(date)['trenitalia']).open('routes.txt'), dtype=str)
    out = set('trenitalia:' + r.route_id[~r.route_short_name.map(local_train)])
    n = Network()
    n.stops = net.stops
    for t in net.trips:
        if t.route_id in out:
            del seqmap[t.trip_id]
            continue
        i = len(n.trips)
        n.trips.append(t)
        for p, c in enumerate(t.stops[:-1]):
            if c.pickup == 0:
                n.boardings[c.stop].append((i, p, c.dep))
    for f in ('urban', 'cotral_bus', 'cotral_rail', 'trenitalia'):
        if not any(t.route_id.startswith(f + ':') for t in n.trips):
            raise ValueError(f'no run of {f} on {date}: the timetable was not read correctly')
    n.stats = dict(net.stats, trips=len(n.trips), long_distance_left_out=len(net.trips) - len(n.trips))
    return n, seqmap


def sec(x):
    return None if x in (None, 'fine servizio') else int(x[:2]) * 3600 + int(x[3:5]) * 60


def line(route):
    """What a traveller waits for (see 'Line' above)."""
    f = route.split(':', 1)[0]
    return f + ':*' if f in ('cotral_bus', 'trenitalia') else route


def one_run(route):
    """A run seen not stopping says nothing about the next ones: buses and trains of different services."""
    return line(route).endswith(':*')


def run_of(trip_id):
    """The run of a trip, also when a closure split it in two (real_day.interrupt)."""
    return trip_id.removesuffix('#2')


def without(net, runs):
    """Copy of net without the given runs: they went by and the traveller is not on them."""
    from network import Network
    n = Network()
    n.stops, n.stats = net.stops, dict(net.stats)
    n.closed_calls = getattr(net, 'closed_calls', frozenset())
    for t in net.trips:
        if run_of(t.trip_id) in runs:
            continue
        i = len(n.trips)
        n.trips.append(t)
        for p, c in enumerate(t.stops[:-1]):
            if c.pickup == 0:
                n.boardings[c.stop].append((i, p, c.dep))
    return n


def load(root, date, sched, seqmap, folder=None):
    """Interruptions and notices of the day: truth (rows), ideal (the truth known from the start of each
    event), notices (what is published), precise (real_day.notices), closures (the published ones, as
    a person at the station sees them)."""
    d = folder or root / 'D_previsione/results_modi' / date
    have = {t.trip_id: t for t in sched.trips}
    V = pd.read_parquet(d / 'interruzioni.parquet')
    V = V[V.trip_id.isin(have.keys())].reset_index(drop=True)
    W, precise = rd.notices(root, date, folder)
    start = V.groupby('evento').t_s.transform('min')
    ideal = V.assign(known_s=start, end_known_s=BIG)
    closures = []
    for e in json.loads((d / 'avvisi.json').read_text(encoding='utf-8'))['avvisi_usati']:
        v = V[V.evento == e['evento']]
        if not len(v):
            continue
        routes = {have[t].route_id for t in v.trip_id}
        if (v.azione == 'soppressa').any():
            stops = {c.stop for t in set(v.trip_id) for c in have[t].stops}
        else:
            x = v[v.azione.isin(['chiusa', 'solo_discesa'])]
            stops = {have[t].stops[j].stop for t, j in position(x, have, seqmap)}
        t0, t1 = sec(e['dalle']), sec(e['alle']) or BIG
        closures.append(SimpleNamespace(id=e['evento'], routes=routes, stops=stops, t0=t0, t1=t1,
                                        known=sec(e['pubblicato']), tipo=e['tipo']))
        ideal.loc[ideal.evento == e['evento'], 'known_s'] = t0
    return SimpleNamespace(truth=V, ideal=ideal, notices=W, precise=precise, closures=closures)


def position(rows, trips, seqmap):
    pos = {}
    for t, q in zip(rows.trip_id, rows.stop_seq):
        if t not in pos:
            pos[t] = {s: j for j, s in enumerate(seqmap[t])}
        yield t, pos[t][int(q)]


def events(m, modo, sched, seqmap, from_s):
    """The interruptions of one mode as the population of E5: one row per event, with the affected runs
    {trip_id: None if the run is cancelled, else the positions closed}. Only what happens from from_s on."""
    have = {t.trip_id: t for t in sched.trips}
    V = m.truth[(m.truth.modo.map(NAMES) == modo) & (m.truth.t_s >= from_s)]
    out = []
    for ev, v in V.groupby('evento', sort=True):
        hit = {t: None for t in v.trip_id[v.azione == 'soppressa']}
        x = v[v.azione.isin(['chiusa', 'solo_discesa'])]
        for t, j in position(x, have, seqmap):
            hit.setdefault(t, {})[j] = None
        for t, a in zip(x.trip_id, x.azione):
            if a == 'solo_discesa':
                hit[t] = {j: 'out' for j in hit[t]}
        out.append(dict(evento=ev, route='+'.join(sorted({have[t].route_id for t in hit})), colpite=hit,
                        stopset=frozenset(have[t].stops[j].stop for t, p in hit.items() for j in (p or ())),
                        alert_effects='avviso' if (v.origine == 'da avviso').any() else None))
    return pd.DataFrame(out, index=range(1000, 1000 + len(out)), columns=['evento', 'route', 'colpite', 'stopset', 'alert_effects'])


def pairs(x, sched_by_id, stops, box=rd.BOX):
    """{(origin, destination): [departures two minutes before the run]} of the trips broken by event x:
    both ends on the same affected run, in the Rome area."""
    la0, la1, lo0, lo1 = box
    inside = lambda s: s in stops and la0 <= stops[s]['lat'] <= la1 and lo0 <= stops[s]['lon'] <= lo1
    out = defaultdict(list)
    for tid, closed in sorted(x.colpite.items()):
        c = sched_by_id[tid].stops
        ok = [inside(z.stop) for z in c]
        for i in range(len(c) - 1):
            if not ok[i] or c[i].pickup != 0:
                continue
            for j in range(i + 1, len(c)):
                if not ok[j] or c[j].dropoff != 0 or c[i].stop == c[j].stop:
                    continue
                if closed is None or i in closed or (j in closed and closed[j] != 'out'):
                    out[c[i].stop, c[j].stop].append(c[i].dep - 120)
    return out


def uses(plan, x):
    """The timetable plan rides an affected run: cancelled, or boarded / left at a closed stop."""
    for l in plan['legs']:
        if l['type'] == 'ride' and l['trip_id'] in x.colpite:
            c = x.colpite[l['trip_id']]
            if c is None or l['board_pos'] in c or (l['alight_pos'] in c and c[l['alight_pos']] != 'out'):
                return True
    return False


def explains(closures, route, stop, t):
    """The published closure in force at t because of which `route` does not serve `stop`."""
    return next((e for e in closures if route in e.routes and stop in e.stops and e.t0 <= t < e.t1), None)


def believed(revealed, closures, k, ideal=False):
    """What was seen in person (route, stop, time), without what a notice already explains at k: from its
    publication the notice says until when the section is closed, and it prevails. ideal: known from the start."""
    return [(r, s, t) for r, s, t in revealed
            if not any((e.t0 if ideal else e.known) <= k and r in e.routes and s in e.stops and e.t0 <= t < e.t1
                       for e in closures)]


def make_executor(base):
    """Executor of E5 (interruptions_day.Executor) with lines and closures as in the module docstring."""
    class ModeExecutor(base):
        def __init__(self, net, dirmap, original, closures):
            super().__init__(net, dirmap, original)
            idx = defaultdict(list)
            for (r, s), v in self.idx.items():
                idx[line(r), s] += v
            self.idx = {k: sorted(v) for k, v in idx.items()}
            self.times = {k: [y[0] for y in v] for k, v in self.idx.items()}
            self.closures = closures

        def ride(self, route, b, a, ready, limit, dest=None, known=None, told=frozenset()):
            s = self.original.get(b, b)
            here = [e for e in self.closures if e.id not in told and route in e.routes and s in e.stops and e.t1 > ready]
            now = next((e for e in here if e.t0 <= ready), None)
            if now:
                return dict(kind='sospesa', at=ready, stop=b, event=now)
            r = super().ride(line(route), b, a, ready, limit, dest, known)
            until = limit if r is None else r['dep'] if r['kind'] == 'ride' else r['at']
            e = min((e for e in here if e.t0 <= until), key=lambda e: e.t0, default=None)
            return r if e is None else dict(kind='sospesa', at=e.t0, stop=b, event=e)

        def broken_before(self, trip, a):
            # the run was cut: it ends here and restarts beyond the closed section, where a is
            i = self.trip_pos.get(trip.trip_id + '#2')
            return i is not None and any(c.stop == a for c in self.net.trips[i].stops)
    return ModeExecutor
