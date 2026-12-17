#!/usr/bin/env python3
"""Changing from one train to another (17/12/2026).

The router of the thesis (B3_rail_guard/src/rail_guard.py, kept as it is: its checksum is part of the C1 baseline)
never lets a traveller who gets off a train board another vehicle at the same stop, because no source documented
those changes. On the whole network of Rome that is wrong: nobody could change trains at Termini, Tiburtina,
Ostiense or Trastevere, nor between two trains of a Cotral railway.

Here the change is allowed, `rail_change` seconds after the arrival (RAIL_CHANGE by default). No timetable publishes
a minimum time for it (no transfers.txt in any GTFS): it is an assumption, to be varied. A railway node carries
trains only (mode_network splits the stops served by several modes), so the rule concerns train-train changes alone;
every other change from a train needs a walking link, as before.
With rail_change longer than the horizon this router gives the same itineraries as the one of the thesis (tested)."""
from bisect import bisect_left, bisect_right
from collections import defaultdict

from composition import FRESH, OPAQUE, WALK
from network import Label
from rail_guard import RAIL_LOCKED, RailGuardRouter

RAIL_CHANGE = 300


class TrainChangeRouter(RailGuardRouter):
    def __init__(self, net, *, rail_change=RAIL_CHANGE, **kwargs):
        super().__init__(net, **kwargs)
        if rail_change < 0:
            raise ValueError('negative train change')
        self.rail_change = max(rail_change, self.buffer)

    def lag(self, phase):
        """Seconds between getting off (phase = after_ride(mode)) and the next boarding at the same stop."""
        return self.rail_change if phase == RAIL_LOCKED else self.buffer

    def route_from_seeds(self, origin, at, destinations, seeds, initial_transfer=False, *, initial_phase=FRESH, ready_at=None):
        """As RailGuardRouter.route_from_seeds; the two differences are marked."""
        dests, h = tuple(dict.fromkeys(destinations)), at + self.H
        if initial_phase not in (FRESH, WALK, OPAQUE, RAIL_LOCKED):
            raise ValueError('invalid phase')
        if any(d not in self.net.stops for d in dests):
            raise KeyError('unknown destination')
        cur = {}
        for s, l in seeds.items():
            if not at <= l.when <= h:
                continue
            phase = self.after_ride(l.leg.get('mode')) if l.parent is not None else initial_phase
            lag = self.lag(phase) if l.parent is not None or initial_transfer else 0
            if l.parent is None and ready_at is not None:
                lag = max(0, ready_at - l.when)
            cur[s, phase, lag] = l
        best, wanted = {}, set(dests)
        for r in range(self.K + 1):
            self.closure(cur, h)
            for (s, _, _), l in cur.items():
                if s in wanted and (s not in best or l.when < best[s].when):
                    best[s] = l
            if r == self.K or not cur:
                break
            cand = defaultdict(dict)
            for (s, _, lag), l in cur.items():                  # 1: RAIL_LOCKED is not skipped, its lag is rail_change
                ts, bs = self.boardings(s)
                for tid, pos, dep in bs[bisect_left(ts, l.when + lag):bisect_right(ts, h)]:
                    old = cand[tid].get(s)
                    if old is None or pos < old[0]:
                        cand[tid][s] = (pos, l)
            nxt = {}
            for tid, choices in cand.items():
                tr = self.net.trips[tid]
                opts = sorted(choices.values(), key=lambda x: x[0])[:2]
                phase = self.after_ride(tr.mode)
                for j in range(opts[0][0] + 1, len(tr.stops)):
                    c = tr.stops[j]
                    if c.arr > h:
                        break
                    if c.dropoff != 0:
                        continue
                    k = (c.stop, phase, self.lag(phase))        # 2: the lag depends on the vehicle left
                    if k in nxt and nxt[k].when <= c.arr:
                        continue
                    for pos, l in opts:
                        b = tr.stops[pos]
                        if pos >= j or b.stop == c.stop or c.arr <= b.dep:
                            continue
                        leg = dict(type='ride', **{'from': b.stop, 'to': c.stop}, departure=b.dep, arrival=c.arr, trip_id=tr.trip_id,
                                   route_id=tr.route_id, mode=tr.mode, board_pos=pos, alight_pos=j, phase_after=phase)
                        nxt[k] = Label(c.stop, c.arr, l, leg)
                        break
            cur = nxt
        return {d: self.result(origin, d, at, best.get(d)) for d in dests}

    def replay(self, plan, **kwargs):
        raise NotImplementedError('the real days are run by their own executors, not by replay')
