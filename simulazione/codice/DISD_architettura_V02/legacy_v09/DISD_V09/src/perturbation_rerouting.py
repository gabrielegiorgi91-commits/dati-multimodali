#!/usr/bin/env python3
# coding: utf-8
"""Prototype V07: informationally valid rerouting from a reached *stop*.

All perturbations are SYNTHETIC in this release. The timetable and OSM footpaths
are sourced from real data, but station access is NOT physically certified.

Model scope: fixed, date-specific GTFS. Segment closures are modelled as vehicle
terminations at the upstream stop, not evacuations on an in-progress segment.
No occupancy, headway control, recovery, vehicle circulation, or empirical delay
calibration is claimed.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
import json
from typing import Iterable

from network import Network, StopCall, Trip, seconds, clock

ALLOWED = frozenset(("segment_delay", "segment_closure", "stop_closure", "trip_cancellation"))

@dataclass(frozen=True)
class Perturbation:
    event_id: str
    kind: str
    start: int
    end: int
    known_at: int
    route_id: str | None = None
    trip_id: str | None = None
    mode: str | None = None
    from_stop: str | None = None
    to_stop: str | None = None
    stop_id: str | None = None
    delay_sec: int = 0

    def __post_init__(self):
        if self.kind not in ALLOWED:
            raise ValueError(f"Tipo di evento non previsto: {self.kind}")
        if not (0 <= self.start < self.end and self.known_at >= 0):
            raise ValueError("Inizio/fine o known_at errati")
        if self.kind in {"segment_delay", "segment_closure"} and not (self.mode or self.route_id or self.trip_id):
            raise ValueError("Il segmento richiede almeno un filtro per modalita, route o corsa")
        if self.kind == "segment_delay" and not (self.delay_sec > 0 and self.from_stop and self.to_stop):
            raise ValueError("Il ritardo richiede durata positiva e segmento da/a")
        if self.kind == "segment_closure" and not (self.from_stop and self.to_stop):
            raise ValueError("La chiusura richiede un segmento identificabile")
        if self.kind == "stop_closure" and not self.stop_id:
            raise ValueError("La chiusura fermata richiede stop_id")
        if self.kind == "trip_cancellation" and not self.trip_id:
            raise ValueError("La cancellazione richiede trip_id")

    @classmethod
    def from_dict(cls, d: dict) -> "Perturbation":
        keys = {"event_id", "kind", "start", "end", "known_at", "route_id", "trip_id", "mode",
                "from_stop", "to_stop", "stop_id", "delay_sec"}
        extra = set(d) - keys
        if extra:
            raise ValueError(f"Campi perturbazione sconosciuti: {sorted(extra)}")
        def as_second(x): return seconds(x) if isinstance(x, str) else int(x)
        vals = d.copy()
        for k in ("start", "end", "known_at"):
            if k not in vals:
                raise ValueError(f"Campo evento obbligatorio: {k}")
            vals[k] = as_second(vals[k])
        return cls(**vals)

    def matches_vehicle(self, trip: Trip):
        if self.mode is not None and self.mode != trip.mode:
            return False
        if self.route_id is not None and self.route_id != trip.route_id:
            return False
        if self.trip_id is not None and self.trip_id != trip.trip_id:
            return False
        return True


def build_view(base: Network, events: Iterable[Perturbation], asof: int | None) -> tuple[Network, dict]:
    """Read-only source + independently materialized view.

    With asof=decision time: only publicly known events are applied.
    With asof=None: scenario truth/oracle view (evaluation only).

    Delay is added to all subsequent timetable calls (no recovery); a closure
    truncates a vehicle at the upstream stop if its segment traversal is in
    the closure window. This is a declared simplifying physical assumption.
    """
    event_list = list(events)
    if len({e.event_id for e in event_list}) != len(event_list):
        raise ValueError("Duplicated event_id")
    selected = [e for e in event_list if asof is None or e.known_at <= asof]
    selected.sort(key=lambda e: (e.start, e.event_id))
    n = Network()
    n.stops = base.stops  # read-only lookup
    n.foot = base.foot    # inherited, never modified here
    n.modes = base.modes
    n.boardings = defaultdict(list)
    audit = {"all_event_ids": [e.event_id for e in event_list],
             "visible_event_ids": [e.event_id for e in selected],
             "scenario_truth_view": asof is None, "asof_service_sec": asof,
             "retimed_trips": 0, "truncated_trips": 0, "cancelled_trips": 0,
             "stop_passages_closed": 0}

    for orig in base.trips:
        relevant = [e for e in selected if e.matches_vehicle(orig)]
        if any(e.kind == "trip_cancellation" and e.start <= orig.stops[0].dep < e.end
               for e in relevant):
            audit["cancelled_trips"] += 1
            continue
        calls = []
        cumulative_delay = 0
        truncated = False
        for j, c in enumerate(orig.stops):
            # The additional travel time on a segment j-1 -> j affects the
            # arrival at j AND all later times; hence calculate before appending.
            if j > 0:
                prev = orig.stops[j - 1]
                current_segment_dep = prev.dep + cumulative_delay
                for e in relevant:
                    if not (e.start <= current_segment_dep < e.end):
                        continue
                    if e.from_stop != prev.stop or e.to_stop != c.stop:
                        continue
                    if e.kind == "segment_closure":
                        truncated = True
                        break
                    if e.kind == "segment_delay":
                        cumulative_delay += e.delay_sec
                if truncated:
                    # Keep the upstream stop as last usable alighting point,
                    # explicitly forbidding traversal of the blocked segment.
                    break
            arr = c.arr + cumulative_delay
            dep = c.dep + cumulative_delay
            pickup, dropoff = c.pickup, c.dropoff
            for e in relevant:
                if e.kind == "stop_closure" and e.stop_id == c.stop and (e.start <= arr < e.end or e.start <= dep < e.end):
                    pickup, dropoff = 1, 1
                    audit["stop_passages_closed"] += 1
            calls.append(StopCall(c.stop, arr, dep, pickup, dropoff))
        if cumulative_delay > 0:
            audit["retimed_trips"] += 1
        if truncated:
            audit["truncated_trips"] += 1
        if len(calls) >= 2:
            index = len(n.trips)
            new = Trip(orig.trip_id, orig.route_id, orig.mode, calls)
            n.trips.append(new)
            for pos, c in enumerate(calls[:-1]):
                if c.pickup == 0:
                    n.boardings[c.stop].append((index, pos, c.dep))
    n.stats = {"trips_after_events": len(n.trips),
               "boarding_stops_after_events": len(n.boardings)}
    return n, audit


def reroute_at_stop(base: Network, at_stop: str, at_time: int, destination: str,
                    events: Iterable[Perturbation],
                    max_boardings: int = 4, horizon_sec: int = 5*3600) -> dict:
    """Correct decision as of notification time, from REACHED stop only.

    Even if an actual event started earlier, only messages with
    known_at <= at_time influence the decision. No 'oracle' peeking.
    """
    if not isinstance(at_time, int) or at_time < 0:
        raise ValueError("at_time must be nonnegative service seconds")
    net, audit = build_view(base, events, asof=at_time)
    result = net.route(at_stop, destination, at_time,
                       max_boardings=max_boardings, horizon_sec=horizon_sec)
    result["decision_asof_sec"] = at_time
    result["decision_location"] = at_stop
    result["view_audit"] = audit
    result["model_scope"] = "stop-state reactive shortest estimated arrival; no clairvoyance"
    return result


def evaluate_route_path(path: dict, truth: Network, origin_time: int) -> dict:
    """Check the chosen *fixed* legs against a realized timetable.

    Does NOT re-optimize with future knowledge. A trip leg is feasible only
    if the identical trip's same boarding/alighting stops remain valid in
    the realized model and its actual departure can still be caught. Walks
    use declared fixed durations; station accesses remain uncertified.
    """
    if path.get("status") != "found":
        return {"status": "no_decision", "realized_arrival_sec": None}
    current = origin_time
    where = path["origin"]
    by_id = {t.trip_id: t for t in truth.trips}
    previous_kind = None
    for leg in path["legs"]:
        if leg["from"] != where:
            return {"status": "invalid_leg_chain", "realized_arrival_sec": None}
        if leg["type"] == "walk":
            current += leg["arrival"] - leg["departure"]
            where = leg["to"]
            previous_kind = "walk"
            continue
        trip = by_id.get(leg["trip_id"])
        if trip is None:
            return {"status": "trip_cancelled", "realized_arrival_sec": None}
        board_pos = leg.get("board_pos")
        alight_pos = leg.get("alight_pos")
        ready = current + (45 if previous_kind is not None else 0)
        if board_pos is not None and alight_pos is not None:
            if (board_pos >= len(trip.stops) or alight_pos >= len(trip.stops)
                    or alight_pos <= board_pos):
                return {"status": "interrupted_leg", "realized_arrival_sec": None}
            board_call, drop = trip.stops[board_pos], trip.stops[alight_pos]
            if board_call.stop != where or board_call.pickup != 0 or board_call.dep < ready:
                return {"status": "boarding_not_possible", "realized_arrival_sec": None}
            if drop.stop != leg["to"] or drop.dropoff != 0:
                return {"status": "interrupted_leg", "realized_arrival_sec": None}
        else:
            # Compatibility with older route payloads; loops through one stop
            # more than once cannot be disambiguated without board_pos.
            pos = next((i for i,c in enumerate(trip.stops) if c.stop == where and c.pickup == 0 and c.dep >= ready), None)
            if pos is None:
                return {"status": "boarding_not_possible", "realized_arrival_sec": None}
            drop = next((c for c in trip.stops[pos+1:] if c.stop == leg["to"] and c.dropoff == 0), None)
            if drop is None:
                return {"status": "interrupted_leg", "realized_arrival_sec": None}
        current = drop.arr
        where = leg["to"]
        previous_kind = "ride"
    return {"status": "completed", "realized_arrival_sec": current,
            "realized_remaining_sec": current - origin_time}


def run_example():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--db", required=True)
    p.add_argument("--walks", default=None)
    p.add_argument("--event-json", required=True)
    p.add_argument("--origin", required=True)
    p.add_argument("--destination", required=True)
    p.add_argument("--at", required=True)
    p.add_argument("--exploratory", action="store_true")
    p.add_argument("--output")
    a = p.parse_args()
    base = Network.from_sqlite(a.db)
    if a.walks:
        base.load_walk_csv(a.walks, exploratory=a.exploratory)
    payload = json.loads(Path(a.event_json).read_text(encoding="utf8"))
    events = [Perturbation.from_dict(e) for e in payload["events"]]
    state_t = seconds(a.at)
    nominal = base.route(a.origin, a.destination, state_t)
    result = reroute_at_stop(base, a.origin, state_t, a.destination, events)
    actual, oracle_audit = build_view(base, events, asof=None)
    oracle = actual.route(a.origin, a.destination, state_t)
    evaluated = evaluate_route_path(result, actual, state_t)
    output = {"nominal": nominal, "reactive": result,
              "reactive_evaluated_in_truth": evaluated,
              "oracle_for_experiment_only": oracle,
              "truth_audit": oracle_audit,
              "event_source": "hypothetical/simulated; NOT observed operational incident"}
    txt = json.dumps(output, ensure_ascii=False, indent=2)
    if a.output:
        Path(a.output).write_text(txt, encoding="utf8")
    print(txt)

if __name__ == "__main__":
    run_example()
