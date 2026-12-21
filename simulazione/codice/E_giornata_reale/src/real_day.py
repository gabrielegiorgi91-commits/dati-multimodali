#!/usr/bin/env python3
"""E - a real day of Rome: scheduled network vs network as it actually ran.

scheduled(date)  RSM static GTFS of that day (bus, tram, metro; Atac/Roma TPL and
                 the other RSM operators): the urban network, on which the results of E4
                 and E5 up to 16/12/2026 were computed.
scheduled_multimodal(date)  (16/12/2026) the urban network plus Cotral buses, Cotral
                 railways (Metromare, Roma-Viterbo) and Trenitalia, each with the
                 timetable valid on that day (feed_files); footpaths_multimodal links them.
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

MODE = {'0': 'tram', '1': 'metro', '2': 'rail', '3': 'bus', '11': 'bus', '12': 'rail',
        '4': 'ferry', '5': 'funicular', '6': 'funicular', '7': 'funicular'}


def mode_of(route_type) -> str:
    """Mode of a GTFS route_type, basic or extended (HSL: 701-704 bus, 109 commuter rail, 900
    light rail). Rome uses only 0, 1 and 3, so its modes are those of MODE as before 15/12/2026.
    'rail' is the guarded mode of RailGuardRouter (a change after a train needs a connector)."""
    t = str(route_type)
    if t in MODE:
        return MODE[t]
    try:
        x = int(t)
    except ValueError:
        return 'bus'
    for lo, hi, m in ((100, 199, 'rail'), (200, 299, 'bus'), (400, 499, 'metro'), (700, 899, 'bus'),
                      (900, 999, 'tram'), (1000, 1299, 'ferry'), (1300, 1499, 'funicular')):
        if lo <= x <= hi:
            return m
    return 'bus'


def _paths(root: Path):
    v = root / 'DISD_architettura_V02/legacy_v09/DISD_V09/src'
    for p in (root / 'B3_rail_guard/src', root / 'B3_mode_time/src', root / 'B3_composition/src', v,
              root / 'D_previsione/src', root / 'B3_percorsi/src'):
        if str(p) not in sys.path:
            sys.path.insert(0, str(p))


def hms(s):
    h, m, x = (int(p) for p in s.split(':'))
    return h * 3600 + m * 60 + x


def scheduled(root: Path, static_zip: Path, date: str, feed: str = 'urban', into=None, box=None):
    """Network object (V09 format) of a static GTFS for one service date (default: RSM).

    feed   prefix of the ids ('urban', 'cotral_bus', 'cotral_rail', 'trenitalia'), as in the database
    into   (network, seqmap) to extend instead of starting a new one
    box    (lat0, lat1, lon0, lon1): only trips with at least two calls inside it, kept whole, and
           only the stops they serve"""
    _paths(root)
    from network import Network, Trip, StopCall
    import citta                                   # D_previsione/src, on the path after _paths
    z = zipfile.ZipFile(static_zip)
    services = citta.active_services(z, date) - NOT_RUNNING.get((feed, date), set())   # urban: as before
    routes = pd.read_csv(z.open('routes.txt'), dtype=str)
    rmode = dict(zip(routes.route_id, routes.route_type.map(mode_of)))
    trips = pd.read_csv(z.open('trips.txt'), dtype=str)
    trips = trips[trips.service_id.isin(services)]
    # read in chunks keeping only the day's trips (15/12/2026: the HSL timetable covers months and
    # read whole took over 3 GB); same rows and order as the former single read
    keep = set(trips.trip_id)
    cols = ['trip_id', 'stop_sequence', 'stop_id', 'arrival_time', 'departure_time']
    head = pd.read_csv(z.open('stop_times.txt'), nrows=0).columns
    cols += [c for c in ('pickup_type', 'drop_off_type') if c in head]
    st = pd.concat([c[c.trip_id.isin(keep)] for c in
                    pd.read_csv(z.open('stop_times.txt'), dtype=str, usecols=cols, chunksize=1_000_000)],
                   ignore_index=True)
    for c in ('pickup_type', 'drop_off_type'):
        if c not in st:
            st[c] = '0'
    st['seq'] = st.stop_sequence.astype(int)
    st = st.sort_values(['trip_id', 'seq'])
    stops = pd.read_csv(z.open('stops.txt'), dtype=str)
    if box:
        la, lo = stops.stop_lat.astype(float), stops.stop_lon.astype(float)
        inside = set(stops.stop_id[la.between(box[0], box[1]) & lo.between(box[2], box[3])])
        hits = st[st.stop_id.isin(inside)].groupby('trip_id').size()
        st = st[st.trip_id.isin(set(hits.index[hits >= 2]))]
        stops = stops[stops.stop_id.isin(set(st.stop_id))]
    n, seqmap = into if into else (Network(), {})
    n.stops.update({feed + ':' + r.stop_id: dict(name=r.stop_name, lat=float(r.stop_lat), lon=float(r.stop_lon), feed=feed)
                    for r in stops.itertuples()})
    tmeta = trips.set_index('trip_id')
    for tid, g in st.groupby('trip_id', sort=False):
        if len(g) < 2:
            continue
        calls = [StopCall(feed + ':' + s, hms(a), hms(d), int(p or 0) if p == p else 0, int(q or 0) if q == q else 0)
                 for s, a, d, p, q in zip(g.stop_id, g.arrival_time, g.departure_time,
                                           g.pickup_type.fillna('0'), g.drop_off_type.fillna('0'))]
        rid = tmeta.route_id[tid]
        t = Trip(feed + ':' + tid, feed + ':' + rid, rmode.get(rid, 'bus'), calls)
        i = len(n.trips)
        n.trips.append(t)
        seqmap[t.trip_id] = list(g.seq)
        for p, c in enumerate(calls[:-1]):
            if c.pickup == 0:
                n.boardings[c.stop].append((i, p, c.dep))
    n.stats = dict(trips=len(n.trips), date=date)
    return n, seqmap


BOX = (41.64, 42.10, 12.22, 12.80)      # Rome area, lat0, lat1, lon0, lon1 (the same as osm_walks.BOX)
STATIC = Path.home() / 'disd_data' / 'static'
# Timetable version of the day where it is not the copy downloaded that day.
# Cotral buses: on these days Cotral replaced the timetable during the day (2/12 before the first
# position collected, the others around midday) and renumbered the trips. The version downloaded the
# day after contains every trip of the previous one (and on 7/12 711 more, 181 of them seen running):
# it is the one used; D_previsione/src/passaggi_modi.py brings to it the positions with the old ids.
COTRAL_VERSION = {'20261202': '20261203', '20261204': '20261205', '20261207': '20261208',
                  '20261209': '20261210', '20261211': '20261212', '20261214': '20261215',
                  '20261216': '20261217', '20261218': '20261219'}
# Cotral railways: collected from 3/12; its calendar covers 2/12 too (321 trips, as on 12/11).
FERRO_VERSION = {'20261202': '20261203'}
# Services to leave out although the calendar of the file says they run. 8/12/2026 (Tuesday, public
# holiday): the Cotral railways file has the holiday services and, with no exception, the weekday ones
# too (112 runs twice at the same minute). Out: the services that also run on Monday 7/12; what is left
# is the Sunday timetable plus the evening services of the nights with early closure.
# 16/12/2026 (night with early closure of the Roma-Viterbo, last trains 19:54 and 20:17): the file has the
# evening services of those nights (161_10002) and also the normal ones, 20:06-22:20. Out: the normal ones;
# what is left is the services of Monday 14/12, the same kind of night.
# 19/12 (Saturday) and 21/12 (Monday): the same kind of night (notice of romamobilita.it, post 282391) and the
# same file as on 18/12. Checked on 21/12: the normal evening services are there too, 161_10031 on both days
# and 161_10023 on 21/12 only.
NOT_RUNNING = {('cotral_rail', '20261208'): {'160_9949', '160_10033', '160_10020', '160_10024'},
               ('cotral_rail', '20261216'): {'161_10023', '161_10031'},
               ('cotral_rail', '20261219'): {'161_10031'},
               ('cotral_rail', '20261221'): {'161_10023', '161_10031'}}
# Trenitalia: weekly versions of github.com/deryclem/trenitalia-gtfs (CC BY 4.0, converted from the
# official NeTEx), (first service day, publication date). The version of 14/12 starts on 13/12
# (winter timetable). Checked on the station boards: departures at the scheduled minute, 2-14/12.
TRENITALIA_VERSIONS = (('20261130', '20261130'), ('20261207', '20261207'), ('20261213', '20261214'))


def feed_files(date: str, static_dir: Path = STATIC) -> dict:
    """{feed: GTFS file valid on `date`} of the feeds other than the urban one."""
    tv = [v for first, v in TRENITALIA_VERSIONS if first <= date]
    if not tv:
        raise ValueError(f'no Trenitalia timetable for {date}')
    f = {'cotral_bus': static_dir / f'cotral_static_gtfs_{COTRAL_VERSION.get(date, date)}.zip',
         'cotral_rail': static_dir / f'cotral_ferro_static_gtfs_{FERRO_VERSION.get(date, date)}.zip',
         'trenitalia': static_dir / f'trenitalia_static_gtfs_{tv[-1]}.zip'}
    for k, p in f.items():
        if not p.exists():
            raise FileNotFoundError(f'timetable of {k} for {date}: {p}')
    return f


def scheduled_multimodal(root: Path, urban_zip: Path, date: str, files: dict | None = None, box=BOX):
    """The urban network of scheduled() plus the trips of the other feeds that call at least twice in
    the Rome area (kept whole, so that a delay built up outside the area is not lost)."""
    n, seqmap = scheduled(root, urban_zip, date)
    count = {'urban': len(n.trips)}
    for feed, path in (files or feed_files(date)).items():
        before = len(n.trips)
        scheduled(root, path, date, feed, (n, seqmap), box)
        count[feed] = len(n.trips) - before
    n.stats = dict(trips=len(n.trips), date=date, trips_by_feed=count)
    return n, seqmap


def observations(passages: pd.DataFrame, date: str, seqmap, max_halfwidth=180, delay_range=(-1800, 5400), feed='urban'):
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
    pre = feed + ':'
    first = {k[len(pre):]: v[0] for k, v in seqmap.items() if k.startswith(pre)}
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
        obs[pre + tid][int(seq)] = (float(t) - origin, float(k) - origin)
    audit.update(passages_used=int(len(p)), trips_observed=len(obs))
    return obs, audit


CLOSED = 9                              # call where the vehicle does not stop (as interruptions_day.CLOSED)


def interrupt(net, rows, seqmap=None, known_at=None):
    """Copy of `net` with the interruptions of the modes (D_previsione/src/interruzioni_modi.py).
    rows: DataFrame (trip_id with prefix, stop_seq, azione, known_s, end_known_s)
      soppressa     the run does not exist
      chiusa        no boarding nor alighting at that call (the vehicle passes or does not get there)
      solo_discesa  no boarding
      spezza        the run ends at that call and restarts, as another run (id + '#2'), at the next
                    call that is not closed: nobody crosses the interrupted section on board
    known_at: only what is known at that moment (service-day seconds) and not yet known to be over;
    None = the truth. seqmap gives the stop_seq of every call; runs not in it are left as they are."""
    from network import Network, Trip, StopCall
    if known_at is not None:
        rows = rows[(rows.known_s <= known_at) & ~(rows.end_known_s <= known_at)]
    act = defaultdict(dict)
    gone = set(rows.trip_id[rows.azione == 'soppressa'])
    for t, q, a in zip(rows.trip_id, rows.stop_seq, rows.azione):
        if a != 'soppressa':
            act[t].setdefault(int(q), set()).add(a)
    n = Network()
    n.stops = net.stops
    done = dict(soppresse=0, chiuse=0, solo_discesa=0, spezzate=0)
    closed = set(getattr(net, 'closed_calls', ()))    # as interruptions_day.close: (trip, stop, pass number)

    def add(t):
        i = len(n.trips)
        n.trips.append(t)
        for p, c in enumerate(t.stops[:-1]):
            if c.pickup == 0:
                n.boardings[c.stop].append((i, p, c.dep))
    for t in net.trips:
        if t.trip_id in gone:
            done['soppresse'] += 1
            continue
        a = act.get(t.trip_id)
        if not a:
            add(t)
            continue
        calls, cut = [], None
        for j, (q, c) in enumerate(zip(seqmap[t.trip_id], t.stops)):
            x = a.get(q, ())
            if 'chiusa' in x:
                c = StopCall(c.stop, c.arr, c.dep, CLOSED, CLOSED)
                done['chiuse'] += 1
                closed.add((t.trip_id, c.stop, sum(y.stop == c.stop for y in t.stops[:j])))
            elif 'solo_discesa' in x:
                c = StopCall(c.stop, c.arr, c.dep, CLOSED, c.dropoff)
                done['solo_discesa'] += 1
            if 'spezza' in x:
                cut = j
            calls.append(c)
        if cut is None:
            add(Trip(t.trip_id, t.route_id, t.mode, calls))
            continue
        done['spezzate'] += 1
        k = next((j for j in range(cut + 1, len(calls)) if calls[j].dropoff != CLOSED), len(calls))
        if cut > 0:
            add(Trip(t.trip_id, t.route_id, t.mode, calls[:cut + 1]))
        if k < len(calls) - 1:
            add(Trip(t.trip_id + '#2', t.route_id, t.mode, calls[k:]))
    n.stats = dict(net.stats, interruptions=done)
    n.closed_calls = frozenset(closed)
    return n


def realized(root: Path, sched, seqmap, obs, unobserved='keep', drop_window=None, rail=None):
    """Same trips with observed times. Returns (network, per-call provenance counts).

    unobserved='keep'  a trip never observed runs on schedule (optimistic bound)
    unobserved='drop'  a never-observed BUS trip of a route that has observed trips,
                       scheduled to start inside ``drop_window`` (collector running), is
                       taken as not run (pessimistic bound: untracked vehicles count
                       as cancelled). Tram and metro keep the schedule (little or no AVL).
                       drop_window: (from, to) for the urban buses only, or {feed: (from, to)}.
    rail               trains of the day (service_modes): observed arrivals and departures, cancelled
                       trains (not run) and cancelled stops (no boarding nor alighting). Trains keep
                       their dwell times; Cotral railways and metro are never observed: schedule.
    """
    _paths(root)
    from network import Network, Trip, StopCall
    obs = {k: {s: v[0] for s, v in d.items()} for k, d in obs.items()}
    observed_routes = {t.route_id for t in sched.trips if t.trip_id in obs}
    n = Network()
    n.stops = sched.stops
    prov = defaultdict(int)
    windows = drop_window if isinstance(drop_window, dict) else {'urban': drop_window}
    for t in sched.trips:
        o = obs.get(t.trip_id)
        seqs = seqmap[t.trip_id]
        if rail and t.trip_id in rail['cancelled']:
            prov['trains_cancelled'] += 1
            prov['train_cancelled_calls'] += len(t.stops)
            continue
        w = windows.get(t.trip_id.split(':', 1)[0])
        if not o and unobserved == 'drop' and t.mode == 'bus' and t.route_id in observed_routes \
                and w and w[0] <= t.stops[0].dep <= w[1]:
            prov['trip_dropped_calls'] += len(t.stops)
            prov['trips_dropped'] += 1
            continue
        if rail and t.trip_id in rail['times']:
            new_calls = _train_calls(t, seqs, rail['times'][t.trip_id], prov)
        elif not o:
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
        if rail and t.trip_id in rail['cut']:
            cut = rail['cut'][t.trip_id]
            new_calls = [StopCall(c.stop, c.arr, c.dep, 1, 1) if q in cut else c for q, c in zip(seqs, new_calls)]
            prov['train_stops_cancelled'] += len(cut)
        i = len(n.trips)
        n.trips.append(Trip(t.trip_id, t.route_id, t.mode, new_calls))
        for q, c in enumerate(new_calls[:-1]):
            if c.pickup == 0:
                n.boardings[c.stop].append((i, q, c.dep))
    n.stats = dict(trips=len(n.trips), realized=True, unobserved=unobserved)
    return n, dict(prov)


def _train_calls(t, seqs, seen, prov):
    """Calls of a train with its observed arrivals and departures {seq: (arr, dep)}, NaN if unknown.
    Between two observed moments the delay is interpolated on the scheduled times; before the first
    and after the last it is the nearest one. Never leaves before arriving; the dwell is kept."""
    from network import StopCall
    sch = np.array([x for c in t.stops for x in (c.arr, c.dep)], float)
    val = np.array([x for q in seqs for x in seen.get(q, (np.nan, np.nan))], float)
    # the arrival at the first stop and the departure from the last one do not exist
    k = np.where(~np.isnan(val))[0]
    d = np.interp(np.arange(len(sch)), k, (val - sch)[k]) if len(k) < 2 else \
        np.interp(sch + np.arange(len(sch)) * 1e-6, (sch + np.arange(len(sch)) * 1e-6)[k], (val - sch)[k])
    out = np.maximum.accumulate(np.round(sch + d)).astype(int)
    for j, q in enumerate(seqs):
        prov['train_observed' if q in seen else 'train_propagated_before' if 2 * j < k[0] else
             'train_propagated_after' if 2 * j > k[-1] else 'train_interpolated'] += 1
    return [StopCall(c.stop, int(out[2 * j]), int(out[2 * j + 1]), c.pickup, c.dropoff) for j, c in enumerate(t.stops)]


def service_modes(root: Path, date: str, seqmap, folder: Path | None = None):
    """Observed service of Cotral buses and trains (D_previsione/src/passaggi_modi.py).
    Returns (obs, rail, audit): obs in the format of observations(), to be joined to the urban one
    (for the trains, the arrival or, at the first stop, the departure); rail for realized() and
    RealtimeFeed: times {trip: {seq: (arr, dep)}}, cancelled {trip: moment it became known},
    cut {trip: stops cancelled}."""
    import json
    d = folder or root / 'D_previsione/results_modi' / date
    obs, audit = observations(pd.read_parquet(d / 'cotral.parquet'), date, seqmap, feed='cotral_bus')
    obs = {k: v for k, v in obs.items() if k in seqmap}        # only the trips of the network (Rome area)
    p, q = pd.read_parquet(d / 'treni.parquet'), pd.read_parquet(d / 'treni_stato.parquet')
    times = defaultdict(dict)
    for tid, seq, a, b, k in zip('trenitalia:' + p.trip_id, p.stop_seq, p.arr_s, p.dep_s, p.known_s):
        if tid in seqmap:
            times[tid][int(seq)] = (a, b)
            obs.setdefault(tid, {})[int(seq)] = (float(b if np.isnan(a) else a), float(k))
    q = q.assign(tid='trenitalia:' + q.trip_id)
    q = q[q.tid.isin(seqmap.keys())]
    rail = dict(times=dict(times), cancelled=dict(zip(q.tid[q.stato == 'soppresso'], q.known_s[q.stato == 'soppresso'])),
                cut={t: set(json.loads(c)) for t, c in zip(q.tid, q.fermate_soppresse) if c != '[]'})
    nt = sum(k.startswith('trenitalia:') for k in seqmap)
    nc = sum(k.startswith('cotral_bus:') for k in seqmap)
    audit = dict(cotral=dict(audit, trips_in_network=nc, observed_in_network=sum(k.startswith('cotral_bus:') for k in obs)),
                 trains=dict(in_network=nt, observed=len(times), cancelled=len(rail['cancelled']), partly_cancelled=len(rail['cut']),
                             schedule_only=nt - len(times) - len(rail['cancelled'])))
    return obs, rail, audit


def notices(root: Path, date: str, folder: Path | None = None):
    """Published notices of the modes (D_previsione/src/avvisi_modi.py): (rows, precise). The view of a
    decision maker who reads them at minute k is interrupt(view, rows, seqmap, known_at=k): only what is
    public by k, with the end the notice promises, never the real one. precise: [(route_id, second)]
    for interruptions_day.alerts."""
    import json
    d = folder or root / 'D_previsione/results_modi' / date
    return pd.read_parquet(d / 'avvisi.parquet'), [tuple(x) for x in
                                                   json.loads((d / 'avvisi.json').read_text(encoding='utf-8'))['precisi']]


class RealtimeFeed:
    """What a real-time app knows at time tau: for every trip already observed, the
    delay at its most recent known passage, propagated unchanged to the stops ahead
    (never earlier than tau); trips not yet observed are shown on schedule.
    Only the AVL passages known by tau are used (t_known <= tau). With `rail` (service_modes) a
    train disappears from the moment its cancellation was published; trains keep their dwell."""

    def __init__(self, sched, seqmap, obs, rail=None):
        self.sched = sched
        self.cancelled = {i: rail['cancelled'][t.trip_id] for i, t in enumerate(sched.trips)
                          if t.trip_id in rail['cancelled']} if rail else {}
        self.trips = []
        for i, t in enumerate(sched.trips):
            o = obs.get(t.trip_id)
            if not o:
                continue
            pos = {s: j for j, s in enumerate(seqmap[t.trip_id])}
            if t.trip_id.startswith('trenitalia:'):      # at the first stop of a train the departure
                rows = sorted((k, pos[s], tt - (t.stops[pos[s]].dep if pos[s] == 0 else t.stops[pos[s]].arr))
                              for s, (tt, k) in o.items() if s in pos)
            else:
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
            if self.cancelled.get(i, math.inf) <= tau:     # announced as cancelled by now
                continue
            dwell = t.trip_id.startswith('trenitalia:')
            if i in shifted:
                p, d = shifted[i]
                out, last = [], -1
                for j, c in enumerate(t.stops):
                    x = c.arr + d if j <= p else max(c.arr + d, tau)
                    x = int(max(round(x), last))
                    y = x + (c.dep - c.arr if dwell else 0)
                    last = y
                    out.append(StopCall(c.stop, x, y, c.pickup, c.dropoff))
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


WALKS = 'E_giornata_reale/results_interruzioni/osm_cammini_rete.parquet'        # all the stops (osm_rete.py, 17/12/2026)
MODE_WALKS = 'E_giornata_reale/results_interruzioni/osm_cammini_modi.parquet'    # before 17/12/2026: other operators
# One interchange of two operators, 490 m apart along the streets: Porta San Paolo (Roma-Lido) and Roma Ostiense. Both
# are documented station links of the metro stop Piramide. (Cotral stop, code of the Trenitalia station)
RAIL_NODES = [('cotral_rail:RL_PORTASPAOLO', ':830008406')]
URBAN_WALKS = 'E_giornata_reale/results_interruzioni/osm_cammini.parquet'


def renamed_stations(w, stops):
    """Walks of the Trenitalia stations whose id changed. The id ends with the station code (830008404)
    and starts with a prefix that the weekly versions of the timetable change ('other', 'rail'): on
    13/12/2026 the whole line to Fiumicino, up to 12/12 Lunghezza, Ponte di Nona and Tivoli Terme. A
    served station without measured walks takes those of the same code (same coordinates, checked on
    the versions of 30/11, 7/12 and 14/12)."""
    kind = lambda s: (s.split(':TRENITALIA')[0].split('::')[-1].split(':')[0], s.rsplit(':', 1)[1])
    train = lambda s: s.startswith('trenitalia:')
    known = {s for s in {*w.stop_a, *w.stop_b} if train(s)}
    old = {kind(s): s for s in sorted(known)}
    new = defaultdict(list)
    for s in sorted(stops):
        if train(s) and s not in known and kind(s) in old:
            new[old[kind(s)]].append(s)
    if not new:
        return w
    rows = [w]
    for o, names in new.items():
        for n in names:
            rows.append(w[(w.stop_a == o) | (w.stop_b == o)].replace({'stop_a': {o: n}, 'stop_b': {o: n}}))
    return pd.concat(rows, ignore_index=True)


def footpaths_multimodal(root: Path, idx, profile: str | None = 'centrale', walks: Path | None = None, radius=400,
                         urban: bool = True, rail_change: int = 300):
    """The conditional network of the thesis on all the feeds (594 surface links, 221 station links,
    22 same-ID links) plus the walks that connect Cotral buses, Cotral railways and Trenitalia to the
    rest of the network. Rule of the added links, the one of the app "cosa succede se" (5/12/2026)
    extended to the Cotral buses: two stops of different feeds within `radius` m on foot along the
    OpenStreetMap streets, both directions, ceil(d / 1.2) + 90 s as q1. The walks of all the stops are
    in one file (src/osm_rete.py, 17/12/2026): stations are left by any of their exits. Results made before
    used osm_cammini.parquet and osm_cammini_modi.parquet (src/osm_walks.py).
    Since 17/12/2026 also two stops of the same feed: two Cotral bus stops (the two sides of a road, the
    bays of a terminal: 851 pairs with the same name within 250 m had no link) and two railway stations.
    A change between two stations takes at least `rail_change` s, the time of a change between two trains
    at the same station (train_change.py); a train and the bus that replaces it, at the same stop, too.
    RAIL_NODES are linked whatever the radius.
    urban=True (decided on 16/12/2026) links in the same way also two urban stops, which the
    conditional network almost never connects: without these links 148 of 300 random trips of 2/12
    had no route. urban=False keeps only the links between different feeds.
    The documented links keep their own times: a pair already linked is not added again.
    The added links are opaque (MACRO, as the station links): one walk per change, never chained to
    another. With chainable links a Cotral stop became a pedestrian bridge between two urban stops
    that the network keeps apart: in a first trial on 2/12, 49 of the 90 trips found only by the
    multimodal network used urban vehicles alone."""
    _paths(root)
    from composition import MACRO
    foot, anchors, kept = footpaths(root, idx, profile)
    w = pd.read_parquet(walks or root / WALKS)
    w = renamed_stations(w, idx.modes)
    node = [any(x in (a, b) and (a.endswith(y) or b.endswith(y)) for x, y in RAIL_NODES)
            for a, b in zip(w.stop_a, w.stop_b)]
    w = w[(w.osm_m <= radius) | np.array(node, bool)]
    have = {(a, e[0]) for a, v in foot.items() for e in v}
    kept = defaultdict(int, kept)

    def nodes(s):
        if s in idx.mixed:
            return [idx.id(s, m) for m in sorted(idx.modes[s])]
        return [s] if idx.modes.get(s) else []

    rail = ('trenitalia', 'cotral_rail')
    own = [(s, s, 0.) for s in idx.mixed if s.split(':', 1)[0] in rail]      # a station where a replacement bus stops
    for a, b, dm in [*zip(w.stop_a, w.stop_b, w.osm_m), *own]:
        fa, fb = a.split(':', 1)[0], b.split(':', 1)[0]
        if fa == fb and not urban:
            continue
        dt = max(math.ceil(float(dm) / 1.2) + 90, rail_change if fa in rail and fb in rail else 0)
        for x in nodes(a):
            for y in nodes(b):
                for u, v in ((x, y), (y, x)):
                    if u != v and (u, v) not in have:
                        have.add((u, v))
                        foot[u].append((v, dt, float(dm), 'candidate', MACRO))
                        kept['walk_' + '_'.join(sorted({fa, fb}))] += 1
    return foot, anchors, dict(kept)


def footpaths_city(root: Path, idx, static_zip: Path, osm_parquet: Path, city: str,
                   radius=400, station_m=150, station_s=300, same_id_s=90):
    """Walking network of another city (15/12/2026), in place of the B3 network of Rome, which
    exists only for Rome. Declared rules, not validated on the ground:
      surface   every pair of stops within `radius` m ON FOOT along the OpenStreetMap streets
                (src/osm_walks.py --city), both directions, ceil(d / 1.2) + 90 s as q1;
      station   Helsinki: the stops of one parent_station group of the GTFS (terminals, metro
                and train stations), Naples (no stations in the GTFS): stops of different modes
                within `station_m` m in a straight line; `station_s` s, as the macro links of Rome
                without modelled times, opaque (not chained to a walk);
      same ID   a stop ID served by several modes: its mode nodes linked at `same_id_s` s, as the
                22 same-ID links of Rome (there reviewed one by one, here all of them).
    Endpoints of a stop served by several modes: every mode node of it."""
    _paths(root)
    from composition import MACRO, SURFACE
    foot = defaultdict(list)
    anchors, kept = set(), defaultdict(int)

    def nodes(s):
        if s in idx.mixed:
            return [idx.id(s, m) for m in sorted(idx.modes[s])]
        return [s] if s in idx.stops and idx.modes.get(s) else []

    seen = set()

    def link(a, b, dt, d, method, what):
        for x in nodes(a):
            for y in nodes(b):
                if x != y and (x, y) not in seen:
                    seen.add((x, y))
                    foot[x].append((y, int(dt), float(d), 'candidate', method))
                    kept[what] += 1
                    if method == SURFACE:
                        anchors.update((x, y))

    w = pd.read_parquet(osm_parquet)
    w = w[w.osm_m <= radius]
    for sa, sb, dm in zip('urban:' + w.stop_a, 'urban:' + w.stop_b, w.osm_m):
        t = math.ceil(float(dm) / 1.2) + 90
        link(sa, sb, t, dm, SURFACE, 'surface_osm')
        link(sb, sa, t, dm, SURFACE, 'surface_osm')
    stops = pd.read_csv(zipfile.ZipFile(static_zip).open('stops.txt'), dtype=str)
    lat, lon = stops.stop_lat.astype(float).to_numpy(), stops.stop_lon.astype(float).to_numpy()
    sid = ('urban:' + stops.stop_id).to_numpy()

    def straight(i, j):
        la, lb = np.radians(lat[i]), np.radians(lat[j])
        h = (np.sin((lb - la) / 2) ** 2 + np.cos(la) * np.cos(lb) * np.sin(np.radians(lon[j] - lon[i]) / 2) ** 2)
        return float(2 * 6371000 * np.arcsin(np.sqrt(h)))

    if city == 'helsinki':
        # HSL writes ' ' (a space) for a stop with no parent: stripped, or 7,945 of the 8,381 stops
        # form one group and become all linked to each other at station_s (60 million links; first
        # Helsinki test in the cloud, 15/12/2026)
        par = stops.get('parent_station', pd.Series(index=stops.index, dtype=str)).fillna('').str.strip()
        for _, g in stops[par != ''].groupby(par[par != '']):
            ii = list(g.index)
            for i in ii:
                for j in ii:
                    if i != j:
                        link(sid[i], sid[j], station_s, straight(i, j), MACRO, 'station_parent')
    else:
        # pairs within station_m on a local plane, in numpy (the cloud simulator has no scipy)
        P = np.c_[np.radians(lon) * math.cos(math.radians(lat.mean())), np.radians(lat)] * 6371000
        near = []
        for i in range(len(P)):
            d2 = ((P[i + 1:] - P[i]) ** 2).sum(axis=1)
            near += [(i, i + 1 + int(j)) for j in np.where(d2 <= station_m ** 2)[0]]
        for i, j in near:
            mi, mj = idx.modes.get(sid[i], set()), idx.modes.get(sid[j], set())
            if mi and mj and mi != mj:
                d = straight(i, j)
                if d <= station_m:
                    link(sid[i], sid[j], station_s, d, MACRO, 'station_modes')
                    link(sid[j], sid[i], station_s, d, MACRO, 'station_modes')
    for s in idx.mixed:
        ms = [idx.id(s, m) for m in sorted(idx.modes[s])]
        for x in ms:
            for y in ms:
                if x != y and (x, y) not in seen:
                    seen.add((x, y))
                    foot[x].append((y, same_id_s, 0.0, 'candidate', MACRO))
                    kept['same_id'] += 1
    return foot, anchors, dict(kept)
