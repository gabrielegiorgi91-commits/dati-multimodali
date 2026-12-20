#!/usr/bin/env python3
"""The fast engine with the interface of the routers of the thesis, for the programs that ask one itinerary at a time
(the real day: interruptions_day.py, replay_day.py):

    r = VeloceRouter(net, rail_change=300, surface_anchors=..., policy='exploratory', max_boardings=4, ...)   # as TrainChangeRouter
    r = VeloceRouter(net, surface_anchors=..., ...)                                                            # as RailGuardRouter
    r.route_many(origin, at, [destination], initial_transfer, initial_phase=..., ready_at=...)
    r.route_from_seeds(origin, at, destinations, seeds, ...)

Same answers, written in the same way (the legs are the same dictionaries). Everything a search can start from is there:
a phase and a wait before the first boarding, seeds at different times, seeds that are the end of a ride. The states are
those of the routers: (stop, phase, seconds to wait before boarding).
What the fast search does not do is given to the router of the thesis, which stays inside (`reference`): walking links
closed at some hours, the 'strict' policy, times that are not whole seconds."""
from __future__ import annotations

import heapq
import sys
import time
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import veloce as V
from veloce import INF, RIDE, SEED_LABEL, WALK_LEG, _label, njit

from composition import FRESH, OPAQUE, WALK
from network import Label
from rail_guard import RAIL_LOCKED, RailGuardRouter
from train_change import TrainChangeRouter

PHASES = (FRESH, WALK, OPAQUE, RAIL_LOCKED)            # 0, 1, 2, 3 in the search
P_FRESH, P_WALK, P_OPAQUE, P_RAIL = 0, 1, 2, 3
SEARCHES = dict(veloce=0, riferimento=0, vettori=0, secondi_vettori=0.0)   # of the whole program: how many searches each engine made
MAX_LAGS = 64                                           # different waits before boarding in one search; more: the router of the thesis


@njit(cache=True)
def _ricerca(N, T, trip_start, trip_len, call_stop, call_arr, call_dep, call_drop, trip_rail, b_start, b_len, b_dep, b_trip, b_pos, f_ptr, f_to, f_dt, f_kind,
             seed_stop, seed_when, seed_phase, seed_lag, lags, rail_class, locked_boards, at, H, K):
    """route_from_seeds of RailGuardRouter (locked_boards False, rail_class 0) and of TrainChangeRouter (True, the class of
    the train change). State: (stop, phase, class of wait); lags[class] = seconds; class 0 is the ordinary wait.
    Labels: stop, time, parent, kind, and (run, boarding, alighting) | (from stop, link, phase before) | (seed, 0, 0)."""
    h = at + H
    C = len(lags)
    S = 4 * C
    L, n = np.empty((4096, 7), np.int64), 1
    L[0] = 0
    cur_time, cur_lab = np.full(N * S, INF, np.int64), np.full(N * S, -1, np.int64)
    nxt_time, nxt_lab = np.full(N * S, INF, np.int64), np.full(N * S, -1, np.int64)
    cur_order = [0]
    cur_order.pop()
    for i in range(len(seed_stop)):
        k = (seed_stop[i] * 4 + seed_phase[i]) * C + seed_lag[i]
        L = _label(L, n, seed_stop[i], seed_when[i], -1, SEED_LABEL, i, 0, 0)
        cur_time[k], cur_lab[k] = seed_when[i], n
        n += 1
        cur_order.append(k)
    best_time, best_lab = np.full(N, INF, np.int64), np.full(N, -1, np.int64)
    c_round = np.full(T, -1, np.int64)
    c1_pos, c1_lab, c2_pos, c2_lab = np.zeros(T, np.int64), np.zeros(T, np.int64), np.zeros(T, np.int64), np.zeros(T, np.int64)
    for r in range(K + 1):
        serial = 0
        pq = [(0, 0, 0)]
        pq.pop()
        for k in cur_order:
            pq.append((int(cur_time[k]), serial, k))
            serial += 1
        heapq.heapify(pq)
        while len(pq) > 0:
            t, _, k = heapq.heappop(pq)
            if cur_time[k] != t:
                continue
            s, ph = k // S, (k // C) % 4
            for e in range(f_ptr[s], f_ptr[s + 1]):
                d, kind = f_to[e], f_kind[e]
                if ph == P_RAIL and d == s:
                    continue
                if kind == 1:
                    if ph == P_WALK or ph == P_OPAQUE:
                        continue
                    new = P_OPAQUE
                else:
                    if ph == P_OPAQUE:
                        continue
                    new = P_WALK
                arr = t + f_dt[e]
                nk = (d * 4 + new) * C
                if arr > h or cur_time[nk] <= arr:
                    continue
                L = _label(L, n, d, arr, cur_lab[k], WALK_LEG, s, e, ph)
                if cur_time[nk] == INF:
                    cur_order.append(nk)
                cur_time[nk], cur_lab[nk] = arr, n
                n += 1
                heapq.heappush(pq, (int(arr), serial, nk))
                serial += 1
        for k in cur_order:
            s = k // S
            if cur_time[k] < best_time[s]:
                best_time[s], best_lab[s] = cur_time[k], cur_lab[k]
        if r == K or len(cur_order) == 0:
            break
        cand = [0]
        cand.pop()
        for k in cur_order:
            s, ph = k // S, (k // C) % 4
            if ph == P_RAIL and not locked_boards:
                continue
            lo = b_start[s]
            hi = lo + b_len[s]
            a = lo + np.searchsorted(b_dep[lo:hi], cur_time[k] + lags[k % C], side='left')
            b = lo + np.searchsorted(b_dep[lo:hi], h, side='right')
            lab = cur_lab[k]
            for e in range(a, b):
                tid, pos = b_trip[e], b_pos[e]
                if c_round[tid] != r:
                    c_round[tid] = r
                    cand.append(tid)
                    c1_pos[tid], c1_lab[tid], c2_pos[tid] = pos, lab, -1
                    continue
                base = trip_start[tid]
                if call_stop[base + c1_pos[tid]] == s:
                    if pos < c1_pos[tid]:
                        c1_pos[tid], c1_lab[tid] = pos, lab
                elif c2_pos[tid] >= 0 and call_stop[base + c2_pos[tid]] == s:
                    if pos < c2_pos[tid]:
                        c2_pos[tid], c2_lab[tid] = pos, lab
                        if c2_pos[tid] < c1_pos[tid]:
                            c1_pos[tid], c2_pos[tid] = c2_pos[tid], c1_pos[tid]
                            c1_lab[tid], c2_lab[tid] = c2_lab[tid], c1_lab[tid]
                elif pos < c1_pos[tid]:
                    c2_pos[tid], c2_lab[tid] = c1_pos[tid], c1_lab[tid]
                    c1_pos[tid], c1_lab[tid] = pos, lab
                elif c2_pos[tid] < 0 or pos < c2_pos[tid]:
                    c2_pos[tid], c2_lab[tid] = pos, lab
        nxt_order = [0]
        nxt_order.pop()
        for tid in cand:
            base, size = trip_start[tid], trip_len[tid]
            new = (P_RAIL * C + rail_class) if trip_rail[tid] else P_FRESH * C
            for j in range(c1_pos[tid] + 1, size):
                arr = call_arr[base + j]
                if arr > h:
                    break
                if call_drop[base + j] != 0:
                    continue
                d = call_stop[base + j]
                nk = d * S + new
                if nxt_time[nk] <= arr:
                    continue
                for o in range(2):
                    pos = c1_pos[tid] if o == 0 else c2_pos[tid]
                    if pos < 0 or pos >= j or call_stop[base + pos] == d or arr <= call_dep[base + pos]:
                        continue
                    L = _label(L, n, d, arr, c1_lab[tid] if o == 0 else c2_lab[tid], RIDE, tid, pos, j)
                    if nxt_time[nk] == INF:
                        nxt_order.append(nk)
                    nxt_time[nk], nxt_lab[nk] = arr, n
                    n += 1
                    break
        for k in cur_order:
            cur_time[k], cur_lab[k] = INF, -1
        cur_time, nxt_time, cur_lab, nxt_lab = nxt_time, cur_time, nxt_lab, cur_lab
        cur_order = nxt_order
    return best_time, best_lab, L[:n]


class VeloceRouter(RailGuardRouter):
    """rail_change=None: RailGuardRouter; a number: TrainChangeRouter with that change between trains."""

    def __init__(self, net, *, rail_change=None, **kwargs):
        super().__init__(net, **kwargs)
        self.train_change = rail_change is not None
        if self.train_change:
            if rail_change < 0:
                raise ValueError('negative train change')
            self.rail_change = max(rail_change, self.buffer)
        self._kwargs, self._rail_change = kwargs, rail_change
        self._rete = self._ref = None
        self.searches = dict(veloce=0, riferimento=0)

    def lag(self, phase):
        return self.rail_change if self.train_change and phase == RAIL_LOCKED else self.buffer

    @property
    def reference(self):
        """The router of the thesis on the same network, with the limits this one has now."""
        if self._ref is None:
            self._ref = TrainChangeRouter(self.net, rail_change=self._rail_change, **self._kwargs) if self.train_change else RailGuardRouter(self.net, **self._kwargs)
        self._ref.K, self._ref.H, self._ref.buffer, self._ref.max_edge = self.K, self.H, self.buffer, self.max_edge
        return self._ref

    def rete(self):
        if self._rete is None:
            t = time.perf_counter()
            self._rete = V.Rete(self.net, self.anchors, tuple(self.guard_modes), self.max_edge, strict=False)
            SEARCHES['vettori'] += 1
            SEARCHES['secondi_vettori'] = round(SEARCHES['secondi_vettori'] + time.perf_counter() - t, 1)
        return self._rete

    def route_from_seeds(self, origin, at, destinations, seeds, initial_transfer=False, *, initial_phase=FRESH, ready_at=None):
        dests, h = tuple(dict.fromkeys(destinations)), at + self.H
        if initial_phase not in PHASES:
            raise ValueError('invalid phase')
        if any(d not in self.net.stops for d in dests):
            raise KeyError('unknown destination')
        whole = lambda x: isinstance(x, (int, np.integer)) or float(x).is_integer()
        R = self.rete() if self.policy == 'exploratory' and not self.closures and whole(at) and whole(self.H) and whole(self.buffer) and whole(self.max_edge) else None
        stops, when, phases, waits, labels = [], [], [], [], []
        if R is not None and R.whole and R.max_edge == self.max_edge:
            for s, l in seeds.items():
                if not at <= l.when <= h:
                    continue
                phase = self.after_ride(l.leg.get('mode')) if l.parent is not None else initial_phase
                lag = self.lag(phase) if l.parent is not None or initial_transfer else 0
                if l.parent is None and ready_at is not None:
                    lag = max(0, ready_at - l.when)
                if not (whole(l.when) and whole(lag)) or s not in R.index:
                    R = None
                    break
                stops.append(R.index[s]); when.append(int(l.when)); phases.append(PHASES.index(phase)); waits.append(int(lag)); labels.append(l)
        else:
            R = None
        lags = list(dict.fromkeys([int(self.buffer), int(self.lag(RAIL_LOCKED)), *waits]))
        if R is None or len(lags) > MAX_LAGS:
            self.searches['riferimento'] += 1
            SEARCHES['riferimento'] += 1
            return self.reference.route_from_seeds(origin, at, destinations, seeds, initial_transfer, initial_phase=initial_phase, ready_at=ready_at)
        self.searches['veloce'] += 1
        SEARCHES['veloce'] += 1
        best, lab, P = _ricerca(*R.vectors(), np.array(stops, np.int64), np.array(when, np.int64), np.array(phases, np.int64),
                                np.array([lags.index(w) for w in waits], np.int64), np.array(lags, np.int64),
                                lags.index(int(self.lag(RAIL_LOCKED))), self.train_change, int(at), int(self.H), int(self.K))
        made = {}

        def label(n):
            """The label n as the routers of the thesis write it, with its whole chain."""
            chain = []
            while n not in made and P[n, 3] != SEED_LABEL:
                chain.append(n)
                n = int(P[n, 2])
            if n not in made:
                made[n] = labels[int(P[n, 4])]
            for n in reversed(chain):
                stop, _, parent, kind, a, b, c = (int(x) for x in P[n])
                prev = made[parent]
                if kind == RIDE:
                    tr = self.net.trips[a]
                    x, y = tr.stops[b], tr.stops[c]
                    phase = self.after_ride(tr.mode)
                    leg = dict(type='ride', **{'from': x.stop, 'to': y.stop}, departure=x.dep, arrival=y.arr, trip_id=tr.trip_id, route_id=tr.route_id, mode=tr.mode,
                               board_pos=b, alight_pos=c, phase_after=phase)
                    made[n] = Label(y.stop, y.arr, prev, leg)
                else:
                    dt, dist, status, method = R.f_src[b]
                    dep = prev.when
                    leg = dict(type='walk', **{'from': R.ids[a], 'to': R.ids[stop]}, departure=dep, arrival=dep + dt, distance_m=dist, status=status, method=method,
                               phase_before=PHASES[c], phase_after=OPAQUE if R.f_kind[b] == 1 else WALK)
                    made[n] = Label(R.ids[stop], dep + dt, prev, leg)
            return made[n]

        return {d: self.result(origin, d, at, label(int(lab[R.index[d]])) if lab[R.index[d]] >= 0 else None) for d in dests}
