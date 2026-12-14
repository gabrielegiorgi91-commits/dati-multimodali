#!/usr/bin/env python3
"""E - a real day of Rome: scheduled network vs network as it actually ran.

scheduled(date)  RSM static GTFS of that day (bus, tram, metro; Atac/Roma TPL and
                 the other RSM operators). Trenitalia and Cotral are not collected for
                 the day, so the experiment is on the urban network.
realized(date)   the same trips with the times at which vehicles actually passed,
                 from the vehicle positions (D_previsione passages):
                   observed stop          observed passage time (interval midpoint)
                   between observed stops linear interpolation on scheduled times
                   before / after the observed run   scheduled time shifted by the
                                          nearest observed delay (constant propagation)
                   trip never observed    scheduled time (unknown: untracked vehicle,
                                          metro, cancelled or not equipped)
                 Every call carries a provenance flag; times are made non-decreasing.
footpaths        the conditional network of the thesis restricted to urban IDs:
                 594 surface links (q1), urban station-level links (Termini A/B, San
                 Giovanni A/C, Colosseo B/C) with the chosen time profile, same-ID modal
                 connectors. Links whose endpoints are not urban are dropped.
"""
from __future__ import annotations

import math
import sys
import zipfile
from collections import defaultdict
from pathlib import Path

import numpy as np
import pandas as pd

MODE = {'0': 'tram', '1': 'metro', '2': 'rail', '3': 'bus', '11': 'bus', '12': 'rail'}


def _paths(root: Path):
    v = root / 'DISD_architettura_V02/legacy_v09/DISD_V09/src'
    for p in (root / 'B3_rail_guard/src', root / 'B3_mode_time/src', root / 'B3_composition/src', v,
              root / 'D_previsione/src', root / 'B3_percorsi/src'):
        if str(p) not in sys.path:
            sys.path.insert(0, str(p))


def hms(s):
    h, m, x = (int(p) for p in s.split(':'))
    return h * 3600 + m * 60 + x


def scheduled(root: Path, static_zip: Path, date: str):
    """Network object (V09 format) of the RSM static GTFS for one service date."""
    _paths(root)
    from network import Network, Trip, StopCall
    z = zipfile.ZipFile(static_zip)
    cd = pd.read_csv(z.open('calendar_dates.txt'), dtype=str)
    services = set(cd[(cd.date == date) & (cd.exception_type == '1')].service_id)
    routes = pd.read_csv(z.open('routes.txt'), dtype=str)
    rmode = dict(zip(routes.route_id, routes.route_type.map(MODE).fillna('bus')))
    trips = pd.read_csv(z.open('trips.txt'), dtype=str)
    trips = trips[trips.service_id.isin(services)]
    st = pd.read_csv(z.open('stop_times.txt'), dtype=str,
                     usecols=['trip_id', 'stop_sequence', 'stop_id', 'arrival_time', 'departure_time',
                              'pickup_type', 'drop_off_type'])
    st = st[st.trip_id.isin(set(trips.trip_id))]
    st['seq'] = st.stop_sequence.astype(int)
    st = st.sort_values(['trip_id', 'seq'])
    stops = pd.read_csv(z.open('stops.txt'), dtype=str)
    n = Network()
    n.stops = {'urban:' + r.stop_id: dict(name=r.stop_name, lat=float(r.stop_lat), lon=float(r.stop_lon), feed='urban')
               for r in stops.itertuples()}
    tmeta = trips.set_index('trip_id')
    seqmap = {}
    for tid, g in st.groupby('trip_id', sort=False):
        if len(g) < 2:
            continue
        calls = [StopCall('urban:' + s, hms(a), hms(d), int(p or 0) if p == p else 0, int(q or 0) if q == q else 0)
                 for s, a, d, p, q in zip(g.stop_id, g.arrival_time, g.departure_time,
                                           g.pickup_type.fillna('0'), g.drop_off_type.fillna('0'))]
        rid = tmeta.route_id[tid]
        t = Trip('urban:' + tid, 'urban:' + rid, rmode.get(rid, 'bus'), calls)
        i = len(n.trips)
        n.trips.append(t)
        seqmap[t.trip_id] = list(g.seq)
        for p, c in enumerate(calls[:-1]):
            if c.pickup == 0:
                n.boardings[c.stop].append((i, p, c.dep))
    n.stats = dict(trips=len(n.trips), date=date)
    return n, seqmap


def observations(passages: pd.DataFrame, date: str, seqmap, max_halfwidth=180, delay_range=(-1800, 5400)):
    """{trip_id: {stop_seq: (t_obs, t_known)}} in service-day seconds. t_known = end of
    the observation interval, i.e. the snapshot at which the passage became known.

    Quality rules (counted in the audit):
      first stop     dropped: STOPPED_AT at the terminus is logged on arrival during the
                     layover, not at departure (median 'delay' there -4.4 min on 2/12)
      delay range    a trip with any passage outside delay_range (default -30/+90 min)
                     is treated as unobserved: probable vehicle-trip mismatch
    """
    from delays import service_day_epoch
    origin = service_day_epoch(date)
    p = passages[(passages.start_date == date) & (passages.delay_halfwidth_s <= max_halfwidth)]
    first = {k[len('urban:'):]: v[0] for k, v in seqmap.items()}
    is_first = p.stop_seq.to_numpy() == p.trip_id.map(first).to_numpy()
    bad = set(p.loc[(p.delay_s < delay_range[0]) | (p.delay_s > delay_range[1]), 'trip_id'])
    audit = dict(passages=int(len(p)), first_stop_dropped=int(is_first.sum()), trips_out_of_range=len(bad),
                 passages_of_those_trips=int(p.trip_id.isin(bad).sum()))
    p = p[~is_first & ~p.trip_id.isin(bad)].copy()
    # Stops passed between the same two snapshots share one interval: spread them inside
    # it in stop order instead of giving all of them the midpoint (no zero-time hops).
    g = p.groupby(['trip_id', 't_lo', 't_hi']).stop_seq
    rank, size = g.rank(method='first') - 1, g.transform('size')
    spread = (size > 1) & (p.t_hi > p.t_lo)
    p.loc[spread, 't_obs'] = p.t_lo + (rank + .5) / size * (p.t_hi - p.t_lo)
    audit['passages_spread_in_interval'] = int(spread.sum())
    obs = defaultdict(dict)
    for tid, seq, t, k in zip(p.trip_id, p.stop_seq, p.t_obs, p.t_hi):
        obs['urban:' + tid][int(seq)] = (float(t) - origin, float(k) - origin)
    audit.update(passages_used=int(len(p)), trips_observed=len(obs))
    return obs, audit


def realized(root: Path, sched, seqmap, obs, unobserved='keep', drop_window=None):
    """Same trips with observed times. Returns (network, per-call provenance counts).

    unobserved='keep'  a trip never observed runs on schedule (optimistic bound)
    unobserved='drop'  a never-observed BUS trip of a route that has observed trips,
                       scheduled to start inside ``drop_window`` (collector running), is
                       taken as not run (pessimistic bound: untracked vehicles count
                       as cancelled). Tram and metro keep the schedule (little or no AVL).
    """
    _paths(root)
    from network import Network, Trip, StopCall
    obs = {k: {s: v[0] for s, v in d.items()} for k, d in obs.items()}
    observed_routes = {t.route_id for t in sched.trips if t.trip_id in obs}
    n = Network()
    n.stops = sched.stops
    prov = defaultdict(int)
    for t in sched.trips:
        o = obs.get(t.trip_id)
        seqs = seqmap[t.trip_id]
        if not o and unobserved == 'drop' and t.mode == 'bus' and t.route_id in observed_routes \
                and drop_window[0] <= t.stops[0].dep <= drop_window[1]:
            prov['trip_dropped_calls'] += len(t.stops)
            prov['trips_dropped'] += 1
            continue
        if not o:
            new_calls = t.stops
            prov['trip_unobserved_calls'] += len(t.stops)
        else:
            sch = np.array([c.arr for c in t.stops], float)
            known = np.array([seqs[j] in o for j in range(len(seqs))])
            val = np.array([o.get(seqs[j], np.nan) for j in range(len(seqs))])
            idx = np.where(known)[0]
            out = np.empty(len(seqs))
            for j in range(len(seqs)):
                if known[j]:
                    out[j] = val[j]
                    prov['observed'] += 1
                elif j < idx[0]:
                    out[j] = sch[j] + (val[idx[0]] - sch[idx[0]])
                    prov['propagated_before'] += 1
                elif j > idx[-1]:
                    out[j] = sch[j] + (val[idx[-1]] - sch[idx[-1]])
                    prov['propagated_after'] += 1
                else:
                    k = np.searchsorted(idx, j)
                    a, b = idx[k - 1], idx[k]
                    w = (sch[j] - sch[a]) / (sch[b] - sch[a]) if sch[b] > sch[a] else 0.5
                    out[j] = val[a] + w * (val[b] - val[a])
                    prov['interpolated'] += 1
            out = np.maximum.accumulate(np.round(out))
            new_calls = [StopCall(c.stop, int(x), int(x), c.pickup, c.dropoff) for c, x in zip(t.stops, out)]
        i = len(n.trips)
        n.trips.append(Trip(t.trip_id, t.route_id, t.mode, new_calls))
        for q, c in enumerate(new_calls[:-1]):
            if c.pickup == 0:
                n.boardings[c.stop].append((i, q, c.dep))
    n.stats = dict(trips=len(n.trips), realized=True, unobserved=unobserved)
    return n, dict(prov)


class RealtimeFeed:
    """What a real-time app knows at time tau: for every trip already observed, the
    delay at its most recent known passage, propagated unchanged to the stops ahead
    (never earlier than tau); trips not yet observed are shown on schedule.
    Only the AVL passages known by tau are used (t_known <= tau)."""

    def __init__(self, sched, seqmap, obs):
        self.sched = sched
        self.trips = []
        for i, t in enumerate(sched.trips):
            o = obs.get(t.trip_id)
            if not o:
                continue
            pos = {s: j for j, s in enumerate(seqmap[t.trip_id])}
            rows = sorted((k, pos[s], tt - t.stops[pos[s]].arr) for s, (tt, k) in o.items() if s in pos)
            if rows:
                self.trips.append((i, np.array([r[0] for r in rows]), [r[1] for r in rows], [r[2] for r in rows]))
        self.span = np.array([(t.stops[0].dep, t.stops[-1].arr) for t in sched.trips])

    def view(self, tau, before=1800, after=7200):
        """Network of the trips overlapping [tau - before, tau + after] as seen at tau."""
        from network import Network, Trip, StopCall
        keep = np.where((self.span[:, 1] >= tau - before) & (self.span[:, 0] <= tau + after))[0]
        shifted = {}
        for i, known, posl, dl in self.trips:
            k = np.searchsorted(known, tau, side='right')
            if k == 0:
                continue
            j = int(np.argmax(posl[:k]))         # furthest stop known to be passed
            shifted[i] = (posl[j], dl[j])
        n = Network()
        n.stops = self.sched.stops
        for i in keep:
            t = self.sched.trips[i]
            if i in shifted:
                p, d = shifted[i]
                out, last = [], -1
                for j, c in enumerate(t.stops):
                    x = c.arr + d if j <= p else max(c.arr + d, tau)
                    x = int(max(round(x), last))
                    last = x
                    out.append(StopCall(c.stop, x, x, c.pickup, c.dropoff))
                t = Trip(t.trip_id, t.route_id, t.mode, out)
            q = len(n.trips)
            n.trips.append(t)
            for z, c in enumerate(t.stops[:-1]):
                if c.pickup == 0:
                    n.boardings[c.stop].append((q, z, c.dep))
        n.stats = dict(trips=len(n.trips), realtime_at=tau)
        return n


def footpaths(root: Path, idx, profile: str | None = 'centrale'):
    # q1 links are keyed by the original stop IDs, as in C1 load_context.
    """Urban part of the conditional network (see module docstring)."""
    _paths(root)
    from composition import MACRO, SURFACE
    q = pd.read_csv(root / 'B3_5_7/results/walk_time_sensitivity_594.csv')
    m = pd.read_csv(root / 'B3_5_7/results/macro_exploratory_edges.csv')
    s = pd.read_csv(root / 'B3_mode_time/results/shared_id_candidate_review_1062.csv')
    s = s[s.exploratory_eligible]
    times = None
    if profile:
        t = pd.read_csv(root / 'B3_percorsi/results/modelled_transfer_times.csv')
        times = {(a, b): int(x) for a, b, x in zip(t.from_stop_id, t.to_stop_id, t[f't_{profile}_s'])}
    foot = defaultdict(list)
    anchors = set(q.from_stop_id) | set(q.to_stop_id)
    kept = defaultdict(int)
    for x in q.itertuples():
        if x.from_stop_id in idx.original or x.from_stop_id in idx.mixed:
            if not (x.to_stop_id in idx.original or x.to_stop_id in idx.mixed):
                continue
            foot[x.from_stop_id].append((x.to_stop_id, math.ceil(x.distance_m / 1.2) + 90, x.distance_m, 'candidate', SURFACE))
            kept['surface'] += 1
    for x in m.itertuples():
        try:
            a, b = idx.id(x.from_stop_id, x.from_mode), idx.id(x.to_stop_id, x.to_mode)
        except (ValueError, KeyError):
            kept['macro_dropped'] += 1
            continue
        dt = times[(x.from_stop_id, x.to_stop_id)] if times else 300
        foot[a].append((b, dt, x.gtfs_coordinate_distance_proxy_m, 'candidate', MACRO))
        kept['macro'] += 1
    for x in s.itertuples():
        if x.from_node in idx.stops and x.to_node in idx.stops:
            foot[x.from_node].append((x.to_node, 90, 0, 'candidate', MACRO))
            kept['same_id'] += 1
    return foot, anchors, dict(kept)
