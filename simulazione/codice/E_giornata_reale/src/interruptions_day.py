#!/usr/bin/env python3
"""E - real interruptions of 2/12/2026 and the value of the alerts as Rome publishes them.

Truth: the realized network of the day (real_day.realized, bound 'keep') where the vehicles
of an interrupted line and direction pass a stop without stopping (pickup/drop-off forbidden,
code CLOSED) only inside that stop's own gap measured by D2 (interruption_gaps.parquet, strictly
between the two observed passages that bound it), and never at a call the GPS saw served
(`--truth gaps`, default since 10/12/2026). Before, every stop of the episode was closed for the
whole episode window [earliest gap start, latest gap end] (`--truth episode`): on a moving gap
(missed runs travelling along the line) that closed stops for about twice their real gap and
closed ~1,500 observed passages.

Episodes (16/12/2026): the strong episodes contradicted by the positions of their missing runs
(D_previsione/src/episodi_gps.py) are left out of the truth, of the decision makers' knowledge and of
the estimated durations (`--episodi non_smentiti`, default for Rome). `confermati` keeps only those where
a missing run is seen going elsewhere; `tutti` is the E5 of the thesis up to 15/12/2026. Episode numbers do
not change with the choice. Other cities: not judged, `tutti`.

Execution of a plan (fixed 14/12/2026). A plan names a line, not a vehicle: the traveller takes
the first vehicle of the line, except one whose call at the boarding or alighting stop the view
that made the plan closed (the same (trip, stop) calls, not the same time windows, since the
view's feed times can differ from the true ones); if every vehicle left is one of those, the
first that comes (before, the ideal alert, planning the bus after
the closure, boarded the one before and was carried past). A traveller carried past a closed
stop is still on board: the new plan may keep the same vehicle, with no transfer buffer at that
stop (before, the buffer lost the vehicle and, on a sparse line, left no plan: 'stranded').

Physical observation (all decision makers): a traveller waiting for line L at stop b who
sees a vehicle of L pass without stopping learns "L does not stop at b"; one on board whose
alighting stop is skipped is carried to the next stop where the vehicle stops and learns
"L does not stop at a". Each observation triggers a decision epoch; the learned closure is
believed to persist (end unknown).

Decision makers (all re-optimize at every stop on the real-time AVL view of real_day):
  solo_orario      timetable view, re-plans only after a physical observation (reference)
  gps              no alerts
  gps_avviso_linea the alerts actually published, route level (264 of 268 on 2/12 name only
                   the line): while an alert is visible and in its active period, the
                   alerted line is avoided altogether - the only use of a line-level alert
                   that does not invent which stops are affected
  gps_fermate      each interrupted stop known from the start of its own closure window, end
                   unknown (believed closed for good) until the reopening is observed, i.e. a
                   vehicle seen serving the stop again (known_closures; fixed 11/12/2026: before,
                   every stop of the episode was known from the episode start and never reopened,
                   which with --truth gaps meant knowing future closures and ignoring the GPS)
  gps_fermate_fine interrupted stops and when each is closed known (ideal alert): the truth
                   windows with --truth gaps, the episode window with --truth episode
  gps_fermate_mediana  as gps_fermate, but a known stop closure is believed to end at the
                   conditional median of its duration given how long it has lasted (point forecast,
                   revised at every decision; Kaplan-Meier on the stop gaps of the OTHER episodes)
  gps_fermate_soglia   as gps_fermate, with the threshold rule of thesis ch. 3 (wait or divert): when
                   the best plan with the line back would use a known closed line, it compares on a
                   5-min grid up to 2 h the arrival diverting at theta (closure persisting) and the
                   arrival leaving at the reopening f, with the same Kaplan-Meier distribution of f
                   conditioned on the elapsed time, and waits at the stop up to the optimal theta
                   (or until the reopening is seen) or diverts now. Declared simplifications: the
                   closed stops of a line reopen together; waiting only at a stop; the tail of the
                   distribution beyond 2 h is placed at the last grid point (as in E_durata)
  oracolo          earliest arrival on the truth

Requests are targeted: travellers whose timetable plan boards or alights the interrupted
line at an interrupted stop while that stop is closed (--truth gaps; with --truth episode, at an
interrupted stop, as in the earlier E5).

Other cities (15/12/2026): with DISD_CITTA=helsinki|napoli (D_previsione/src/citta.py) the
timetable, the D results and the walks are those of the city, and the walking network is
real_day.footpaths_city (OSM walks within 400 m on foot, station and same-ID links) instead of
the B3 network of Rome; the walks around the interrupted stops and every other rule are Rome's.
Pass --from-h explicitly there (the default 10:45 is Rome's 2/12 collector gap). Rome: Episodes before 10:45 are excluded (they
end at the collector gap 9:30-10:30 and may be artifacts of it).
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import random
import sys
import time
import zipfile
from bisect import bisect_left
from collections import OrderedDict, defaultdict
from functools import partial
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
import real_day as rd  # noqa: E402

CLOSED = 9
BIG = 10 ** 9
POLICIES = ('solo_orario', 'gps', 'gps_avviso_linea', 'gps_fermate', 'gps_fermate_fine',
            'gps_fermate_mediana', 'gps_fermate_soglia')
SOGLIA_STEP, SOGLIA_N = 300, 24                 # threshold grid: 5 min up to 2 h
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'D_previsione/src'))
from duration_rule import DurationRule  # noqa: E402


def close(net, rules, dirmap, drop_routes=frozenset(), keep=frozenset()):
    """Copy of ``net`` where calls matching a rule cannot be used, and trips of
    ``drop_routes`` are removed. rule = (route, direction or None, stops, t0, t1).
    ``keep``: (trip_id, call index) never closed (calls the GPS saw served).
    The copy records ``closed_calls``: the (trip_id, stop, k) calls this call closed, k = how many
    earlier calls of the same trip stop at that stop (0 for the first pass). The pass number keeps
    apart the two calls of a loop trip at the same stop: closing the first must not make the second,
    open one look closed (15/12/2026: line 908, trip passing VINOVO/BEINASCO closed at 15:03 and
    open at 15:18)."""
    from network import Network, Trip, StopCall
    by_route = defaultdict(list)
    for r in rules:
        by_route[r[0]].append(r)
    n = Network()
    n.stops = net.stops
    closed_calls = set(getattr(net, 'closed_calls', ()))      # those already closed by real_day.interrupt
    for t in net.trips:
        if t.route_id in drop_routes:
            continue
        rr = by_route.get(t.route_id)
        if rr:
            d = dirmap.get(t.trip_id)
            calls, changed, seen = [], False, defaultdict(int)
            for j, c in enumerate(t.stops):
                k = seen[c.stop]
                seen[c.stop] += 1
                if (t.trip_id, j) not in keep and any(
                        (r[1] is None or r[1] == d) and c.stop in r[2] and r[3] <= c.arr <= r[4] for r in rr):
                    calls.append(StopCall(c.stop, c.arr, c.dep, CLOSED, CLOSED))
                    closed_calls.add((t.trip_id, c.stop, k))
                    changed = True
                else:
                    calls.append(c)
            if changed:
                t = Trip(t.trip_id, t.route_id, t.mode, calls)
        q = len(n.trips)
        n.trips.append(t)
        for z, c in enumerate(t.stops[:-1]):
            if c.pickup == 0:
                n.boardings[c.stop].append((q, z, c.dep))
    n.stats = dict(net.stats, closed_rules=len(rules), dropped_routes=len(drop_routes))
    n.closed_calls = frozenset(closed_calls)
    return n


class Executor:
    """Real execution on the truth, with physical observation of skipped stops."""

    def __init__(self, net, dirmap=None, original=None):
        self.net = net
        self.dirmap = dirmap or {}
        self.original = original or {}
        idx = defaultdict(list)
        for ti, t in enumerate(net.trips):
            for pos, c in enumerate(t.stops[:-1]):
                idx[(t.route_id, c.stop)].append((c.dep, ti, pos))
        self.idx = {k: sorted(v) for k, v in idx.items()}
        self.times = {k: [x[0] for x in v] for k, v in self.idx.items()}
        self.trip_pos = {t.trip_id: i for i, t in enumerate(net.trips)}

    def ride(self, route, b, a, ready, limit, dest=None, known=None):
        """Board `route` at b, planned alighting a. `dest`: the traveller's final destination; a
        traveller on board never rides past it when the vehicle actually stops there (it is seen).
        `known`: the (trip_id, stop) calls closed in the view that made the plan; a vehicle whose
        call at b or at a is among them is not boarded (the decision maker already knows it will
        not let the traveller on or off there). Calls, not time windows: the view closed them on
        its own (feed) times, which can differ from the true ones. Knowledge only chooses among
        the vehicles: if every vehicle left is known closed, the traveller takes the first one
        that comes (the view can be wrong: the ideal alert closes calls the GPS saw served)."""
        r = self._ride(route, b, a, ready, limit, known)
        if r is None and known:
            r = self._ride(route, b, a, ready, limit)
        if dest is None or dest == a or r is None or r['kind'] != 'ride':
            return r
        tr = self.net.trips[self.trip_pos[r['trip']]]
        pos = next(i for i, c in enumerate(tr.stops) if c.stop == b and c.dep == r['dep'])
        end = next(i for i in range(pos + 1, len(tr.stops)) if tr.stops[i].stop == r['stop'] and tr.stops[i].arr == r['arr'])
        m = next((m for m in range(pos + 1, end) if tr.stops[m].stop == dest and tr.stops[m].dropoff == 0
                  and tr.stops[m].arr > r['dep']), None)
        if m is None:
            return r
        return dict(kind='ride', dep=r['dep'], arr=tr.stops[m].arr, stop=dest, trip=r['trip'], off_at_destination=a)

    def broken_before(self, trip, a):
        return False

    def known_closed(self, trip, call, known):
        # the call as the view recorded it: (trip, original stop, pass number at that stop)
        o = lambda x: self.original.get(x.stop, x.stop)
        s = o(trip.stops[call])
        k = sum(1 for x in trip.stops[:call] if o(x) == s)
        return (trip.trip_id, s, k) in known

    def _ride(self, route, b, a, ready, limit, known=None):
        key = (route, b)
        if key not in self.idx:
            return None
        for dep, ti, pos in self.idx[key][bisect_left(self.times[key], ready):]:
            if dep > limit:
                return None
            tr = self.net.trips[ti]
            j = next((j for j in range(pos + 1, len(tr.stops)) if tr.stops[j].stop == a), None)
            if j is None:
                if self.broken_before(tr, a):             # its run ends before the closed section (multimodal)
                    return dict(kind='no_reach', at=dep, stop=b, skipped=a, trip=tr.trip_id)
                continue                                  # this vehicle does not go to a
            if known and (self.known_closed(tr, pos, known) or self.known_closed(tr, j, known)):
                continue                                  # known not to serve b or a: wait for the next
            cb = tr.stops[pos]
            if cb.pickup == CLOSED:
                return dict(kind='skip_board', at=dep, stop=b, trip=tr.trip_id)
            if cb.pickup != 0:
                continue
            ca = tr.stops[j]
            if ca.arr <= dep:
                continue
            if ca.dropoff == 0:
                return dict(kind='ride', dep=dep, arr=ca.arr, stop=a, trip=tr.trip_id)
            if ca.dropoff == CLOSED:                        # carried past the planned stop
                k = next((k for k in range(j + 1, len(tr.stops)) if tr.stops[k].dropoff == 0), None)
                if k is not None:
                    return dict(kind='ride', dep=dep, arr=tr.stops[k].arr, stop=tr.stops[k].stop, trip=tr.trip_id,
                                skipped=a, skipped_at=ca.arr)
                # the closure runs to the end of the trip (the vehicle ends its run before a):
                # the traveller gets off at the last stop still served, or, if there is none
                # after b, sees at b that the vehicle does not reach a. Either way it is an
                # observation; it is never a silent wait for a later vehicle.
                m = next((m for m in range(j - 1, pos, -1) if tr.stops[m].dropoff == 0), None)
                if m is not None and tr.stops[m].arr > dep:
                    return dict(kind='ride', dep=dep, arr=tr.stops[m].arr, stop=tr.stops[m].stop, trip=tr.trip_id,
                                skipped=a, skipped_at=tr.stops[m].arr)
                return dict(kind='no_reach', at=dep, stop=b, skipped=a, trip=tr.trip_id)
        return None


EPISODI = {'tutti': None, 'non_smentiti': ('confermato', 'non verificabile'), 'confermati': ('confermato',)}


def episodes(res, origin, from_h, which='tutti'):
    """Strong episodes of the day from hour `from_h`. `which` (EPISODI): those kept by the GPS verdict of
    D_previsione/src/episodi_gps.py. The index is the number among all the strong ones, so that an
    episode has the same number whatever `which` is."""
    e = pd.read_parquet(res / 'interruption_episodes.parquet')
    e = e[e.evidence == 'forte'].copy()
    e['s'], e['e'] = e.start - origin, e.end - origin
    e = e[(e.s >= from_h * 3600) & (e.s < 30 * 3600)].reset_index(drop=True)   # this service day only
    e['stopset'] = e.stops.map(lambda s: frozenset('urban:' + x for x in json.loads(s)))
    e['route'] = 'urban:' + e.route_id
    if EPISODI[which] is None:
        return e
    f = res / 'episodi_gps.parquet'
    if not f.exists():
        raise SystemExit(f'{f} missing: run D_previsione/src/episodi_gps.py, or pass --episodi tutti')
    key = ['route_id', 'direction_id', 'start', 'end']
    v = pd.read_parquet(f).set_index(key).giudizio
    e['giudizio'] = [v.get(k) for k in e[key].itertuples(index=False, name=None)]
    if e.giudizio.isna().any():
        raise SystemExit(f'{f} does not judge every strong episode: run episodi_gps.py again')
    return e[e.giudizio.isin(EPISODI[which])].copy()


def gap_windows(res, origin, ep):
    """Per episode, the D2 gaps that form it: [(stop, t0, t1)] in service-day seconds, strictly
    inside the gap (t0 = a + 1, t1 = b - 1; a, b = the observed passages bounding it). Gaps are
    merged into an episode when they overlap, so the gaps of the same route and direction that
    overlap the episode window are exactly its gaps."""
    g = pd.read_parquet(res / 'interruption_gaps.parquet')
    out = []
    for x in ep.itertuples():
        y = g[(g.route_id == x.route_id) & (g.direction_id == x.direction_id) & (g.b >= x.start) & (g.a <= x.end)
              & ('urban:' + g.stop_id).isin(x.stopset)]
        out.append([('urban:' + s, a - origin + 1, b - origin - 1) for s, a, b in zip(y.stop_id, y.a, y.b)])
    missing = [i for i, w in enumerate(out) if {s for s, *_ in w} != ep.stopset.iloc[i]]
    if missing:
        raise ValueError(f'episodi senza vuoti per tutte le fermate: {missing}')
    return out


def known_closures(ep, k):
    """What `gps_fermate` knows at minute k (service-day seconds), from the truth windows
    ep.windows = [(stop, t0, t1)]: a stop is known closed once its own window has started
    (t0 <= k), with unknown end (BIG) while it lasts; after t1 the reopening has been seen (the
    first served passage is at t1 + 1), so the stop is known closed only for [t0, t1]. Nothing
    here is from after k."""
    return [(x.route, x.direction_id, frozenset([s]), t0, t1 if t1 < k else BIG)
            for x in ep.itertuples() for s, t0, t1 in x.windows if t0 <= k]


def known_closures_detail(ep, k):
    """Same knowledge as known_closures, with the episode index and whether the end is still
    unknown at k (active: the reopening has not been seen yet)."""
    return [(ei, x.route, x.direction_id, s, t0, t1, not t1 < k)
            for ei, x in ep.iterrows() for s, t0, t1 in x.windows if t0 <= k]


def stop_gap_durations(res, origin, ep):
    """Per episode index: [(duration s, right-censored)] of its stop gaps (b - a), left-censored
    gaps excluded (start not observed). Same matching as gap_windows."""
    g = pd.read_parquet(res / 'interruption_gaps.parquet')
    out = {}
    for ei, x in ep.iterrows():
        y = g[(g.route_id == x.route_id) & (g.direction_id == x.direction_id) & (g.b >= x.start) & (g.a <= x.end)
              & ('urban:' + g.stop_id).isin(x.stopset) & ~g.left_censored]
        out[ei] = [(int(b - a), bool(rc)) for a, b, rc in zip(y.a, y.b, y.right_censored)]
    return out


def leave_one_out_rules(durs):
    """{episode: DurationRule estimated on the stop gaps of all the OTHER episodes} (None if no
    complete duration is left): a decision on an episode never uses that episode's own durations."""
    out = {}
    for ei in durs:
        d = [x for ej, v in durs.items() if ej != ei for x in v]
        try:
            out[ei] = DurationRule([t for t, _ in d], [c for _, c in d], 0.5, source=f'loo-{ei}')
        except ValueError:
            out[ei] = None
    return out


def pooled_rule(dirs, exclude_day, which='tutti'):
    """DurationRule estimated on the stop gaps of the strong episodes of OTHER service days
    (estimation days; each folder is a D_previsione output named YYYYMMDD). The simulated day is
    never among them, so no decision uses durations of the day being tested."""
    from delays import service_day_epoch
    d, used = [], []
    for res in dirs:
        sd = Path(res).name
        if not (len(sd) == 8 and sd.isdigit()):
            raise SystemExit(f'--durations-from: {res} is not a folder named YYYYMMDD')
        if sd == exclude_day:
            raise SystemExit(f'--durations-from: {sd} is the simulated day itself')
        o = service_day_epoch(sd)
        e = episodes(Path(res), o, 0, which)
        v = [x for xs in stop_gap_durations(Path(res), o, e).values() for x in xs]
        used.append(dict(day=sd, episodes=len(e), stop_gaps=len(v), censored=sum(c for _, c in v)))
        d += v
    rule = DurationRule([t for t, _ in d], [c for _, c in d], 0.5, source='days-' + '+'.join(u['day'] for u in used))
    return rule, dict(days=used, stop_gaps=len(d), censored=rule.n_censored,
                      median_min=None if rule.remaining_end(0) is None else round(rule.remaining_end(0) / 60, 1))


def believed_closures(ep, k, rules):
    """gps_fermate_mediana at k: known closures (known_closures_detail); an active one is believed to
    end at the conditional median of the duration given the time elapsed since its start (BIG when
    the data say nothing beyond it). Uses only t0 <= k and the other episodes' durations."""
    out = []
    for ei, route, d, s, t0, t1, active in known_closures_detail(ep, k):
        if not active:
            out.append((route, d, frozenset([s]), t0, t1))
            continue
        r = rules.get(ei)
        rem = None if r is None else r.remaining_end(k - t0 + 1)   # elapsed since a = t0 - 1
        # known closed at k: believed closed at least through the next minute (a stop seen closed
        # now is never believed open in the same minute)
        out.append((route, d, frozenset([s]), t0, BIG if rem is None else max(t0 + rem - 2, k + 120)))
    return out


def conditional_grid(rule, elapsed, step=SOGLIA_STEP, n=SOGLIA_N):
    """Distribution of the end on the grid now + j*step, given the closure has lasted `elapsed` s:
    pmf[j] = P(end in (j-1, j] steps), sf[j] = P(still closed after j steps); pmf[0] = 0. The tail
    sf[n] (still closed at the end of the grid) is NOT placed on the last point: a reopening beyond
    the grid is not believed to come at its end (that would favour waiting). None if the estimate
    gives no survival at `elapsed`."""
    s0 = rule.survival(elapsed)
    if s0 <= 0:
        return None
    sf = np.array([rule.survival(elapsed + j * step) / s0 for j in range(n + 1)])
    pmf = np.zeros(n + 1)
    pmf[1:] = sf[:-1] - sf[1:]
    return pmf, sf


def threshold_choice(adet, aend, pmf, sf):
    """Thesis eq. J on the grid: J[0] = divert now; J[j] = sum_{i<=j} pmf[i] aend[i] + sf[j] adet[j]
    (wait up to step j, divert then if still closed), also at the last step: waiting is bounded by
    the grid. Unreachable arrivals are inf. Returns (argmin j, J); ties go to the earliest step."""
    adet, aend = np.asarray(adet, float), np.asarray(aend, float)
    n = len(pmf) - 1
    with np.errstate(invalid='ignore'):
        cum = np.cumsum(np.where(pmf > 0, pmf * aend, 0.0))
        tail = np.where(sf > 0, sf * adet, 0.0)
    J = cum + tail
    J[0] = adet[0]
    return int(np.argmin(J)), J


def served_calls(res, date, seqmap):
    """(trip_id, call index) with any observed passage, whatever its precision."""
    p = pd.read_parquet(res / 'observed_passages.parquet', columns=['trip_id', 'start_date', 'stop_seq'])
    p = p[p.start_date == date]
    pos = {k: {q: j for j, q in enumerate(v)} for k, v in seqmap.items()}
    out = set()
    for t, q in zip('urban:' + p.trip_id, p.stop_seq):
        j = pos.get(t, {}).get(int(q))
        if j is not None:
            out.add((t, j))
    return frozenset(out)


def alerts(res, origin, precise=()):
    """Visible, active, route-level alerts: list of (route, visible_from, visible_to, periods).
    precise (real_day.notices): [(route, second)] when a notice that says what is closed on that line became
    public. From then on it replaces the generic alert whose active period contains it (a station closed
    does not mean that the whole metro line is to be avoided)."""
    a = pd.read_parquet(res / 'alert_episodes.parquet')
    out = []
    for x in a.itertuples():
        routes = [d['route_id'] for d in json.loads(x.informed) if 'route_id' in d]
        per = [(p[0] - origin, p[1] - origin) for p in json.loads(x.active_periods or '[]')] or [(-BIG, BIG)]
        v0, v1 = x.first_seen.timestamp() - origin, x.last_seen.timestamp() - origin
        for r in routes:
            said = [s for q, s in precise if q == 'urban:' + r]
            if not any(p0 - 300 <= s <= p1 for s in said for p0, p1 in per):
                out.append(('urban:' + r, v0, v1, per))
                continue
            for p0, p1 in per:                     # each period ends with the first precise notice in it
                t = min((s for s in said if p0 - 300 <= s <= p1), default=BIG)
                if v0 < t:
                    out.append(('urban:' + r, v0, min(v1, t - 1), [(p0, p1)]))
    return out


def hhmm(t):
    t = int(t)
    return f'{t // 3600:02d}:{t // 60 % 60:02d}'


INFO = {'solo_orario': "sull'orario programmato", 'gps': 'sulle posizioni dei veicoli',
        'gps_avviso_linea': 'sulle posizioni dei veicoli e sugli avvisi di linea pubblicati',
        'gps_fermate': 'sulle posizioni dei veicoli e sulle fermate interrotte'}


def explain(pol, res, name, x, reference=None):
    """Italian text explaining each decision of one traveller, built only from the decision log:
    trigger (departure, arrival at a stop, physical observation), plan, predicted arrival and the
    information used. ``reference``: the first decision of a less informed decision maker at the
    same instant, to say why the recommendation differs from it."""
    line = lambda r: r.split(':', 1)[1]

    def plan(legs):
        out, walk = [], None
        for ty, r, f, t, dp, ar in legs:
            if ty == 'walk':
                walk = (walk[0], t, walk[2], ar) if walk else (f, t, dp, ar)
                continue
            if walk:
                out.append(f'a piedi da {name(walk[0])} a {name(walk[1])}')
                walk = None
            out.append(f'linea {line(r)} da {name(f)} ({hhmm(dp)}) a {name(t)} ({hhmm(ar)})')
        if walk:
            out.append(f'a piedi da {name(walk[0])} a {name(walk[1])} ({(walk[3] - walk[2]) // 60} min)')
        return '; '.join(out)

    text, prev = [], None
    for d in res.get('decisions', []):
        seen = [e for e in res.get('events', []) if prev is not None and prev['at'] < e[3] <= d['at']]
        if prev is None:
            why = 'Partenza'
        elif seen:
            k, r, s, t = seen[-1]
            why = (f'Il mezzo della linea {line(r)} arrivato alle {hhmm(t)} non arriva fino a {name(s)}'
                   if k == 'non_arriva' else
                   f'Il mezzo della linea {line(r)} non ha fermato a {name(s)} alle {hhmm(t)}'
                   + (f': sei stato portato fino a {name(d["where"])}' if k == 'saltata_discesa' else ''))
        else:
            why = f'Arrivo a {name(d["where"])}'
        s = f'{hhmm(d["at"])} -- {why}. Consiglio: {plan(d["legs"])}. Arrivo previsto {hhmm(d["arrival"])}'
        if prev is not None and hhmm(d['arrival']) != hhmm(prev['arrival']):
            s += f' (prima {hhmm(prev["arrival"])})'
        s += f'. Basato {INFO[d["view"]]}'
        if d['view'] != pol:
            s += ' (nessuna alternativa con le chiusure note: si attende la linea)'
        if prev is None and reference is not None and reference['legs'] != d['legs']:
            # only what this decision maker knew: a line-level alert does not say which stops
            used = sorted({line(r) for ty, r, *_ in reference['legs'] if ty == 'ride'})
            hit = sorted({name(st) for ty, r, f, t, dp, ar in reference['legs'] if ty == 'ride' and r == x.route
                          for st in (f, t) if st in x.stopset})
            if pol == 'gps_avviso_linea':
                because = (f'usa la linea {", ".join(used)}, che ha un avviso attivo; '
                           "l'avviso non dice dove, quindi la linea viene evitata")
            elif hit:
                because = f'scende o sale a {", ".join(hit)}, fermata della linea {line(x.route)} interrotta dalle {hhmm(x.s)}'
            else:
                because = 'con questa informazione arriva più tardi'
            s += f'. Perché non il piano senza questa informazione ({plan(reference["legs"])}): {because}'
        text.append(s + '.')
        prev = d
    return text


def scale_test(a, ep, T, sched, view, K, S_full):
    """N travellers hit by the interruptions active at the busiest minute of the day, all waiting at
    a stop upstream of an interrupted stop, with random destinations 2-8 km away. Their continuations
    are computed (i) one search per traveller, (ii) one search per distinct stop serving all the
    destinations of the travellers there. The two must give identical arrivals."""
    rng = random.Random(a.seed)
    starts = sorted(set(int(s) for s in ep.s))
    active = lambda t: int(((ep.s <= t) & (ep.e > t)).sum())
    tau = max(starts, key=active) // 60 * 60 + 60
    n_active = active(tau)
    t0 = time.perf_counter()
    r = view('gps_fermate', tau, [])
    t_view = time.perf_counter() - t0
    # origins: stops 1-12 positions before the first interrupted stop, on trips of the interrupted
    # line and direction that reach it in the next 30 minutes
    by_route = defaultdict(list)
    for t in sched.trips:
        by_route[t.route_id].append(t)
    origins = []
    for x in ep[(ep.s <= tau) & (ep.e > tau)].itertuples():
        for t in by_route.get(x.route, ()):
            p = next((j for j, c in enumerate(t.stops) if c.stop in x.stopset and tau <= c.arr <= tau + 1800), None)
            if p:
                origins += [c.stop for c in t.stops[max(0, p - 12):p] if c.dep >= tau and c.stop in T.stops]
    ids = sorted(s for s, b in T.boardings.items() if len(b) >= 40 and 'lat' in T.stops.get(s, {}))  # served stops
    lat = np.radians([T.stops[s]['lat'] for s in ids])
    lon = np.radians([T.stops[s]['lon'] for s in ids])
    travellers = []
    while len(travellers) < a.scale:
        o = rng.choice(origins)
        la, lo = math.radians(T.stops[o]['lat']), math.radians(T.stops[o]['lon'])
        dist = 2 * 6371000 * np.arcsin(np.sqrt(np.sin((lat - la) / 2) ** 2 +
                                               math.cos(la) * np.cos(lat) * np.sin((lon - lo) / 2) ** 2))
        ok = np.where((dist >= 2000) & (dist <= 8000))[0]
        if len(ok):
            travellers.append((o, ids[int(rng.choice(list(ok)))]))
    if a.scale_diag:
        return scale_diag(a, tau, travellers, T, r, view('gps', tau, []), S_full, K)
    # (i) one search per traveller
    t0 = time.perf_counter()
    single = []
    for o, d in travellers:
        r.K = K
        single.append(r.route_many(o, tau, [d])[d].get('arrival_sec'))
    t_single = time.perf_counter() - t0
    # (ii) one search per distinct stop
    groups = defaultdict(list)
    for o, d in travellers:
        groups[o].append(d)
    t0 = time.perf_counter()
    res = {}
    for o, ds in groups.items():
        r.K = K
        res[o] = r.route_many(o, tau, ds)
    t_group = time.perf_counter() - t0
    grouped = [res[o][d].get('arrival_sec') for o, d in travellers]
    # Ladder of answers: the decision maker never answers "nothing". Each level only for the
    # travellers the previous levels left without a route, one search per distinct stop.
    #  1 route on the decision maker's view (closures believed to last)
    #  2 fallback: the plain GPS view, i.e. wait for the line (as in the experiment)
    #  3 walk to / from stops within 400 m of origin and destination, closures still known
    #  4 wide search: walking links between any two stops within 400 m, horizon 4 h, closures known
    #  5 no public transport: straight-line walking distance, stated as such
    solve, dist_from, sids = make_solver(T, tau, K, a.osm_near)
    ladder, pending = [], [(o, d) for (o, d), v in zip(travellers, grouped) if v is None]
    ladder.append(dict(level=1, answer='route on the view', travellers=len(travellers) - len(pending),
                       seconds=round(t_group, 1)))
    t0 = time.perf_counter()
    wide = a.wide_view(tau)
    t_wide_build = time.perf_counter() - t0
    for lvl, name, rr, kw in ((2, 'fallback: wait for the line', view('gps', tau, []), {}),
                              (3, 'walk to nearby stops (400 m)', r, dict(access=400, egress=400)),
                              (4, 'wide search (walks 400 m everywhere, 4 h)', wide, dict(horizon=4 * 3600))):
        t0 = time.perf_counter()
        got = solve(rr, pending, **kw) if pending else {}
        pending = [p for p in pending if got.get(p) is None]
        ladder.append(dict(level=lvl, answer=name, travellers=sum(v is not None for v in got.values()),
                           seconds=round(time.perf_counter() - t0, 1)))
    ladder[-1]['build_s'] = round(t_wide_build, 1)
    walk_km = [float(dist_from(o)[sids.index(d)]) / 1000 for o, d in pending]
    ladder.append(dict(level=5, answer='no public transport within 4 h: walk (straight line)',
                       travellers=len(pending), km=[round(x, 2) for x in walk_km]))
    return dict(minute=hhmm(tau), interruptions_active=n_active, travellers=len(travellers),
                distinct_stops=len(groups), found=sum(v is not None for v in single),
                identical_arrivals=single == grouped,
                build_view_s=round(t_view, 2),
                one_search_per_traveller_s=round(t_single, 1),
                one_search_per_stop_s=round(t_group, 1),
                ladder=ladder, ladder_total_s=round(sum(x.get('seconds', 0) + x.get('build_s', 0) for x in ladder), 1),
                walks_levels_3_4='OSM streets (src/osm_walks.py)' if a.walk_osm else 'straight line',
                note='travellers waiting at stops; single process; laptop of the author')


def make_solver(T, tau, K, osm=None):
    """Search from each origin with optional access walks (seeds at stops within `access` m) and
    egress walks (the destination reached from any stop within `egress` m). Walks: ceil(d / 1.2 m/s)
    + 90 s, as the q1 surface links, with d measured on the OSM streets when `osm` is given
    (stop -> [(stop, metres)], src/osm_walks.py), in a straight line otherwise. One search per
    distinct origin."""
    from network import Label
    ids = [s for s in T.stops if 'lat' in T.stops[s]]
    lat = np.radians([T.stops[s]['lat'] for s in ids])
    lon = np.radians([T.stops[s]['lon'] for s in ids])

    def dist_from(s):
        la, lo = math.radians(T.stops[s]['lat']), math.radians(T.stops[s]['lon'])
        return 2 * 6371000 * np.arcsin(np.sqrt(np.sin((lat - la) / 2) ** 2 +
                                               math.cos(la) * np.cos(lat) * np.sin((lon - lo) / 2) ** 2))

    near_cache = {}

    def near(s, radius):
        if (s, radius) not in near_cache and osm is not None:
            near_cache[s, radius] = [(y, math.ceil(dm / 1.2) + 90) for y, dm in osm.get(s, ())
                                     if dm <= radius and 'lat' in T.stops.get(y, {})]
        if (s, radius) not in near_cache:
            dd = dist_from(s)
            near_cache[s, radius] = [(ids[j], math.ceil(float(dd[j]) / 1.2) + 90)
                                     for j in np.where((dd <= radius) & (dd > 0))[0]]
        return near_cache[s, radius]

    def solve(rr, pairs, k=K, horizon=None, access=0, egress=0):
        h0 = rr.H
        if horizon:
            rr.H = horizon
        got = {}
        try:
            for o, ds in groupby_origin(pairs).items():
                rr.K = k
                seeds = {o: Label(o, tau)}
                for y, w in (near(o, access) if access else ()):
                    seeds.setdefault(y, Label(y, tau + w, Label(o, tau),
                                              dict(type='walk', **{'from': o, 'to': y}, departure=tau, arrival=tau + w,
                                                   status='candidate', method='access_walk')))
                targets = {d: [(d, 0)] + (near(d, egress) if egress else []) for d in ds}
                allt = list(dict.fromkeys(y for v in targets.values() for y, _ in v))
                out = rr.route_from_seeds(o, tau, allt, seeds)
                for d in ds:
                    arr = [out[y]['arrival_sec'] + w for y, w in targets[d] if out[y].get('arrival_sec') is not None]
                    got[o, d] = min(arr) if arr else None
        finally:
            rr.H = h0
            rr.K = K
        return got

    return solve, dist_from, ids


def scale_diag(a, tau, travellers, T, r_dss, r_gps, S_full, K):
    """Why do some travellers get no route? For those without one on the decision maker's view,
    relax one rule at a time on the timetable (no perturbation): more boardings, longer horizon,
    walking from the last stop to the destination (egress), walking from the origin to nearby stops
    (access). Walks: straight-line distance, ceil(d / 1.2 m/s) + 90 s, as the q1 surface links."""
    solve, dist_from, ids = make_solver(T, tau, K, a.osm_near)
    t0 = time.perf_counter()
    base = solve(r_dss, travellers)
    t_dss = time.perf_counter() - t0
    miss = [p for p in travellers if base[p] is None]
    found = lambda g: sum(v is not None for v in g.values())
    res = dict(minute=hhmm(tau), travellers=len(travellers), found_dss_view=len(travellers) - len(miss),
               seconds_dss_view=round(t_dss, 1), not_found=len(miss), recovered_among_not_found={})
    for name, rr, kw in (('gps_view_fallback', r_gps, {}),
                         ('timetable', S_full, {}),
                         ('timetable_K8', S_full, dict(k=8)),
                         ('timetable_horizon_4h', S_full, dict(horizon=4 * 3600)),
                         ('timetable_egress_400m', S_full, dict(egress=400)),
                         ('timetable_egress_800m', S_full, dict(egress=800)),
                         ('timetable_access_egress_400m', S_full, dict(access=400, egress=400)),
                         ('dss_view_access_egress_400m', r_dss, dict(access=400, egress=400)),
                         ('timetable_walk_400m_everywhere', a.walk_everywhere(400), {}),
                         ('timetable_walk_400m_everywhere_4h', a.walk_everywhere(400), dict(horizon=4 * 3600)),
                         ('dss_view_egress_400m_all', r_dss, dict(egress=400, all=True))):
        t0 = time.perf_counter()
        pairs = travellers if kw.pop('all', False) else miss
        g = solve(rr, pairs, **kw)
        res.setdefault('recovered_among_not_found' if pairs is miss else 'all_travellers', {})[name] = dict(
            found=found(g), of=len(pairs), seconds=round(time.perf_counter() - t0, 1))
    dmiss = [float(dist_from(o)[ids.index(d)]) for o, d in miss]
    res['not_found_straight_line_km'] = dict(median=round(float(np.median(dmiss)) / 1000, 2),
                                             max=round(max(dmiss) / 1000, 2)) if dmiss else None
    res['not_found_distinct_destinations'] = len(set(d for _, d in miss))
    res['not_found_distinct_origins'] = len(set(o for o, _ in miss))
    return res


def viz_export(a, ep, T, rT, sched, run, dirmap, K):
    """Data for the interactive page: for every traveller of the chosen episodes, the four decision
    makers re-run exactly as in the experiment (same `run`), with their decisions, explanations,
    physical observations and executed legs, plus stop coordinates and the geometry of every ride
    (the stop sequence of the vehicle actually taken). Nothing here changes the results."""
    rows = pd.read_csv(a.out / 'interruption_requests.csv')
    want = [int(v) for v in a.viz.split(',')]
    P = ('solo_orario', 'gps', 'gps_avviso_linea', 'gps_fermate')
    by_route = defaultdict(list)
    for t in T.trips:
        by_route[t.route_id].append(t)
    sched_route = defaultdict(list)
    for t in sched.trips:
        sched_route[t.route_id].append(t)
    used = {}

    def info(s):
        m = T.stops.get(s) if 'lat' in T.stops.get(s, {}) else sched.stops.get(s, {})
        return m

    def sid(s):
        m = info(s)
        if 'lat' not in m:
            return None
        used[s] = dict(name=m.get('name', s), lat=round(m['lat'], 6), lon=round(m['lon'], 6))
        return s

    def ride_path(route, f, t, t0=None, t1=None):
        best = None
        for tr in by_route.get(route, ()):
            st = [c.stop for c in tr.stops]
            for i, c in enumerate(tr.stops):
                if c.stop != f or (t0 is not None and c.dep != t0):
                    continue
                if t in st[i + 1:]:
                    j = st.index(t, i + 1)
                    if t1 is None or tr.stops[j].arr == t1:
                        return [s for s in (sid(x) for x in st[i:j + 1]) if s]
                    best = best or [s for s in (sid(x) for x in st[i:j + 1]) if s]
        return best or [s for s in (sid(f), sid(t)) if s]

    def legs(seq, exact):
        out = []
        for ty, r, f, t, t0, t1 in seq:
            sid(f), sid(t)
            path = ride_path(r, f, t, t0 if exact else None, t1 if exact else None) if ty == 'ride' else \
                [s for s in (sid(f), sid(t)) if s]
            out.append(dict(type=ty, route=(r or '').replace('urban:', '') or None, frm=f, to=t,
                            t0=int(t0), t1=int(t1), path=path))
        return out

    episodes, travellers = [], []
    for ei in want:
        x = ep.loc[ei]
        line = None
        for tr in sched_route.get(x.route, ()):
            if dirmap.get(tr.trip_id) == x.direction_id and any(c.stop in x.stopset and x.s - 600 <= c.arr <= x.e for c in tr.stops):
                line = [s for s in (sid(c.stop) for c in tr.stops) if s]
                break
        episodes.append(dict(id=int(ei), route=x.route.replace('urban:', ''), start=int(x.s), end=int(x.e),
                             interrupted=[s for s in (sid(s) for s in sorted(x.stopset)) if s], line=line or [],
                             alert_on_line=bool(isinstance(x.alert_effects, str))))
        for row, rq in rows[rows.episode == ei].iterrows():
            o, d, t0 = rq.origin, rq.destination, int(rq.depart)
            sid(o), sid(d)
            rT.K = K
            orc = rT.route_many(o, t0, [d])[d]
            oracle = [dict(type=l['type'], route=(l.get('route_id') or '').replace('urban:', '') or None, frm=l['from'],
                           to=l['to'], t0=int(l['departure']), t1=int(l['arrival']),
                           path=ride_path(l['route_id'], l['from'], l['to'], l['departure'], l['arrival'])
                           if l['type'] == 'ride' else [s for s in (sid(l['from']), sid(l['to'])) if s])
                      for l in orc.get('legs', [])]
            pols, runs = {}, {}
            name = lambda s: (T.stops.get(s) or sched.stops.get(s) or {}).get('name', s)
            for pol in P:
                res = runs[pol] = run(pol, o, d, t0)
                ref = runs['gps']['decisions'][0] if pol in ('gps_avviso_linea', 'gps_fermate') else None
                pols[pol] = dict(
                    status=res['status'], arrival=res.get('arrival'),
                    explanation=explain(pol, res, name, x, ref),
                    executed=legs(res.get('trail', []), True),
                    observations=[dict(kind=k, route=r.replace('urban:', ''), stop=sid(s) or s, t=int(t))
                                  for k, r, s, t in res.get('events', [])],
                    decisions=[dict(at=int(dd['at']), where=sid(dd['where']) or dd['where'], predicted=int(dd['arrival']),
                                    plan=legs(dd['legs'], False)) for dd in res.get('decisions', [])])
            travellers.append(dict(row=int(row), episode=int(ei), origin=o, destination=d, depart=t0,
                                   oracle_arrival=int(orc['arrival_sec']) if orc.get('arrival_sec') else None,
                                   oracle=oracle, policies=pols))
            print(f'viz row {row} ep {ei}', {p: v['arrival'] for p, v in pols.items()}, flush=True)
    # faint background: every stop within the bounding box of what is drawn, 500 m margin
    lat = [v['lat'] for v in used.values()]
    lon = [v['lon'] for v in used.values()]
    bg = []
    for e in episodes:
        ss = set(e['line']) | set(e['interrupted'])
        for tv in travellers:
            if tv['episode'] != e['id']:
                continue
            ss |= {tv['origin'], tv['destination']}
            for p in tv['policies'].values():
                for l in p['executed']:
                    ss |= set(l['path'])
            for l in tv['oracle']:
                ss |= set(l['path'])
        la = [used[s]['lat'] for s in ss if s in used]
        lo = [used[s]['lon'] for s in ss if s in used]
        box = (min(la) - .0045, max(la) + .0045, min(lo) - .006, max(lo) + .006)
        e['bbox'] = [round(v, 5) for v in box]
        e['background'] = [[round(m['lat'], 5), round(m['lon'], 5)] for m in sched.stops.values()
                           if 'lat' in m and box[0] <= m['lat'] <= box[1] and box[2] <= m['lon'] <= box[3]]
    out = dict(date=f'{a.date[:4]}-{a.date[4:6]}-{a.date[6:]}', source='E_giornata_reale/src/interruptions_day.py --viz', stops=used,
               episodes=episodes, travellers=travellers,
               note=f'Simulazione sulla rete realizzata del {int(a.date[6:])}/{int(a.date[4:6])} (passaggi GPS); interruzioni rilevate dal GPS; '
                    'cammini locali modellati (400 m). Coordinate GTFS, linee disegnate come sequenze di fermate.')
    (a.out / 'viz_interruzioni.json').write_text(json.dumps(out, ensure_ascii=False, separators=(',', ':')),
                                                encoding='utf-8')
    print('viz written', len(travellers), 'travellers', len(used), 'stops', flush=True)


def groupby_origin(pairs):
    g = defaultdict(list)
    for o, d in pairs:
        g[o].append(d)
    return g


def click_test(a, ep, T, view, K):
    """Free clicks for a live demonstration: random points (not stops) 2-8 km apart, at the minute
    with most interruptions active. Each point reaches every served stop within 400 m on foot
    (straight line, ceil(d / 1.2 m/s) + 90 s, as the q1 links), and the destination point is reached
    from every served stop within 400 m. Searched on (1) the decision maker's view, which keeps the
    conditional network's documented walking links only, and (2) the wide view (level 4 of the
    ladder: walks of up to 400 m between any two stops), with the usual 2 h horizon. Reports how many
    are served, the search times and how often walking all the way (same formula) is faster.
    Diagnostic only: nothing here changes the results of the experiments."""
    from network import Label
    rng = random.Random(a.seed)
    ids = sorted(s for s, b in T.boardings.items() if len(b) >= 40 and 'lat' in T.stops.get(s, {}))
    lat = np.radians([T.stops[s]['lat'] for s in ids])
    lon = np.radians([T.stops[s]['lon'] for s in ids])

    def dist(la, lo):                                   # radians -> metres to every served stop
        return 2 * 6371000 * np.arcsin(np.sqrt(np.sin((lat - la) / 2) ** 2 +
                                               math.cos(la) * np.cos(lat) * np.sin((lon - lo) / 2) ** 2))

    def jitter(s):                                      # a click within 250 m of a served stop
        r, th = 250 * math.sqrt(rng.random()), rng.random() * 2 * math.pi
        la = math.radians(T.stops[s]['lat']) + r * math.cos(th) / 6371000
        return la, math.radians(T.stops[s]['lon']) + r * math.sin(th) / (6371000 * math.cos(la))

    starts = sorted(set(int(s) for s in ep.s))
    active = lambda t: int(((ep.s <= t) & (ep.e > t)).sum())
    tau = max(starts, key=active) // 60 * 60 + 60
    t0 = time.perf_counter()
    views = {'vista_dss': view('gps_fermate', tau, [])}
    t_view = time.perf_counter() - t0
    t0 = time.perf_counter()
    views['vista_ampia'] = a.wide_view(tau)
    t_wide = time.perf_counter() - t0
    pairs = []
    while len(pairs) < a.click_test:
        o, d = jitter(rng.choice(ids)), jitter(rng.choice(ids))
        do = dist(*o)
        la, lo = d
        od = float(2 * 6371000 * math.asin(math.sqrt(math.sin((la - o[0]) / 2) ** 2 +
                                                       math.cos(o[0]) * math.cos(la) * math.sin((lo - o[1]) / 2) ** 2)))
        if 2000 <= od <= 8000:
            pairs.append((o, d, od))
    rows = []
    for o, d, od in pairs:
        row = dict(km=round(od / 1000, 2), walk_min=round(od / 1.2 / 60, 1))
        do, dd = dist(*o), dist(*d)
        for name, rr in views.items():
            near_o = [(ids[j], math.ceil(float(do[j]) / 1.2) + 90) for j in np.where(do <= 400)[0] if ids[j] in rr.net.stops]
            near_d = [(ids[j], math.ceil(float(dd[j]) / 1.2) + 90) for j in np.where(dd <= 400)[0] if ids[j] in rr.net.stops]
            if not near_o or not near_d:
                row[name] = dict(status='no_stop_within_400m')
                continue
            seeds = {s: Label(s, tau + w) for s, w in near_o}
            rr.K = K
            t0 = time.perf_counter()
            out = rr.route_from_seeds(near_o[0][0], tau, [s for s, _ in near_d], seeds)
            sec = time.perf_counter() - t0
            arr = [out[s]['arrival_sec'] + w for s, w in near_d if out[s].get('arrival_sec') is not None]
            row[name] = dict(status='found' if arr else 'none', seconds=round(sec, 2),
                             minutes=round((min(arr) - tau) / 60, 1) if arr else None)
        rows.append(row)
    q = lambda v: dict(median=round(float(np.median(v)), 2), p90=round(float(np.quantile(v, .9)), 2),
                       max=round(float(np.max(v)), 2)) if v else None
    summary = dict(minute=hhmm(tau), interruptions_active=active(tau), clicks=len(rows),
                   build_s=dict(vista_dss=round(t_view, 1), vista_ampia=round(t_wide, 1)))
    for name in views:
        got = [r[name] for r in rows]
        found = [g for g, r in zip(got, rows) if g['status'] == 'found']
        summary[name] = dict(found=len(found), none=sum(g['status'] == 'none' for g in got),
                             no_stop_within_400m=sum(g['status'] == 'no_stop_within_400m' for g in got),
                             seconds=q([g['seconds'] for g in got if 'seconds' in g]),
                             minutes=q([g['minutes'] for g in found]),
                             walking_faster=sum(g['minutes'] > r['walk_min'] for g, r in zip(got, rows) if g['status'] == 'found'))
    summary['walk_min'] = q([r['walk_min'] for r in rows])
    res = dict(summary=summary, clicks=rows, note='laptop of the author, single process')
    (a.out / 'dss_clic_libero.json').write_text(json.dumps(res, indent=1), encoding='utf-8')
    print(json.dumps(summary, indent=1), flush=True)


def demo(a, ep, T, rT, S_full, sched, feed, timetable, view, run, router, proj, close, dirmap, K, t_start):
    """(1) Time single decisions of the central decision maker; (2) trace one real request
    decision by decision, for the explanation chapter. Nothing here changes the results."""
    out = {}
    if a.click_test:
        return click_test(a, ep, T, view, K)
    if a.scale:
        out['scale'] = scale_test(a, ep, T, sched, view, K, S_full)
        print(json.dumps(out['scale'], indent=1), flush=True)
    if a.timing:
        rng = random.Random(a.seed)
        stops = sorted(s for s, b in T.boardings.items() if len(b) >= 40)
        full, build, onview = [], [], []
        for i in range(a.timing):
            o, d = rng.sample(stops, 2)
            tau = rng.randrange(11 * 3600, int(14.5 * 3600), 60) + i      # distinct minutes: no cache
            S_full.K = K
            t0 = time.perf_counter()
            S_full.route_many(o, tau, [d])
            full.append(time.perf_counter() - t0)
            t0 = time.perf_counter()
            r = router(proj(close(feed.view(tau, after=a.plan_horizon + 1800), [], dirmap)))
            build.append(time.perf_counter() - t0)
            t0 = time.perf_counter()
            r.route_many(o, tau, [d])
            onview.append(time.perf_counter() - t0)
        q = lambda v: dict(median_s=round(float(np.median(v)), 3), p90_s=round(float(np.quantile(v, .9)), 3),
                           max_s=round(float(np.max(v)), 3))
        out['timing'] = dict(decisions=a.timing, trips_full_day=len(sched.trips),
                             route_one_request_full_timetable=q(full),
                             build_realtime_view_once_per_refresh=q(build),
                             route_one_request_on_realtime_view=q(onview),
                             machine=f'laptop of the author, single thread, Python {sys.version.split()[0]} prototype')
        print(json.dumps(out['timing'], indent=1), flush=True)
    if a.demo is not None:
        rq = pd.read_csv(a.out / 'interruption_requests.csv').iloc[a.demo]
        name = lambda s: (T.stops.get(s) or sched.stops.get(s) or {}).get('name', s)
        x = ep.loc[int(rq.episode)]
        trace = dict(request=dict(origin=name(rq.origin), destination=name(rq.destination), depart=hhmm(rq.depart),
                                  oracle_arrival=hhmm(rq.oracolo)),
                     episode=dict(route=x.route, direction=str(x.direction_id), start=hhmm(x.s), end=hhmm(x.e),
                                  stops=sorted(name(s) for s in x.stopset)), policies={})
        runs = {}
        for pol in ('solo_orario', 'gps', 'gps_avviso_linea', 'gps_fermate'):
            res = runs[pol] = run(pol, rq.origin, rq.destination, int(rq.depart))
            ref = runs['gps']['decisions'][0] if pol in ('gps_avviso_linea', 'gps_fermate') else None
            trace['policies'][pol] = dict(
                status=res['status'], arrival=hhmm(res['arrival']) if res.get('arrival') else None,
                arrival_sec=res.get('arrival'),
                explanation=explain(pol, res, name, x, ref),
                executed=[(ty, r, name(f), name(t), int(t0), int(t1)) for ty, r, f, t, t0, t1 in res.get('trail', [])],
                observations=[(k, r, name(s), hhmm(t)) for k, r, s, t in res.get('events', [])],
                decisions=[dict(at=hhmm(dd['at']), where=name(dd['where']), view=dd['view'],
                                predicted_arrival=hhmm(dd['arrival']),
                                legs=[(ty, r, name(f), name(t), hhmm(dp), hhmm(ar)) for ty, r, f, t, dp, ar in dd['legs']])
                           for dd in res.get('decisions', [])])
        trace['request'].update(depart_sec=int(rq.depart), oracle_sec=int(rq.oracolo))
        trace['episode'].update(start_sec=int(x.s), end_sec=int(x.e))
        out['trace'] = trace
        for pol, v in trace['policies'].items():
            print('\n' + pol, v['arrival'], *v['explanation'], sep='\n  ')
    if a.viz:
        viz_export(a, ep, T, rT, sched, run, dirmap, K)
        return
    path = a.out / (f'dss_demo_{a.demo}.json' if a.demo is not None else 'dss_scala.json')
    if path.exists():                                  # keep the other part (timing or trace) of an earlier run
        out = {**json.loads(path.read_text(encoding='utf-8')), **out}
    path.write_text(json.dumps(out, indent=1, ensure_ascii=False), encoding='utf-8')


def walk_time(dt, dist, v, v0=1.2):
    """Walking time of one link at speed v (m/s), from its time `dt` at the model speed v0.
    Links built as ceil(d / v0) + 90 are recomputed exactly from the distance; any other link
    (station macro transfers, fixed times) keeps 90 s and scales the rest by v0 / v; links of
    90 s or less (same stop under two ids) do not change."""
    if v == v0 or dt <= 90:
        return dt
    if math.isfinite(dist) and dist > 0 and dt == math.ceil(dist / v0) + 90:
        return math.ceil(dist / v) + 90
    return 90 + math.ceil((dt - 90) * v0 / v)


def scale_foot(foot, v, v0=1.2):
    return defaultdict(list, {s: [(e[0], walk_time(e[1], e[2], v, v0)) + tuple(e[2:]) for e in es]
                              for s, es in foot.items()})


def parse_shard(s):
    """'K/N' -> (K, N) with 1 <= K <= N."""
    k, n = (int(x) for x in s.split('/'))
    if not 1 <= k <= n:
        raise argparse.ArgumentTypeError(f'slice {s}: need 1 <= K <= N')
    return k, n


def shard_bounds(total, k, n):
    """Contiguous block [lo, hi) of slice k of n over `total` ordered travellers; the blocks of
    k = 1..n cover 0..total exactly once. Contiguous (not every n-th traveller) so consecutive
    travellers keep sharing the cached router views, as in the whole run."""
    return (k - 1) * total // n, k * total // n


def shard_suffix(shard):
    return f'_fetta{shard[0]}di{shard[1]}' if shard else ''


def summarize(df):
    """Per-policy summary of a table of simulated travellers (the 'summary' of the report)."""
    ok = df[(df[[p + '_status' for p in POLICIES]] == 'arrived').all(axis=1)]
    summ = dict(requests=len(df), common=len(ok), episodes_with_requests=int(df.episode.nunique()))
    for pol in POLICIES:
        lost = (ok[pol] - ok.oracolo) / 60
        summ[pol] = dict(arrived=int((df[pol + '_status'] == 'arrived').sum()),
                         failures=df.loc[df[pol + '_status'] != 'arrived', pol + '_status'].value_counts().to_dict(),
                         lost_vs_oracle_mean_min=round(float(lost.mean()), 2),
                         lost_vs_oracle_median_min=round(float(lost.median()), 2),
                         share_equal_oracle=round(float((lost == 0).mean()), 3),
                         share_with_physical_observation=round(float((df[pol + '_observations'] > 0).mean()), 3))
    return summ


def peak_memory_mb():
    """Peak resident memory of this process (Windows: PeakWorkingSetSize; elsewhere ru_maxrss)."""
    try:
        import ctypes
        from ctypes import wintypes

        class PMC(ctypes.Structure):
            _fields_ = [('cb', wintypes.DWORD), ('PageFaultCount', wintypes.DWORD)] + \
                       [(n, ctypes.c_size_t) for n in ('PeakWorkingSetSize', 'WorkingSetSize', 'QuotaPeakPagedPoolUsage',
                                                       'QuotaPagedPoolUsage', 'QuotaPeakNonPagedPoolUsage',
                                                       'QuotaNonPagedPoolUsage', 'PagefileUsage', 'PeakPagefileUsage')]
        c = PMC()
        c.cb = ctypes.sizeof(c)
        k = ctypes.WinDLL('kernel32')
        k.GetCurrentProcess.restype = wintypes.HANDLE
        f = ctypes.WinDLL('psapi').GetProcessMemoryInfo
        f.argtypes = [wintypes.HANDLE, ctypes.POINTER(PMC), wintypes.DWORD]
        f(k.GetCurrentProcess(), ctypes.byref(c), c.cb)
        return round(c.PeakWorkingSetSize / 2 ** 20)
    except (AttributeError, OSError):
        import resource
        return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--root', type=Path, required=True)
    ap.add_argument('--out', type=Path, required=True)
    ap.add_argument('--date', default='20261202')
    ap.add_argument('--d-results', type=Path, help='folder with the D_previsione outputs '
                    '(default: <root>/D_previsione/results, the 2/12 run)')
    ap.add_argument('--from-h', type=float, default=10.75)
    ap.add_argument('--per-episode', type=int, default=6)
    ap.add_argument('--seed', type=int, default=20261202)
    ap.add_argument('--plan-horizon', type=int, default=7200)
    ap.add_argument('--limit-episodes', type=int)
    ap.add_argument('--demo', type=int, help='row of interruption_requests.csv to trace decision by decision')
    ap.add_argument('--timing', type=int, default=0, help='number of random decisions to time')
    ap.add_argument('--scale', type=int, default=0, help='travellers hit at the same minute (scalability test)')
    ap.add_argument('--viz', help='comma-separated episode ids: export data for the interactive page')
    ap.add_argument('--count-only', action='store_true',
                    help='only count why candidate requests were kept or discarded (selection audit)')
    ap.add_argument('--scale-diag', action='store_true',
                    help='with --scale: only explain the travellers without a route (relaxing one rule at a time)')
    ap.add_argument('--walk-radius', type=float, default=400,
                    help='modelled local walks around interrupted stops, metres (sensitivity)')
    ap.add_argument('--walk-osm', type=Path, default=Path(__file__).resolve().parents[1] / 'results_interruzioni/osm_cammini.parquet',
                    help='parquet of src/osm_walks.py: walks of the ladder levels 3-4 measured on OSM streets (default)')
    ap.add_argument('--walk-straight', action='store_true',
                    help='ladder levels 3-4 with straight-line walks, as before 4/12/2026 (reproduction only)')
    ap.add_argument('--click-test', type=int, default=0,
                    help='random free clicks (points, not stops) for the live demo: served share and search time')
    ap.add_argument('--requests-from', type=Path,
                    help='reuse the requests of an earlier interruption_requests.csv (same travellers, new network)')
    ap.add_argument('--mc', type=int, default=0,
                    help='Monte Carlo: number of independent random travellers to simulate (episode drawn with '
                         'equal weight, then origin-destination pair among all candidates, then a continuous '
                         'departure minute); writes mc_requests_seed<S>.csv / mc_report_seed<S>.json')
    ap.add_argument('--mc-seed', type=int, default=1, help='seed of this Monte Carlo batch (one per process)')
    ap.add_argument('--mc-speed-sd', type=float, default=0.0,
                    help='Monte Carlo: walking speed of each traveller ~ normal(mean, sd) truncated to --mc-speed-range, '
                         'in classes of 0.1 m/s; 0 = everyone at the model speed 1.2 m/s (default). An assumption, '
                         'declared in the report, not a measured distribution')
    ap.add_argument('--mc-speed-mean', type=float, default=1.2)
    ap.add_argument('--mc-speed-range', default='0.8,1.6')
    ap.add_argument('--truth', choices=('gaps', 'episode'), default='gaps',
                    help="truth closures: each stop only inside its own D2 gap, never at a call seen served "
                         "(gaps, default since 10/12/2026) or every stop for the whole episode window (episode, "
                         "the earlier E5)")
    ap.add_argument('--dump-traces', action='store_true',
                    help='write every traveller x policy trace (moves, decisions, threshold choices) to traces.jsonl')
    ap.add_argument('--resume', action='store_true',
                    help='continue an interrupted run in the same --out with the same arguments: travellers already '
                         'in the checkpoint file <stem>.partial.jsonl are not simulated again')
    ap.add_argument('--durations-from', type=Path, nargs='+',
                    help='estimation days: D_previsione result folders named YYYYMMDD; the duration rules '
                         '(mediana, soglia) use the stop gaps of those days instead of leave-one-out on this day')
    ap.add_argument('--episodi', choices=tuple(EPISODI),
                    help='strong episodes to use, by the GPS verdict of episodi_gps.py, also for --durations-from '
                         '(default: non_smentiti for Rome, tutti for the other cities)')
    ap.add_argument('--rail-change', type=int, default=300,
                    help='--multimodal: seconds to change from a train to another (assumption, no published value)')
    ap.add_argument('--engine', choices=('attuale', 'veloce'), default='attuale',
                    help='veloce: the searches are made by G_modello_generale/motore_veloce/router_veloce.py (same '
                         'itineraries, compiled); attuale: the routers of the thesis')
    ap.add_argument('--multimodal', action='store_true',
                    help='Rome: the day on buses, trams, metro, Cotral and regional trains, with the real interruptions '
                         'and the published notices of every mode (modi_day.py)')
    ap.add_argument('--modo', choices=('bus', 'metro', 'ferrovie_cotral', 'treni', 'bus_cotral'), default='bus',
                    help='with --multimodal --mc: the interruptions hit by the travellers (bus: the strong episodes of '
                         'E5). The files of the other modes have the mode in their name')
    ap.add_argument('--shard', type=parse_shard, metavar='K/N',
                    help='simulate only slice K of N (1..N) of the selected travellers, in the same order as the '
                         'whole run; selection is repeated identically in every slice. Files get the suffix '
                         '_fettaKdiN; src/unisci_fette.py joins them (cloud runs, see cloud/)')
    ap.add_argument('--mc-lead', type=int, default=900,
                    help='Monte Carlo: departures drawn from this many seconds before the first useful passage')
    a = ap.parse_args(argv)
    import os
    CITY = os.environ.get('DISD_CITTA', 'roma')
    a.episodi = a.episodi or ('non_smentiti' if CITY == 'roma' else 'tutti')
    if CITY != 'roma' and a.walk_osm == ap.get_default('walk_osm'):
        a.walk_osm = Path(__file__).resolve().parents[1] / f'results_citta/{CITY}/osm_cammini.parquet'
    if a.walk_straight:
        a.walk_osm = None
    elif not a.walk_osm.exists():
        raise SystemExit(f'{a.walk_osm} missing: run src/osm_walks.py first, or pass --walk-straight')
    # walks between stops measured on OSM streets (levels 3-4 of the ladder; the experiments E4/E5 do not use them)
    a.osm_near = None
    if a.walk_osm:
        w = pd.read_parquet(a.walk_osm).dropna(subset=['osm_m'])
        a.osm_near = defaultdict(list)
        for sa, sb, dm in zip('urban:' + w.stop_a, 'urban:' + w.stop_b, w.osm_m):
            a.osm_near[sa].append((sb, float(dm)))
            a.osm_near[sb].append((sa, float(dm)))
    root = a.root.resolve()
    a.d_results = (a.d_results or root / 'D_previsione/results').resolve()
    a.out.mkdir(parents=True, exist_ok=True)
    rd._paths(root)
    from mode_network import ModeIndex
    from rail_guard import RAIL_LOCKED, RailGuardRouter
    from train_change import TrainChangeRouter
    from composition import FRESH
    from delays import service_day_epoch, static_used
    cfg = json.loads((root / 'C1_perturbazioni/docs/scenarios.json').read_text())
    st = cfg['settings']
    K, buf = st['max_boardings'], st['buffer_sec']
    origin = service_day_epoch(a.date)
    t_start = time.time()
    zpath = static_used(a.d_results, a.date)   # the version the real-time feed used that day
    MM = a.multimodal
    if (MM and CITY != 'roma') or (a.modo != 'bus' and not (MM and a.mc)):
        raise SystemExit('--multimodal is for Rome; --modo needs --multimodal --mc')
    if MM:
        import modi_day as md
        sched, seqmap = md.network(root, zpath, a.date)
        modes = md.load(root, a.date, sched, seqmap)
    else:
        sched, seqmap = rd.scheduled(root, zpath, a.date)
    trips = pd.read_csv(zipfile.ZipFile(zpath).open('trips.txt'), dtype=str, usecols=['trip_id', 'direction_id'])
    dirmap = dict(zip('urban:' + trips.trip_id, trips.direction_id))
    idx = ModeIndex(sched)
    if MM:
        foot, anchors, kept = rd.footpaths_multimodal(root, idx, 'centrale', rail_change=a.rail_change)
    elif CITY == 'roma':
        foot, anchors, kept = rd.footpaths(root, idx, 'centrale')
    else:
        if not a.walk_osm:
            raise SystemExit('other cities need the OSM walks (no --walk-straight)')
        foot, anchors, kept = rd.footpaths_city(root, idx, zpath, a.walk_osm, CITY)
        print('walking network of', CITY, json.dumps(kept), flush=True)
    obs, obs_audit = rd.observations(pd.read_parquet(a.d_results / 'observed_passages.parquet'), a.date, seqmap)
    rail = None
    if MM:
        more, rail, obs_audit['modes'] = rd.service_modes(root, a.date, seqmap)
        obs = {**obs, **more}
    real, prov = rd.realized(root, sched, seqmap, obs, rail=rail)
    if MM:
        real = rd.interrupt(real, modes.truth, seqmap)
    ep = episodes(a.d_results, origin, a.from_h, a.episodi)
    if a.limit_episodes:
        ep = ep.head(a.limit_episodes)
    # Modelled local walks around the interrupted stops (<= 400 m, same formula as q1:
    # ceil(d / 1.2 m/s) + 90 s), in both directions, for every decision maker and the oracle:
    # a traveller carried past a skipped stop walks back, one at a skipped stop walks on.
    from composition import SURFACE
    import math
    ids = [s for s in sched.stops if s in idx.stops]
    lat = np.radians([sched.stops[s]['lat'] for s in ids])
    lon = np.radians([sched.stops[s]['lon'] for s in ids])
    local = 0
    for s in sorted(set().union(*ep.stopset)):
        if MM or s not in idx.stops:                # multimodal: every walk up to 400 m is already there, on OSM
            continue
        la, lo = math.radians(sched.stops[s]['lat']), math.radians(sched.stops[s]['lon'])
        dist = 2 * 6371000 * np.arcsin(np.sqrt(np.sin((lat - la) / 2) ** 2 +
                                               math.cos(la) * np.cos(lat) * np.sin((lon - lo) / 2) ** 2))
        for j in np.where((dist <= a.walk_radius) & (dist > 0))[0]:
            y, dm = ids[j], float(dist[j])
            for u, v in ((s, y), (y, s)):
                if not any(e[0] == v for e in foot[u]):
                    foot[u].append((v, math.ceil(dm / 1.2) + 90, dm, 'candidate', SURFACE))
                    local += 1
            anchors.update((s, y))
    kept['local_walks_around_interruptions'] = local
    if a.truth == 'gaps':
        ep['windows'] = pd.Series(gap_windows(a.d_results, origin, ep), index=ep.index, dtype=object)
        truth_rules = [(x.route, x.direction_id, frozenset([s]), t0, t1)
                       for x in ep.itertuples() for s, t0, t1 in x.windows]
        served = served_calls(a.d_results, a.date, seqmap)
    else:
        ep['windows'] = pd.Series([[(s, x.s, x.e) for s in x.stopset] for x in ep.itertuples()], index=ep.index, dtype=object)
        truth_rules = [(x.route, x.direction_id, x.stopset, x.s, x.e) for x in ep.itertuples()]
        served = frozenset()
    truth = close(real, truth_rules, dirmap, keep=served)
    if a.durations_from:
        pooled, info = pooled_rule(a.durations_from, a.date, a.episodi)
        loo = {ei: pooled for ei in ep.index}
        a.out.mkdir(parents=True, exist_ok=True)
        (a.out / 'durate_stimate.json').write_text(json.dumps(info, indent=1), encoding='utf-8')
        print('durations estimated on other days:', json.dumps(info), flush=True)
    else:
        loo = leave_one_out_rules(stop_gap_durations(a.d_results, origin, ep))
    closed_calls = sum(c.pickup == CLOSED for t in truth.trips for c in t.stops)
    al = alerts(a.d_results, origin, modes.precise if MM else ())
    feed = rd.RealtimeFeed(sched, seqmap, obs, rail)
    timetable = rd.RealtimeFeed(sched, seqmap, {})

    def proj(n, f=None):
        p = idx.project(n)
        p.foot = foot if f is None else f
        return p

    # Walking speed of the traveller (Monte Carlo): every walking link keeps its fixed 90 s
    # (orientation, crossing) and the rest scales with V0 / v; surface links become exactly
    # ceil(d / v) + 90. Same speed for planner, executor and oracle: the decision makers still
    # differ only in what they know about the network, and the oracle stays a lower bound.
    V0 = 1.2
    feet = {V0: foot}

    def foot_at(v):
        v = round(v, 1)
        if v not in feet:
            feet[v] = scale_foot(foot, v, V0)
        return feet[v]

    # with the railways (multimodal) a traveller may change trains at a station (train_change.py, 17/12/2026)
    make_router = partial(TrainChangeRouter, rail_change=a.rail_change) if MM else RailGuardRouter
    if a.engine == 'veloce':                             # same itineraries, searched by the compiled engine
        sys.path.insert(0, str(root / 'G_modello_generale/motore_veloce'))
        import router_veloce
        make_router = partial(router_veloce.VeloceRouter, rail_change=a.rail_change) if MM else router_veloce.VeloceRouter

    def gap(phase):
        """Seconds between getting off and boarding again at the same stop."""
        return max(buf, a.rail_change) if MM and phase == RAIL_LOCKED else buf

    def router(n):
        return make_router(n, surface_anchors=anchors, policy='exploratory', max_boardings=K,
                           horizon_sec=a.plan_horizon, buffer_sec=buf, max_edge_m=st['max_edge_m'])

    T = proj(truth)
    rT = router(T)
    ex = md.make_executor(Executor)(T, dirmap, idx.original, modes.closures) if MM else Executor(T, dirmap, idx.original)
    S_proj = proj(sched)
    S_full = router(S_proj)
    by_speed = {V0: (S_full, rT)}

    def routers_at(v):
        """(timetable router, oracle router) for a walking speed: same networks, other walking links."""
        v = round(v, 1)
        if v not in by_speed:
            import copy
            s_, t_ = copy.copy(S_proj), copy.copy(T)
            s_.foot = t_.foot = foot_at(v)
            by_speed[v] = (router(s_), router(t_))
        return by_speed[v]

    wide_foot = {}

    def walk_everywhere(radius, net=None):
        """Router where any two stops within `radius` on foot are linked (same formula as q1), not
        only the documented links and those around interruptions. The distance is measured on the
        OSM streets (default, --walk-osm) or in a straight line (--walk-straight). Used only by the
        scale and click tests: diagnostics on the timetable (net=None) and level 4 of the ladder."""
        if radius not in wide_foot and a.walk_osm:
            # walks measured on the OpenStreetMap street network (src/osm_walks.py): a link exists
            # only if the walk along the streets is within `radius`; time from that distance
            f2 = defaultdict(list, {k: list(v) for k, v in foot.items()})
            w = pd.read_parquet(a.walk_osm)
            w = w[w.osm_m <= radius]
            for sa, sb, dm in zip('urban:' + w.stop_a, 'urban:' + w.stop_b, w.osm_m):
                if sa not in idx.stops or sb not in idx.stops:
                    continue
                for x, y in ((sa, sb), (sb, sa)):
                    if not any(e[0] == y for e in f2[x]):
                        f2[x].append((y, math.ceil(float(dm) / 1.2) + 90, float(dm), 'candidate', SURFACE))
            wide_foot[radius] = f2
        if radius not in wide_foot:
            f2 = defaultdict(list, {k: list(v) for k, v in foot.items()})
            for s in ids:
                la, lo = math.radians(sched.stops[s]['lat']), math.radians(sched.stops[s]['lon'])
                dd = 2 * 6371000 * np.arcsin(np.sqrt(np.sin((lat - la) / 2) ** 2 +
                                                     math.cos(la) * np.cos(lat) * np.sin((lon - lo) / 2) ** 2))
                have = {e[0] for e in f2[s]}
                for j in np.where((dd <= radius) & (dd > 0))[0]:
                    if ids[j] not in have:
                        f2[s].append((ids[j], math.ceil(float(dd[j]) / 1.2) + 90, float(dd[j]), 'candidate', SURFACE))
            wide_foot[radius] = f2
        p = idx.project(sched if net is None else net)
        p.foot = wide_foot[radius]
        return make_router(p, surface_anchors=set(anchors) | set(ids), policy='exploratory', max_boardings=K,
                           horizon_sec=a.plan_horizon, buffer_sec=buf, max_edge_m=st['max_edge_m'])

    def wide_view(now, radius=400, horizon=4 * 3600):
        """Level 4: the decision maker's own view (GPS + interrupted stops known, end unknown) with
        walking links everywhere and a longer horizon."""
        k = int(now // 60 * 60)
        rules = known_closures(ep, k)
        return walk_everywhere(radius, close(feed.view(k, after=horizon + 1800), rules, dirmap))
    a.walk_everywhere, a.wide_view = walk_everywhere, wide_view
    print(f'ready {time.time() - t_start:.0f}s episodes={len(ep)} closed_calls={closed_calls}', flush=True)

    cache = OrderedDict()

    def view(policy, now, revealed, v=V0, gone=frozenset()):
        k = int(now // 60 * 60)
        key = (policy, k, tuple(sorted(revealed)), round(v, 1), gone)
        if key in cache:
            cache.move_to_end(key)
            return cache[key]
        if policy in ('gps_fermate_mediana', 'gps_fermate_riaperta'):
            # a physical observation at a stop already known closed is the same event: its end is
            # the belief of the policy (median, or reopened now), not 'forever'
            known = {(r, s) for r, _, ss, _, _ in known_closures(ep, k) for s in ss}
            revealed = [x for x in revealed if (x[0], x[1]) not in known]
        if MM and policy not in ('solo_orario', 'gps'):
            revealed = md.believed(revealed, modes.closures, k, policy == 'gps_fermate_fine')
        rules = [(r, None, frozenset([s]), t, BIG) for r, s, t in revealed]
        drop = frozenset()
        if policy == 'gps_avviso_linea':
            drop = frozenset(r for r, v0, v1, per in al if v0 <= k <= v1 and any(p0 <= k <= p1 for p0, p1 in per))
        if policy in ('gps_fermate', 'gps_fermate_fine', 'gps_fermate_soglia', 'gps_fermate_mediana',
                      'gps_fermate_riaperta'):
            if policy in ('gps_fermate', 'gps_fermate_soglia'):
                rules += known_closures(ep, k)
            elif policy == 'gps_fermate_riaperta':       # the known closures still open end now
                rules += [r for r in known_closures(ep, k) if r[4] != BIG]
            elif policy == 'gps_fermate_mediana':
                rules += believed_closures(ep, k, loo)
            else:                                       # ideal alert: the truth windows from the episode start
                rules += [(x.route, x.direction_id, frozenset([s]), t0, t1)
                          for x in ep.itertuples() if x.s <= k for s, t0, t1 in x.windows]
        base = (timetable if policy == 'solo_orario' else feed).view(k, after=a.plan_horizon + 1800)
        if MM and policy not in ('solo_orario', 'gps'):      # closures of metro and railways, as published by k
            base = rd.interrupt(base, modes.ideal if policy == 'gps_fermate_fine' else modes.notices, seqmap, known_at=k)
        closed = close(md.without(base, gone) if gone else base, rules, dirmap, drop)
        r = router(proj(closed, foot_at(v)))
        r.n_dropped = len(drop)
        r.known_calls = closed.closed_calls               # what this view knows closed (for boarding)
        cache[key] = r
        if len(cache) > 32:
            cache.popitem(last=False)
        return r

    def run(policy, o, d, t0, v=V0):
        where, now, phase, lag, boards, revealed = o, t0, FRESH, False, 0, []
        events, replans, fallbacks, decisions, trail = [], 0, 0, [], []
        seen = set()                                     # multimodal: closures of stations seen in person
        gone = frozenset()                               # multimodal: runs of one-run lines that went by without the traveller

        def told():
            if not MM or policy in ('solo_orario', 'gps'):
                return seen
            return seen | {e.id for e in modes.closures if (e.t0 if policy == 'gps_fermate_fine' else e.known) <= now // 60 * 60}

        known_now = frozenset()                          # calls known closed by the view behind the plan

        def plan():
            # The policy's own view first. If it offers nothing (a line-level alert removing
            # the only line, a closure believed to last), the recommendation falls back to the
            # plain view without alerts or learned closures: in practice the traveller waits
            # for the line, and the executor makes them wait until it stops again.
            nonlocal fallbacks, known_now
            base = 'solo_orario' if policy == 'solo_orario' else 'gps'
            for pol, rev in ((policy, revealed), (base, [])):
                r = view(pol, now, rev, v, gone)
                r.K = max(0, K - boards)
                p = r.route_many(where, now, [d], lag, initial_phase=phase)[d]
                if p['status'] == 'found':
                    known_now = r.known_calls
                    fallbacks += pol != policy or rev is not revealed
                    decisions.append(dict(at=now, where=where, view=pol, known=list(rev), arrival=p['arrival_sec'],
                                          legs=[(l['type'], l.get('route_id'), l['from'], l['to'], l['departure'],
                                                 l['arrival']) for l in p['legs']]))
                    return p
            return None

        thr = []                                         # threshold decisions (gps_fermate_soglia)
        skip_here = None

        def route_at(pol, t, rev):
            r = view(pol, now, rev, v, gone)             # information of now, departure at t
            r.K = max(0, K - boards)
            ready = now + gap(phase) if lag and MM else None    # waiting does not shorten a change of train
            q = r.route_many(where, t, [d], lag and t == now, initial_phase=phase, ready_at=ready)[d]   # waiting keeps the phase
            return q['arrival_sec'] if q['status'] == 'found' else math.inf

        def threshold(p):
            # Wait or divert (thesis ch. 3, eq. J). p: the plan with the known closures persisting.
            # Compared with the plan if the closures still open reopened now: if that one is not
            # better, or no known open closure is on it, the decision is p. Otherwise the arrival
            # diverting at now + j*step (closures persisting) and leaving at the reopening f_j =
            # now + j*step, with the end distribution of the episode (leave-one-out Kaplan-Meier)
            # conditioned on the time elapsed. Returns None (divert: follow p) or the time to wait to.
            k = int(now // 60 * 60)
            active = [(ei, rt, s, t0) for ei, rt, _, s, t0, _, act in known_closures_detail(ep, k) if act]
            if not active:
                return None
            ro = view('gps_fermate_riaperta', now, revealed, v, gone)
            ro.K = max(0, K - boards)
            o = ro.route_many(where, now, [d], lag, initial_phase=phase)[d]
            a_det0 = p['arrival_sec'] if p is not None else math.inf
            if o['status'] != 'found' or o['arrival_sec'] >= a_det0:
                return None
            used = {(l['route_id'], idx.original.get(x, x)) for l in o['legs'] if l['type'] == 'ride'
                    for x in (l['from'], l['to'])}
            rel = [c for c in active if (c[1], c[2]) in used]
            if not rel:
                return None
            ei = min(rel, key=lambda c: c[3])[0]          # the closure on the plan known for longest
            rule = loo.get(ei)
            t0 = min(c[3] for c in rel if c[0] == ei)
            g = None if rule is None else conditional_grid(rule, k - t0 + 1)
            if g is None:
                return None
            pmf, sf = g
            grid = [now + j * SOGLIA_STEP for j in range(SOGLIA_N + 1)]
            rev_open = [x for x in revealed if (x[0], x[1]) not in {(c[1], c[2]) for c in active}]
            # Arrivals are non-decreasing in the departure time (FIFO network, waiting allowed), so
            # every J[j'] with j' > j is >= cum_j + sf_j * min(aend_j, adet_j): once that bound
            # reaches the best J found, later grid points cannot be better and are not computed.
            adet, aend = [a_det0], [o['arrival_sec']]
            cum, best = 0.0, a_det0
            for jj in range(1, SOGLIA_N + 1):
                adet.append(route_at(policy, grid[jj], revealed))
                aend.append(route_at('gps_fermate_riaperta', grid[jj], rev_open))
                if pmf[jj] > 0:
                    cum += pmf[jj] * aend[jj]
                best = min(best, cum + (sf[jj] * adet[jj] if sf[jj] > 0 else 0.0))
                if cum + sf[jj] * min(aend[jj], adet[jj]) >= best:
                    break
            m = len(aend)
            adet += [math.inf] * (SOGLIA_N + 1 - len(adet))
            aend += [math.inf] * (SOGLIA_N + 1 - m)
            j, J = threshold_choice(adet, aend, pmf, sf)
            thr.append(dict(at=now, where=where, episode=int(ei), elapsed=k - t0 + 1, j=j, grid_points=m,
                            J_now=J[0] - now, J_best=J[j] - now, multi=len({c[0] for c in rel}) > 1))
            if j == 0 or not math.isfinite(J[j]):
                return None
            # the traveller checks every minute: the reopening is known at the first minute after t1
            # (event-driven equivalent of polling; t1 itself is never used in a decision)
            reopen = min(((t1 // 60 + 1) * 60 for e2, rt, _, s, t0_, t1, _ in known_closures_detail(ep, BIG - 1)
                          if e2 == ei and (rt, s) in used and (t1 // 60 + 1) * 60 > now), default=BIG)
            return min(grid[j], reopen)

        def decide():
            p = plan()
            if policy != 'gps_fermate_soglia':
                return p
            w = threshold(p)
            if w is None:
                return p
            return dict(arrival_sec=None, legs=[dict(type='wait', until=w)])

        p = decide()
        if p is None and MM:                             # sparse lines: wait and look again (md.RETRY)
            p = dict(arrival_sec=None, legs=[dict(type='wait', until=now + md.RETRY)])
        if p is None:
            return dict(status='no_plan')
        promised, legs = p['arrival_sec'], list(p['legs'])
        for _ in range(300):
            if where == d:
                return dict(status='arrived', arrival=now, promised=promised, boards=boards, replans=replans,
                            observations=len(events), fallbacks=fallbacks, events=events, decisions=decisions,
                            trail=trail, thresholds=thr)
            if not legs:
                return dict(status='plan_exhausted', events=events, decisions=decisions, trail=trail, thresholds=thr)
            l = legs.pop(0)
            forced = False
            if l['type'] == 'wait':                    # threshold rule: wait here, then decide again
                trail.append(('wait', None, where, where, now, l['until']))
                now, lag, forced = max(now, l['until']), False, True
            elif l['type'] == 'walk':
                trail.append(('walk', None, where, l['to'], now, now + l['arrival'] - l['departure']))
                now += l['arrival'] - l['departure']
                where, phase, lag = l['to'], l['phase_after'], True
            else:
                # a vehicle just seen not stopping here is not the one to wait for again (+1 s)
                res = ex.ride(l['route_id'], where, l['to'], now + (gap(phase) if lag else 0) + (skip_here == (l['route_id'], where, now)),
                              t0 + 3 * 3600, dest=d, known=known_now, **(dict(told=told()) if MM else {}))
                if res is None and MM:                    # it does not come: the traveller gives it up and looks again
                    t_ = max(now, l['departure']) + md.RETRY
                    trail.append(('wait', l['route_id'], where, where, now, t_))
                    now, lag, phase = t_, False, FRESH
                    events.append(('non_passa', l['route_id'], where, now))
                    if md.one_run(l['route_id']):
                        gone |= {md.run_of(l['trip_id'])}
                    elif not any(x[:2] == (l['route_id'], idx.original.get(where, where)) for x in revealed):
                        revealed.append((l['route_id'], idx.original.get(where, where), now))
                    q = decide() if now <= t0 + 3 * 3600 else None
                    legs = list(q['legs']) if q is not None else [dict(type='wait', until=now + md.RETRY)]
                    replans += q is not None
                    if now > t0 + 3 * 3600:
                        return dict(status='too_long', events=events, decisions=decisions, trail=trail, thresholds=thr)
                    continue
                if res is None:
                    return dict(status='line_not_available', events=events, decisions=decisions, trail=trail, thresholds=thr)
                seen_at_stop = res['kind'] in ('skip_board', 'no_reach', 'sospesa')
                single = MM and md.one_run(l['route_id'])     # says nothing about the next runs
                t_dep = res['at'] if seen_at_stop else res['dep']
                if t_dep > now:
                    trail.append(('wait', l['route_id'], where, where, now, t_dep))
                if res['kind'] == 'ride':
                    trail.append(('ride', l['route_id'], where, res['stop'], res['dep'], res['arr']))
                if seen_at_stop and MM:
                    phase = FRESH                             # the traveller turns back and may walk elsewhere
                if MM and 'skipped' in res:                   # the run ends before a closed section: all of it is learnt
                    e = md.explains(modes.closures, l['route_id'], idx.original.get(res['skipped'], res['skipped']),
                                    res.get('skipped_at', res.get('at')))
                    if e is not None and e.id not in seen:
                        seen.add(e.id)
                        revealed += [(r_, s_, res.get('skipped_at', res.get('at')))
                                     for r_ in sorted(e.routes) for s_ in sorted(e.stops)]
                if res['kind'] == 'sospesa':
                    e = res['event']
                    now = res['at']
                    seen.add(e.id)
                    revealed += [(r_, s_, now) for r_ in sorted(e.routes) for s_ in sorted(e.stops)]
                    events.append(('chiusa', l['route_id'], where, now))
                    lag, forced = False, True
                elif seen_at_stop and single:
                    now = res['at'] + 1
                    gone |= {md.run_of(res['trip'])}     # that run is gone: the next plan must not offer it again
                    events.append(('non_ferma' if res['kind'] == 'skip_board' else 'non_arriva', l['route_id'],
                                   where if res['kind'] == 'skip_board' else res['skipped'], now))
                    lag, forced = False, True
                elif seen_at_stop:
                    now = res['at']
                    s = where if res['kind'] == 'skip_board' else res['skipped']
                    revealed.append((l['route_id'], idx.original.get(s, s), now))
                    skip_here = (l['route_id'], where, now)
                    events.append(('non_ferma' if res['kind'] == 'skip_board' else 'non_arriva', l['route_id'], s, now))
                    lag, forced = False, True
                else:
                    boards += 1
                    now, where = res['arr'], res['stop']
                    phase, lag = view(policy, now, revealed, v).after_ride(l['mode']), True
                    if 'skipped' in res:
                        if not single:
                            revealed.append((l['route_id'], idx.original.get(res['skipped'], res['skipped']), res['skipped_at']))
                        events.append(('saltata_discesa', l['route_id'], res['skipped'], res['skipped_at']))
                        # carried past: the traveller is still on board and may stay on the same
                        # vehicle, so no transfer buffer at this stop (with it the vehicle is lost
                        # and, on a sparse line, no plan remains within the horizon)
                        forced, lag = True, False
                        if MM:
                            phase = FRESH                 # put off at a platform: the next train of the line is boarded there
            if now > t0 + 3 * 3600:
                return dict(status='too_long', events=events, decisions=decisions, trail=trail, thresholds=thr)
            if where != d and (forced or policy != 'solo_orario'):
                q = decide()
                if q is not None:
                    legs, replans = list(q['legs']), replans + 1
                elif forced and MM and (l['type'] != 'ride' or res['kind'] == 'ride' or md.one_run(l['route_id'])):
                    legs = [dict(type='wait', until=now + md.RETRY)]     # nothing within the horizon: look again later
                elif forced and l['type'] == 'ride' and res['kind'] in ('skip_board', 'no_reach', 'sospesa'):
                    legs.insert(0, l)                    # nothing better: keep waiting for the line
                elif forced:
                    return dict(status='stranded', events=events, decisions=decisions, trail=trail, thresholds=thr)
        return dict(status='loop', events=events, decisions=decisions, trail=trail, thresholds=thr)

    if a.demo is not None or a.timing or a.scale or a.viz or a.click_test:
        demo(a, ep, T, rT, S_full, sched, feed, timetable, view, run, router, proj, close, dirmap, K, t_start)
        return

    # targeted requests
    rng = random.Random(a.seed)
    route_trips = defaultdict(list)
    for t in sched.trips:
        route_trips[t.route_id].append(t)
    reqs = []
    if a.requests_from:                              # sensitivity: same travellers, oracle recomputed
        for r in pd.read_csv(a.requests_from).itertuples():
            rT.K = K
            orc = rT.route_many(r.origin, int(r.depart), [r.destination])[r.destination]
            if orc['status'] == 'found':
                reqs.append((int(r.episode), r.origin, r.destination, int(r.depart), orc))
    selection = defaultdict(int)                     # why candidates were not kept (audit, E5)
    hits = {}

    def hit_gap(sp, x):
        """The timetable plan boards or alights the line at a stop inside that stop's truth window
        (scheduled times): the traveller really meets the interruption, not only its episode."""
        w = defaultdict(list)
        for s, t0, t1 in x.windows:
            w[s].append((t0, t1))
        return any(l['type'] == 'ride' and l['route_id'] == x.route and
                   any(t0 <= t <= t1 for st_, t in ((l['from'], l['departure']), (l['to'], l['arrival']))
                       for t0, t1 in w.get(st_, ()))
                   for l in sp['legs'])

    def near_window(x, c):
        """Candidate rule of E5 (a vehicle of the line reaches an interrupted stop from 10 min before
        the closure to 5 min before it ends), per stop with --truth gaps, per episode otherwise."""
        if a.truth == 'episode':
            return c.stop in x.stopset and x.s - 600 <= c.arr <= x.e - 300
        return any(s == c.stop and t0 - 600 <= c.arr <= t1 - 300 for s, t0, t1 in x.windows)

    def uses_closure(sp, x):
        """Selection filter: the timetable plan uses the line at an interrupted stop (episode) or
        boards/alights it at a stop inside that stop's closure (gaps)."""
        if a.modo != 'bus':
            return md.uses(sp, x)
        if a.truth == 'gaps':
            return hit_gap(sp, x)
        return any(l['type'] == 'ride' and l['route_id'] == x.route and (l['from'] in x.stopset or l['to'] in x.stopset)
                   for l in sp['legs'])

    for ei, x in ([] if (a.requests_from or a.mc) else ep.iterrows()):
        cands = []
        for t in route_trips.get(x.route, ()):
            if dirmap.get(t.trip_id) != x.direction_id:
                continue
            pos = [j for j, c in enumerate(t.stops) if near_window(x, c)]
            if not pos:
                continue
            p = pos[0]
            for oi in range(max(0, p - 12), p - 1):
                for di in list(range(p, min(len(t.stops), p + 7))):
                    cands.append((t.stops[oi].stop, t.stops[di].stop, t.stops[oi].dep - 120))
        rng.shuffle(cands)
        got = 0
        selection['episodes_with_candidates'] += bool(cands)
        for o, d, t0 in cands:
            if got >= a.per_episode:
                break
            if o == d or o not in T.stops or d not in T.stops:
                continue
            S_full.K = K
            sp = S_full.route_many(o, t0, [d])[d]
            if sp['status'] != 'found':
                selection['timetable_no_path'] += 1
                continue
            if not uses_closure(sp, x):
                selection['plan_not_on_interrupted_stop'] += 1
                continue
            rT.K = K
            orc = rT.route_many(o, t0, [d])[d]
            if orc['status'] != 'found' or orc['arrival_sec'] - t0 > st['horizon_sec']:
                selection['oracle_no_path' if orc['status'] != 'found' else 'oracle_over_90min'] += 1
                continue
            reqs.append((ei, o, d, t0, orc))
            hits[(ei, o, d, t0)] = hit_gap(sp, x)
            got += 1
    speeds = {}

    if a.mc:
        # Monte Carlo population: for every episode, every (origin, destination) pair of the same
        # candidate rule as E5 (origin up to 12 stops before the first interrupted stop, destination
        # from it up to 6 after), with the departures "2 min before a vehicle of the line" that E5
        # would use. A draw picks an episode (equal weight), a pair (equal weight) and a departure
        # minute uniform in [first - mc_lead, last] of that pair's departures: every traveller is new.
        pool = {}
        pop = ep
        if a.modo != 'bus':                              # events of another mode: both ends on an affected run
            pop = md.events(modes, a.modo, sched, seqmap, a.from_h * 3600)
            by_id = {t.trip_id: t for t in S_proj.trips}
            for ei, x in pop.iterrows():
                pairs = md.pairs(x, by_id, T.stops)
                if pairs:
                    pool[ei] = [(o, d, min(v), max(v)) for (o, d), v in sorted(pairs.items())]
            if not pool:
                raise SystemExit(f'{a.date}: no interruption of {a.modo}')
        for ei, x in (ep if a.modo == 'bus' else ep.head(0)).iterrows():
            pairs = defaultdict(list)
            for t in route_trips.get(x.route, ()):
                if dirmap.get(t.trip_id) != x.direction_id:
                    continue
                pos = [j for j, c in enumerate(t.stops) if near_window(x, c)]
                if not pos:
                    continue
                p = pos[0]
                for oi in range(max(0, p - 12), p - 1):
                    for di in range(p, min(len(t.stops), p + 7)):
                        o, d = t.stops[oi].stop, t.stops[di].stop
                        if o != d and o in T.stops and d in T.stops:
                            pairs[(o, d)].append(t.stops[oi].dep - 120)
            if pairs:
                pool[ei] = [(o, d, min(v), max(v)) for (o, d), v in sorted(pairs.items())]
        selection['mc_episodes_with_candidates'] = len(pool)
        selection['mc_pairs'] = sum(map(len, pool.values()))
        mrng = random.Random(a.mc_seed)
        srng = random.Random(a.mc_seed + 7919)          # speeds: own stream, draws above unchanged
        sp_lo, sp_hi = (float(x) for x in a.mc_speed_range.split(','))
        keys = sorted(pool)
        draws = 0
        while len(reqs) < a.mc and draws < 50 * a.mc:
            draws += 1
            ei = mrng.choice(keys)
            o, d, lo, hi = mrng.choice(pool[ei])
            t0 = int(mrng.uniform(lo - a.mc_lead, hi))
            if a.modo != 'bus' and (ei, o, d, t0) in speeds:     # few pairs: the same traveller drawn twice
                continue
            v = V0
            if a.mc_speed_sd > 0:
                v = srng.gauss(a.mc_speed_mean, a.mc_speed_sd)
                while not sp_lo <= v <= sp_hi:
                    v = srng.gauss(a.mc_speed_mean, a.mc_speed_sd)
                v = round(v, 1)
            Sv, rTv = routers_at(v)
            x = pop.loc[ei]
            Sv.K = K
            sp = Sv.route_many(o, t0, [d])[d]
            if sp['status'] != 'found':
                selection['timetable_no_path'] += 1
                continue
            if not uses_closure(sp, x):
                selection['plan_not_on_interrupted_stop'] += 1
                continue
            rTv.K = K
            orc = rTv.route_many(o, t0, [d])[d]
            if orc['status'] != 'found' or orc['arrival_sec'] - t0 > st['horizon_sec']:
                selection['oracle_no_path' if orc['status'] != 'found' else 'oracle_over_90min'] += 1
                continue
            reqs.append((ei, o, d, t0, orc))
            speeds[(ei, o, d, t0)] = v
            hits[(ei, o, d, t0)] = a.modo != 'bus' or hit_gap(sp, x)
        selection['mc_draws'] = draws
        selection['mc_selection_sec'] = round(time.time() - t_start)
    selection['kept'] = len(reqs)
    print(f'requests {len(reqs)} from {len(ep)} episodes {time.time() - t_start:.0f}s', dict(selection), flush=True)
    if a.count_only:                                  # selection audit only, no simulation
        (a.out / 'selezione_richieste.json').write_text(json.dumps(dict(selection), indent=1), encoding='utf-8')
        return
    rows = []
    sfx = ('' if a.modo == 'bus' else '_' + a.modo) + shard_suffix(a.shard)
    stem = (f'mc_requests_seed{a.mc_seed}' if a.mc else 'interruption_requests') + sfx
    trf = a.out / f'traces{sfx}.jsonl'
    # checkpoint: one JSON line per completed traveller, so a run stopped (PC off, sleep) can be resumed
    part = a.out / f'{stem}.partial.jsonl'
    done = {}
    if a.resume and part.exists():
        for line in part.read_text(encoding='utf-8').splitlines():
            r_ = json.loads(line)
            done[(r_['episode'], r_['origin'], r_['destination'], r_['depart'])] = r_
        tr = trf
        if a.dump_traces and tr.exists():          # drop traces of the traveller cut off mid-way
            keep = [l for l in tr.read_text(encoding='utf-8').splitlines()
                    if any((k[1], k[2], k[3]) == (j['origin'], j['destination'], j['depart'])
                           for j in [json.loads(l)] for k in done)]
            tr.write_text(''.join(l + '\n' for l in keep), encoding='utf-8')
        print(f'resume: {len(done)} travellers already done', flush=True)
    else:
        part.write_text('', encoding='utf-8')
        if a.dump_traces:
            trf.write_text('', encoding='utf-8')
    def _plain(o):
        return o.item() if hasattr(o, 'item') else str(o)
    # sorted by walking speed, then departure: consecutive travellers share the cached views
    order = sorted(reqs, key=lambda r: (speeds.get(r[:4], V0), r[3]))
    lo, hi = shard_bounds(len(order), *a.shard) if a.shard else (0, len(order))
    if lo == hi:
        raise SystemExit(f'slice {a.shard} is empty: {len(order)} travellers for {a.shard[1]} slices')
    for i, (ei, o, d, t0, orc) in enumerate(order):
        if not lo <= i < hi:
            continue
        if (int(ei), o, d, t0) in done:
            rows.append(done[(int(ei), o, d, t0)])
            continue
        v = speeds.get((ei, o, d, t0), V0)
        x = (pop if a.mc else ep).loc[ei]
        row = dict(episode=int(ei), route=x.route, n_closed_stops=len(x.stopset), alert_on_line=isinstance(x.alert_effects, str),
                   origin=o, destination=d, origin_name=T.stops[o]['name'], destination_name=T.stops[d]['name'],
                   depart=t0, oracolo=orc['arrival_sec'], hit_real_gap=hits.get((ei, o, d, t0)))
        t_row = time.time()
        for pol in POLICIES:
            res = run(pol, o, d, t0, v)
            if a.dump_traces:
                with open(trf, 'a', encoding='utf-8') as f:
                    f.write(json.dumps(dict(i=i, policy=pol, origin=o, destination=d, depart=t0, **{
                        k_: res.get(k_) for k_ in ('status', 'arrival', 'events', 'trail', 'decisions', 'thresholds')}),
                        default=str) + '\n')
            row[pol + '_status'] = res['status']
            row[pol] = res.get('arrival')
            row[pol + '_observations'] = res.get('observations', len(res.get('events', [])))
            row[pol + '_replans'] = res.get('replans')
            row[pol + '_fallbacks'] = res.get('fallbacks')
            if pol == 'gps_fermate_soglia':
                th = res.get('thresholds', [])
                row[pol + '_decisions'] = len(th)
                row[pol + '_waits'] = sum(t['j'] > 0 for t in th)
        row['oracle_violation'] = '+'.join(p for p in POLICIES if row[p] is not None and row[p] < row['oracolo'])
        if MM:
            row['modo'] = a.modo
            row['evento'] = x.get('evento')
            row['modi_oracolo'] = '+'.join(sorted({l['route_id'].split(':')[0] if not l['route_id'].startswith('urban:')
                                                   else l['mode'] for l in orc['legs'] if l['type'] == 'ride'}))
        if a.mc:
            row['mc_seed'], row['sim_sec'], row['walk_speed'] = a.mc_seed, round(time.time() - t_row, 2), v
        rows.append(row)
        with open(part, 'a', encoding='utf-8') as f:
            f.write(json.dumps(row, default=_plain) + '\n')
        if (i + 1) % 20 == 0:
            print(i + 1, len(reqs), f'{time.time() - t_start:.0f}s', flush=True)
    with open(a.out / f'{stem}.csv', 'w', newline='', encoding='utf-8') as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    df = pd.DataFrame(rows)
    summ = summarize(df)
    al_routes = {r for r, *_ in al}
    rep = dict(city=CITY, date=a.date, episodes=len(ep), episodi=a.episodi, from_h=a.from_h, truth=a.truth, closed_calls_in_truth=closed_calls,
               served_calls_kept_open=len(served), footpaths=kept,
               alert_routes=len(al_routes), per_episode=a.per_episode, seed=a.seed, plan_horizon_s=a.plan_horizon,
               walk_radius_m=a.walk_radius, requests_from=str(a.requests_from) if a.requests_from else None,
               observation_audit=obs_audit, summary=summ,
               **(dict(multimodal=True, modo=a.modo, network=sched.stats, interruptions=truth.stats.get('interruptions'),
                       closures=[e.id for e in modes.closures]) if MM else {}),
               oracle_violations=int((df.oracle_violation != '').sum()), runtime_sec=round(time.time() - t_start))
    if a.mc:
        rep.update(mc=a.mc, mc_seed=a.mc_seed, mc_lead_s=a.mc_lead, selection=dict(selection),
                   walk_speed=dict(model_m_s=V0, sd=a.mc_speed_sd, mean=a.mc_speed_mean, range=a.mc_speed_range,
                                   classes=sorted(by_speed), rule='90 s fixed per link, the rest scaled by 1.2 / v',
                                   note='assumed distribution, not measured' if a.mc_speed_sd > 0 else 'fixed model speed'),
                   sim_sec_per_traveller=dict(mean=round(float(df.sim_sec.mean()), 2),
                                              median=round(float(df.sim_sec.median()), 2),
                                              max=round(float(df.sim_sec.max()), 2)),
                   peak_memory_mb=peak_memory_mb())
    if a.shard:
        import hashlib                                # fingerprint: every slice must have selected the same travellers
        fp = hashlib.sha256(json.dumps([[int(r[0]), r[1], r[2], int(r[3])] for r in order]).encode()).hexdigest()
        rep.update(shard=dict(k=a.shard[0], n=a.shard[1], travellers_selected=len(order), lo=lo, hi=hi,
                              selected_sha256=fp))
    (a.out / ((f'mc_report_seed{a.mc_seed}' if a.mc else 'interruption_report') + sfx + '.json')).write_text(json.dumps(rep, indent=1, ensure_ascii=False), encoding='utf-8')
    print(json.dumps(rep['summary'], indent=1, ensure_ascii=False))
    if a.engine == 'veloce':
        print('motore veloce:', json.dumps(router_veloce.SEARCHES), flush=True)


if __name__ == '__main__':
    main()
