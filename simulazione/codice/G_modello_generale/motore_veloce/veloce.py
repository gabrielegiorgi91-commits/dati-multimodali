#!/usr/bin/env python3
"""The fast engine: the search of generale.Router (TrainChangeRouter and the classes under it), the same algorithm in
the same order, on vectors of integers instead of objects. The rules are in README.md; the engine of the thesis is not
touched and stays the reference: this one is valid only where it gives the same labels.

    R = Rete(network, anchors)                      # network.Network (also one with an interruption), set of anchors
    R2 = R.derive(network, other)                   # the vectors of `other`, a network that shares with `network` what did not change
    best, lab, P = search(R, seeds, t, horizon)     # arrival and label of every stop, and the table of the labels
    rides(P, lab[s])                                # [(run, boarding position, alighting position)] of the path to s

`_search` is compiled with numba when numba is there (COMPILED says so); without it the same code runs as plain Python,
with the same results and the speed of the engine of the thesis. Inside: only integers, vectors and lists of integers."""
import heapq
import math

import numpy as np

try:
    from numba import njit
    COMPILED = True
except ImportError:                                       # same code, not compiled
    COMPILED = False

    def njit(*a, **k):
        return (lambda f: f) if not (a and callable(a[0])) else a[0]

SEED, FRESH, RAIL, WALK, OPAQUE = 0, 1, 2, 3, 4      # states of a label at a stop (README.md)
STATES = 5
MACRO = 'documented_station_macro_assumed_time'
SURFACE = 'B3_surface_q1_exploratory'
INF = 2 ** 31 - 1
SEED_LABEL, RIDE, WALK_LEG = 0, 1, 2                  # kinds of label


class Rete:
    """A network as vectors. Stops, runs and calls keep the order of the network they come from."""

    def __init__(self, net, anchors, guard_modes=('rail',), max_edge=900, strict=True):
        ids = dict.fromkeys(net.stops)
        for t in net.trips:
            ids.update(dict.fromkeys(c.stop for c in t.stops))
        for s, edges in net.foot.items():
            ids.update(dict.fromkeys([s, *(e[0] for e in edges)]))
        self.ids = list(ids)
        self.index = ix = {s: i for i, s in enumerate(self.ids)}
        self.N, self.T = len(self.ids), len(net.trips)
        self.trip_len = np.array([len(t.stops) for t in net.trips], np.int64)
        self.trip_start = np.concatenate([[0], np.cumsum(self.trip_len)[:-1]]).astype(np.int64) if self.T else np.zeros(0, np.int64)
        C = int(self.trip_len.sum())
        self.call_stop, self.call_arr, self.call_dep, self.call_drop = (np.zeros(C, np.int32) for _ in range(4))
        self.trip_rail = np.array([t.mode in guard_modes for t in net.trips], np.bool_)
        k = 0
        for t in net.trips:
            for c in t.stops:
                self.call_stop[k], self.call_arr[k], self.call_dep[k], self.call_drop[k] = ix[c.stop], c.arr, c.dep, c.dropoff
                k += 1
        # boardings of every stop by departure, then run, then position: BatchRouter.boardings
        ptr, dep, trip, pos = [0], [], [], []
        for s in self.ids:
            for b in sorted(net.boardings.get(s, ()), key=lambda r: (r[2], r[0], r[1])):
                trip.append(b[0]); pos.append(b[1]); dep.append(b[2])
            ptr.append(len(dep))
        self.b_start, self.b_len = np.array(ptr[:-1], np.int64), np.diff(np.array(ptr, np.int64))
        self.b_dep, self.b_trip, self.b_pos = np.array(dep, np.int32), np.array(trip, np.int32), np.array(pos, np.int32)
        self.guard_modes, self.max_edge, self.anchors = tuple(guard_modes), max_edge, anchors
        # walking links that some state can use, in the order of the network: 1 = station link (to OPAQUE), 2 = walk between anchors (to WALK)
        ptr, to, dt, kind, src, whole = [0], [], [], [], [], True
        for s in self.ids:
            for d, sec, dist, status, method in net.foot.get(s, ()):
                if not math.isfinite(dist) or not 0 <= dist <= max_edge or sec <= 0:
                    continue
                if method == MACRO:
                    k = 1 if status == 'candidate' else 0
                elif (method != SURFACE and status != 'verified') or s not in anchors or d not in anchors:
                    k = 0
                else:
                    k = 2
                if k:
                    whole &= int(sec) == sec
                    to.append(ix[d]); dt.append(int(sec)); kind.append(k); src.append((sec, dist, status, method))
            ptr.append(len(to))
        self.f_src, self.whole = src, whole               # the link as the network gives it; whole: all the times are whole seconds
        if not whole and strict:
            raise ValueError('walking time not in whole seconds')
        self.f_ptr, self.f_to, self.f_dt, self.f_kind = np.array(ptr, np.int64), np.array(to, np.int32), np.array(dt, np.int32), np.array(kind, np.int8)

    def vectors(self):
        return (self.N, self.T, self.trip_start, self.trip_len, self.call_stop, self.call_arr, self.call_dep, self.call_drop, self.trip_rail,
                self.b_start, self.b_len, self.b_dep, self.b_trip, self.b_pos, self.f_ptr, self.f_to, self.f_dt, self.f_kind)

    def derive(self, base, net):
        """The vectors of `net`, a network made from `base` (the network of these vectors) by changing some runs: the runs
        and the lists of departures that are the same objects are not read again; those changed are written after the
        others. The same stops and walking links are required: otherwise everything is made again."""
        if net.foot is not base.foot or net.stops is not base.stops or len(net.trips) < self.T:
            return Rete(net, self.anchors, self.guard_modes, self.max_edge)
        ix = self.index
        changed = [k for k in range(self.T) if net.trips[k] is not base.trips[k]] + list(range(self.T, len(net.trips)))
        if any(c.stop not in ix for k in changed for c in net.trips[k].stops):
            return Rete(net, self.anchors, self.guard_modes, self.max_edge)
        R = object.__new__(Rete)
        R.__dict__.update(self.__dict__)
        R.T = len(net.trips)
        start, size = list(self.trip_start) + [0] * (R.T - self.T), list(self.trip_len) + [0] * (R.T - self.T)
        stop, arr, dep, drop, at = [], [], [], [], len(self.call_stop)
        for k in changed:
            t = net.trips[k]
            start[k], size[k] = at + len(stop), len(t.stops)
            for c in t.stops:
                stop.append(ix[c.stop]); arr.append(c.arr); dep.append(c.dep); drop.append(c.dropoff)
        R.trip_start, R.trip_len = np.array(start, np.int64), np.array(size, np.int64)
        R.call_stop, R.call_arr, R.call_dep, R.call_drop = (np.concatenate([a, np.array(b, np.int32)]) for a, b in
                                                            ((self.call_stop, stop), (self.call_arr, arr), (self.call_dep, dep), (self.call_drop, drop)))
        R.trip_rail = np.concatenate([self.trip_rail, np.array([net.trips[k].mode in self.guard_modes for k in range(self.T, R.T)], np.bool_)])
        for k in changed:
            if k < self.T:
                R.trip_rail[k] = net.trips[k].mode in self.guard_modes
        b_start, b_len, dep, trip, pos, at = self.b_start.copy(), self.b_len.copy(), [], [], [], len(self.b_dep)
        for s in set(net.boardings) | set(base.boardings):
            new = net.boardings.get(s, ())
            if new is base.boardings.get(s, ()):
                continue
            k = ix[s]
            b_start[k], b_len[k] = at + len(dep), len(new)
            for b in sorted(new, key=lambda r: (r[2], r[0], r[1])):
                trip.append(b[0]); pos.append(b[1]); dep.append(b[2])
        R.b_start, R.b_len = b_start, b_len
        R.b_dep, R.b_trip, R.b_pos = (np.concatenate([a, np.array(b, np.int32)]) for a, b in ((self.b_dep, dep), (self.b_trip, trip), (self.b_pos, pos)))
        return R


@njit(cache=True)
def _label(L, n, stop, when, parent, kind, a, b, c):
    """Writes label n; the table doubles when it is full."""
    if n == L.shape[0]:
        M = np.empty((2 * n, 7), np.int64)
        M[:n] = L
        L = M
    L[n, 0], L[n, 1], L[n, 2], L[n, 3], L[n, 4], L[n, 5], L[n, 6] = stop, when, parent, kind, a, b, c
    return L


@njit(cache=True)
def _search(N, T, trip_start, trip_len, call_stop, call_arr, call_dep, call_drop, trip_rail, b_start, b_len, b_dep, b_trip, b_pos, f_ptr, f_to, f_dt, f_kind,
            seeds, at, H, K, buffer, rail_change):
    """TrainChangeRouter.route_from_seeds with every stop as a destination. Returns the best arrival and label of every
    stop and the table of the labels: stop, time, parent, kind, and (run, boarding position, alighting position) or (from stop, 0, 0)."""
    h = at + H
    L, n = np.empty((4096, 7), np.int64), 1               # label 0 is not used: -1 means none
    L[0] = 0
    cur_time, cur_lab = np.full(N * STATES, INF, np.int64), np.full(N * STATES, -1, np.int64)
    nxt_time, nxt_lab = np.full(N * STATES, INF, np.int64), np.full(N * STATES, -1, np.int64)
    cur_order = [0]
    cur_order.pop()
    for s in seeds:                                       # all the seeds leave at `at`, with no wait before boarding
        k = s * STATES + SEED
        L = _label(L, n, s, at, -1, SEED_LABEL, 0, 0, 0)
        cur_time[k], cur_lab[k] = at, n
        n += 1
        cur_order.append(k)
    best_time, best_lab = np.full(N, INF, np.int64), np.full(N, -1, np.int64)
    c_round = np.full(T, -1, np.int64)                    # the round in which a run was last a candidate
    c1_pos, c1_lab, c2_pos, c2_lab = np.zeros(T, np.int64), np.zeros(T, np.int64), np.zeros(T, np.int64), np.zeros(T, np.int64)
    for r in range(K + 1):
        # ---- walking links from the labels of this round (CompositionRouter.closure)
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
            s, st = k // STATES, k % STATES
            for e in range(f_ptr[s], f_ptr[s + 1]):
                d, kind = f_to[e], f_kind[e]
                if st == RAIL and d == s:
                    continue
                if kind == 1:
                    if st == WALK or st == OPAQUE:
                        continue
                    new = OPAQUE
                else:
                    if st == OPAQUE:
                        continue
                    new = WALK
                arr = t + f_dt[e]
                nk = d * STATES + new
                if arr > h or cur_time[nk] <= arr:
                    continue
                L = _label(L, n, d, arr, cur_lab[k], WALK_LEG, s, 0, 0)
                if cur_time[nk] == INF:
                    cur_order.append(nk)
                cur_time[nk], cur_lab[nk] = arr, n
                n += 1
                heapq.heappush(pq, (int(arr), serial, nk))
                serial += 1
        # ---- the best label of every stop so far
        for k in cur_order:
            s = k // STATES
            if cur_time[k] < best_time[s]:
                best_time[s], best_lab[s] = cur_time[k], cur_lab[k]
        if r == K or len(cur_order) == 0:
            break
        # ---- the runs that can be boarded, with the two lowest boarding positions at different stops
        cand = [0]
        cand.pop()
        for k in cur_order:
            s, st = k // STATES, k % STATES
            lag = 0 if st == SEED else (rail_change if st == RAIL else buffer)
            lo = b_start[s]
            hi = lo + b_len[s]
            a = lo + np.searchsorted(b_dep[lo:hi], cur_time[k] + lag, side='left')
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
        # ---- riding them
        nxt_order = [0]
        nxt_order.pop()
        for tid in cand:
            base, size = trip_start[tid], trip_len[tid]
            new = RAIL if trip_rail[tid] else FRESH
            for j in range(c1_pos[tid] + 1, size):
                arr = call_arr[base + j]
                if arr > h:
                    break
                if call_drop[base + j] != 0:
                    continue
                d = call_stop[base + j]
                nk = d * STATES + new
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


def search(R, seeds, at, horizon, boardings=4, buffer=45, rail_change=300):
    return _search(*R.vectors(), np.array(seeds, np.int64), at, horizon, boardings, buffer, max(rail_change, buffer))


def legs(P, lab):
    """The legs of the path that ends at label `lab`, first to last: (kind, stop, when, a, b, c) as in the table of the labels."""
    out = []
    while lab > 0 and P[lab, 2] > 0:
        stop, when, parent, kind, a, b, c = (int(x) for x in P[lab])
        out.append((kind, stop, when, a, b, c))
        lab = parent
    return out[::-1]


def rides(P, lab):
    return [(a, b, c) for kind, _, _, a, b, c in legs(P, lab) if kind == RIDE]
