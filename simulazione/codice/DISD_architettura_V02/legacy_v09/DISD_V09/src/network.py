#!/usr/bin/env python3
"""Routing a orario programmato, in-memory round-based timetable scanner.
No real-time delay is inferred. Candidate footpaths are exploratory only.
"""
import argparse
import csv
import heapq
import json
import sqlite3
import time
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

@dataclass
class StopCall:
    stop: str
    arr: int
    dep: int
    pickup: int
    dropoff: int

@dataclass
class Trip:
    trip_id: str
    route_id: str
    mode: str
    stops: list

@dataclass
class Label:
    stop: str
    when: int
    parent: object = None
    leg: dict = None

def clock(t):
    return f"{t//3600:02}:{t//60%60:02}:{t%60:02}"

def seconds(s):
    parts = [int(p) for p in s.split(":")]
    if len(parts) == 2: parts.append(0)
    if len(parts) != 3 or min(parts) < 0 or parts[1] > 59 or parts[2] > 59:
        raise ValueError("Orario richiesto HH:MM o HH:MM:SS (ore GTFS >=24 ammesse)")
    return parts[0]*3600 + parts[1]*60 + parts[2]

class Network:
    def __init__(self):
        self.trips=[]
        self.boardings=defaultdict(list)
        self.stops={}
        self.foot=defaultdict(list)
        self.modes={}
        self.stats={}

    @classmethod
    def from_sqlite(cls, db_path, service_date="2026-11-12"):
        n=cls(); t0=time.monotonic()
        date_key = service_date.replace("-", "")
        con=sqlite3.connect(db_path)
        try:
            for sid,name,lat,lon,feed in con.execute(
                "SELECT stop_id,name,lat,lon,feed_code FROM transit_stop"):
                n.stops[sid]={"name":name,"lat":lat,"lon":lon,"feed":feed}
            tripmeta = dict((tid,(rid,mode)) for tid,rid,mode in con.execute(
                """SELECT t.trip_id,t.route_id,r.mode
                   FROM scheduled_trip t JOIN transit_route r
                        ON t.route_id=r.route_id
                   WHERE t.service_date=?""",(date_key,)))
            current_id=None
            cur_stops=[]
            per_trip=0
            def save():
                nonlocal per_trip
                if current_id is None: return
                if len(cur_stops)<2: return
                rid,mode=tripmeta[current_id]
                idx=len(n.trips)
                obj=Trip(current_id,rid,mode,cur_stops.copy())
                n.trips.append(obj)
                for pos,c in enumerate(obj.stops[:-1]):
                    if c.pickup==0:
                        n.boardings[c.stop].append((idx,pos,c.dep))
                per_trip+=1
            sql="""SELECT c.trip_id,c.stop_id,c.arrival_sec,c.departure_sec,
                          COALESCE(c.pickup_type,0),COALESCE(c.dropoff_type,0)
                   FROM stop_call c
                   JOIN scheduled_trip t ON t.trip_id=c.trip_id
                   WHERE t.service_date=?
                   ORDER BY c.trip_id,c.seq"""
            count=0
            for tid,sid,arr,dep,pick,drop in con.execute(sql,(date_key,)):
                if tid!=current_id:
                    save()
                    cur_stops=[]
                    current_id=tid
                cur_stops.append(StopCall(sid,int(arr),int(dep),int(pick),int(drop)))
                count+=1
            save()
        finally:
            con.close()
        n.stats={"trips":per_trip,"stop_calls":count,
                 "stops":len(n.stops),"boarding_stops":len(n.boardings),
                 "seconds_to_load":round(time.monotonic()-t0,2)}
        return n

    def load_walk_csv(self, path, exploratory=False,
                      walk_speed_mps=1.2, padding_sec=90,
                      max_edge_m=900, max_snap_m=75):
        """CSV con direzioni esplicite; candidate SOLO con exploratory=True."""
        num=0
        with open(path,newline="",encoding="utf-8-sig") as f:
            for r in csv.DictReader(f):
                origin=r.get("from_stop_id") or r.get("from")
                dest=r.get("to_stop_id") or r.get("to")
                if origin==dest or origin not in self.stops or dest not in self.stops:
                    continue
                status=(r.get("status") or "candidate").lower()
                if status!="verified" and not exploratory: continue
                raw=r.get("walk_distance_m") or r.get("approx_endpoint_to_endpoint_m")
                try: distance=float(raw)
                except (TypeError,ValueError): continue
                if not (0<distance<=max_edge_m): continue
                snap1=float(r.get("snap_from_m") or r.get("snap_origin_m") or 0)
                snap2=float(r.get("snap_to_m") or r.get("snap_dest_m") or 0)
                if max(snap1,snap2)>max_snap_m: continue
                val=r.get("walking_time_sec")
                if val:
                    duration=int(val)
                else:
                    import math
                    duration=int(math.ceil(distance / walk_speed_mps))+padding_sec
                if duration<=0: continue
                self.foot[origin].append((dest,duration,distance,status,
                     r.get("method") or "osm_candidate"))
                num+=1
        return num

    def _walk_relax(self, best, seed=None, max_edge_m=900):
        """Dijkstra su archi pedonali nonnegativi, limitati PER ARCO.
        Non è un vincolo cumulativo ai metri camminati."""
        if seed is None: seed=best
        heap=[]
        seq=0
        for stop,lab in seed.items():
            heapq.heappush(heap,(lab.when,seq,stop))
            seq+=1
        updates={}
        while heap:
            t,_,sid=heapq.heappop(heap)
            lab=best.get(sid)
            if lab is None or lab.when!=t:continue
            for to,dt,dm,status,method in self.foot.get(sid,()):
                if dm>max_edge_m:continue
                newt=lab.when+dt
                old=best.get(to)
                if old is None or newt<old.when:
                    step={"type":"walk","from":sid,"to":to,
                          "departure":lab.when,"arrival":newt,
                          "distance_m":round(dm,1),
                          "status":status,"method":method}
                    newlab=Label(to,newt,lab,step)
                    best[to]=newlab;updates[to]=newlab
                    heapq.heappush(heap,(newt,seq,to));seq+=1
        return updates

    def route(self, src, dst, departure_sec,
              max_boardings=4,horizon_sec=5*3600,
              interchange_buffer_sec=45,
              max_edge_walk_m=900,
              allowed_modes=None,
              trip_delays=None, suspended_routes=None):
        """Earliest-arrival con K imbarchi, senza vincoli di capienza.
        Ritorna sequenza ricostruibile di corse/footpath e tempi GTFS."""
        if src not in self.stops or dst not in self.stops:
            raise KeyError("stop_id sconosciuto: usarne uno dal database")
        cur={src:Label(src,departure_sec)}
        self._walk_relax(cur,max_edge_m=max_edge_walk_m)
        horizon=departure_sec+horizon_sec
        trip_delays=trip_delays or {}
        suspended_routes=set(suspended_routes or ())
        if any(int(d)<0 for d in trip_delays.values()):
            raise ValueError("Il prototipo accetta solo ritardi non negativi")
        audits=[]
        for round_idx in range(1,max_boardings+1):
            candidates={}
            for stop,lab in cur.items():
                ready=lab.when + (interchange_buffer_sec if lab.parent is not None else 0)
                if ready>horizon: continue
                for tripidx,pos,dep in self.boardings.get(stop,()):
                    tripobj=self.trips[tripidx]
                    if tripobj.route_id in suspended_routes: continue
                    effective_departure=dep+int(trip_delays.get(tripobj.trip_id,0))
                    if effective_departure<ready or effective_departure>horizon:continue
                    if allowed_modes and tripobj.mode not in allowed_modes:
                        continue
                    prior=candidates.get(tripidx)
                    if prior is None or pos<prior[0]:
                        candidates[tripidx]=(pos,lab)
            nxt=dict(cur)
            improved={}
            for tidx,(pos,src_label) in candidates.items():
                trip=self.trips[tidx];board=trip.stops[pos]
                delay=int(trip_delays.get(trip.trip_id,0))
                for alight_pos, call in enumerate(trip.stops[pos+1:],start=pos+1):
                    effective_arrival=call.arr+delay
                    if effective_arrival>horizon:break
                    if call.dropoff!=0:continue
                    old=nxt.get(call.stop)
                    if old is not None and old.when<=effective_arrival:continue
                    leg={"type":"ride","from":board.stop,"to":call.stop,
                         "departure":board.dep+delay,"arrival":effective_arrival,
                         "trip_id":trip.trip_id,
                         "board_pos":pos,"alight_pos":alight_pos,
                         "route_id":trip.route_id,"mode":trip.mode}
                    nl=Label(call.stop,effective_arrival,src_label,leg)
                    nxt[call.stop]=nl;improved[call.stop]=nl
            walks=self._walk_relax(nxt,improved,max_edge_m=max_edge_walk_m)
            current_best=nxt.get(dst)
            audits.append({"round":round_idx,"candidate_trips":len(candidates),
                           "improved_stops":len(improved),
                           "walk_improvements":len(walks),
                           "known_stops":len(nxt),
                           "best_arrival":current_best.when if current_best else None})
            if not improved and not walks: break
            cur=nxt
        final=cur.get(dst)
        result={"status":"found" if final else "no_path",
                "origin":src,"destination":dst,
                "depart_sec":departure_sec,
                "arrival_sec":final.when if final else None,
                "duration_sec":final.when-departure_sec if final else None,
                "max_boardings":max_boardings,
                "round_audit":audits,"legs":[]}
        if final:
            r=final
            while r and r.parent:
                if r.leg:result["legs"].append(r.leg)
                r=r.parent
            result["legs"].reverse()
            result["transfers_unverified"]=any(
                x["type"]=="walk" and x["status"]!="verified"
                for x in result["legs"])
            result["boardings"]=sum(l["type"]=="ride" for l in result["legs"])
            result["modes_used"]=sorted(set(l["mode"] for l in result["legs"]
                                        if l["type"]=="ride"))
        return result

def cli():
    p=argparse.ArgumentParser()
    p.add_argument("--db",required=True)
    p.add_argument("--walks")
    p.add_argument("--exploratory",action="store_true")
    p.add_argument("--origin",required=True)
    p.add_argument("--destination",required=True)
    p.add_argument("--depart",default="08:00:00")
    p.add_argument("--date",default="2026-11-12")
    p.add_argument("--max-boardings",type=int,default=4)
    p.add_argument("--max-duration-hours",type=float,default=5)
    p.add_argument("--transfer-buffer",type=int,default=45)
    p.add_argument("--max-edge-walk-m",type=float,default=900)
    p.add_argument("--walk-speed",type=float,default=1.2)
    p.add_argument("--walk-padding",type=int,default=90)
    p.add_argument("--allowed-modes",default="bus,tram,metro,rail")
    p.add_argument("--scenario-json",
                   help="Overlay JSON con trip_delays e suspended_routes; mai modifica il GTFS")
    p.add_argument("--output-json")
    a=p.parse_args()
    t=time.monotonic()
    net=Network.from_sqlite(a.db,a.date)
    w=net.load_walk_csv(a.walks,a.exploratory,
             a.walk_speed,a.walk_padding,a.max_edge_walk_m) if a.walks else 0
    scenario=json.loads(Path(a.scenario_json).read_text(encoding="utf8")) if a.scenario_json else {}
    output=net.route(a.origin,a.destination,seconds(a.depart),
                a.max_boardings,int(a.max_duration_hours*3600),
                a.transfer_buffer,a.max_edge_walk_m,
                set(a.allowed_modes.split(",")),
                scenario.get("trip_delays"),scenario.get("suspended_routes"))
    output["scenario"]=scenario
    output["network_stats"]=net.stats
    output["footpath_count"]=w
    output["runtime_seconds"]=round(time.monotonic()-t,2)
    output["note"]="GTFS programmato; trasferimenti candidate solo esplorativi."
    data=json.dumps(output,ensure_ascii=False,indent=2)
    if a.output_json: Path(a.output_json).write_text(data,encoding="utf8")
    print(data)

if __name__ == "__main__": cli()
