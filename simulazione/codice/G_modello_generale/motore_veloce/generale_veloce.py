#!/usr/bin/env python3
"""The general model (generale.Net) on the fast engine: the same network, zones, interruptions and counts; only who
searches changes. generale.py is not touched: NetVeloce takes from it everything but the three methods that search.

    net = NetVeloce.load(date, radius=400, rail_change=300, profile='centrale')      # as Net.load

The routers that generale.py makes are kept as they are and used only to say which network and which horizon."""
from __future__ import annotations

import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import numpy as np

import generale as G
import veloce as V
from veloce import njit


@njit(cache=True)
def _zones(best, lab, dest, zone, Z):
    """Arrival and label of every zone: the earliest among its stops, the first in the order of `dest` when equal (Net.search)."""
    arr, zl = np.full(Z, -1, np.int32), np.full(Z, -1, np.int64)
    for k in range(len(dest)):
        s = dest[k]
        if lab[s] < 0:
            continue
        z = zone[k]
        if arr[z] < 0 or best[s] < arr[z]:
            arr[z], zl[z] = best[s], lab[s]
    return arr, zl


@njit(cache=True)
def _rides(P, zl):
    """(number of rides of the path to every zone, the rides of all the paths one after the other, first to last)."""
    Z = len(zl)
    n = np.zeros(Z, np.int32)
    for z in range(Z):
        l = zl[z]
        while l > 0 and P[l, 2] > 0:
            n[z] += P[l, 3] == V.RIDE
            l = P[l, 2]
    out, end = np.zeros((n.sum(), 3), np.int32), 0
    for z in range(Z):
        end += n[z]
        k, l = end, zl[z]
        while l > 0 and P[l, 2] > 0:
            if P[l, 3] == V.RIDE:
                k -= 1
                out[k, 0], out[k, 1], out[k, 2] = P[l, 4], P[l, 5], P[l, 6]
            l = P[l, 2]
    return n, out


class NetVeloce(G.Net):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self._base = self._cut = None
        if self.Z:
            self.origin(0, 0)                              # compiles what is to be compiled, before any process is born

    def rete(self, network):
        """The vectors of a network: of the one without interruptions, kept, or of the last one with an interruption."""
        if network is self.base:
            if self._base is None:
                self._base = self._vectors(network)
            return self._base
        if self._cut is None or self._cut.network is not network:
            self._cut = self._vectors(network)
        return self._cut

    def _vectors(self, network):
        """Of a network with an interruption only what changed is read (Rete.derive): made by Net.apply, it shares the rest with the base."""
        R = V.Rete(network, self.anchors) if network is self.base else self.rete(self.base).derive(self.base, network)
        R.network, R.line = network, {}
        R.dest = np.array([R.index[s] for s in self.dest], np.int64)
        R.zone = np.array([self.zone_of[s] for s in self.dest], np.int64)
        R.seeds = [np.array([R.index[s] for s in z['stops']], np.int64) for z in self.zones]
        return R

    def apply(self, case):
        """As Net.apply; the vectors of the network with the interruption are made here, before any process is born."""
        net, hits = super().apply(case)
        self.rete(net)
        return net, hits

    def search(self, rt, i, t):
        """As Net.search, with rt saying only which network and how far; the labels are (label of each zone, table, vectors)."""
        R = self.rete(rt.net)
        best, lab, P = V._search(*R.vectors(), R.seeds[i], t, rt.H, rt.K, rt.buffer, rt.rail_change)
        arr, zl = _zones(best, lab, R.dest, R.zone, self.Z)
        return arr, (zl, P, R)

    def rides_of(self, lab, j):
        """The rides of the path to zone j: (run id, boarding position, alighting position, departure), first to last."""
        zl, P, R = lab
        return [(R.network.trips[x].trip_id, b, e, int(R.call_dep[R.trip_start[x] + b])) for x, b, e in V.rides(P, int(zl[j]))]

    def origin(self, i, t):
        arr, (zl, P, R) = self.search(self.router, i, t)
        n, rides = _rides(P, zl)
        return arr, n, rides

    def replan(self, ctx, i):
        B, t, hit, bad, rt, long = ctx
        runs, lost_lines, new_lines, on_foot = B['rides'][:, 0], Counter(), Counter(), 0
        near = (B['arr'][i][hit[i]] - t).max() > G.HORIZON - 900
        a, lab = self.search(long if near else rt, int(i), t)
        if not near and (a[hit[i]] < 0).any():
            a, lab = self.search(long, int(i), t)
        zl, P, R = lab
        n, rides = _rides(P, zl)
        end = np.cumsum(n)
        for j in np.where(hit[i])[0]:
            p = i * self.Z + j
            s = slice(B['ptr'][p], B['ptr'][p + 1])
            old = {self.lines[r] for r in runs[s]}
            lost_lines.update({self.lines[r] for r in runs[s][bad[s]]})
            if a[j] >= 0:
                now = set()
                for x in rides[end[j] - n[j]:end[j], 0]:
                    x = int(x)
                    if x not in R.line:
                        R.line[x] = self.line_of(R.network.trips[x].trip_id)
                    now.add(R.line[x])
                new_lines.update(now - old)
                on_foot += not now
        return a, lost_lines, new_lines, on_foot
