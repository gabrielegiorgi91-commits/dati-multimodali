"""Composition-aware extension of the V09 batch interface. Static/scheduled GTFS,
fixed knowledge snapshot. The macro rule is conservative, not physical proof.
No change to the objective. Exact boarding rounds and multiple states per stop.
"""
from collections import defaultdict
from bisect import bisect_left,bisect_right
from dataclasses import dataclass
import heapq,itertools,math
from network import Label
from multi_od import BatchRouter

MACRO='documented_station_macro_assumed_time'
SURFACE='B3_surface_q1_exploratory'
FRESH,WALK,OPAQUE='fresh','walk','opaque'

@dataclass(frozen=True)
class WalkClosure:
    origin:str
    destination:str
    start:int
    end:int
    known_at:int
    def __post_init__(self):
        if not 0<=self.start<self.end or self.known_at<0:raise ValueError('invalid closure')

class CompositionRouter(BatchRouter):
    def __init__(self,net,*,surface_anchors=(),policy='exploratory',closures=(),asof=None,**kwargs):
        super().__init__(net,**kwargs)
        if policy not in ('strict','exploratory'):raise ValueError('unknown policy')
        self.policy=policy;self.anchors=set(surface_anchors);self.closures=defaultdict(list)
        if closures and asof is None:raise ValueError('closures require explicit knowledge cutoff')
        for c in closures:
            if c.known_at<=asof:self.closures[c.origin,c.destination].append((c.start,c.end))
        for v in self.closures.values():v.sort()

    def next_phase(self,s,d,phase,status,method):
        if method==MACRO:
            return OPAQUE if self.policy=='exploratory' and status=='candidate' and phase==FRESH else None
        if method!=SURFACE and status!='verified':return None
        if self.policy=='strict' and status!='verified':return None
        # A shared stop ID is insufficient: both physical anchors must be established
        # in the selected endpoint register. Status verified must be qualified upstream.
        if phase==OPAQUE or s not in self.anchors or d not in self.anchors:return None
        return WALK

    def walk_departure(self,s,d,t,dt):
        # Earliest start whose half-open traversal interval misses all visible closures.
        for a,b in self.closures.get((s,d),()):
            if t<b and t+dt>a:t=b
        return t

    def closure(self,labels,horizon):
        serial=itertools.count();pq=[(l.when,next(serial),k) for k,l in labels.items()];heapq.heapify(pq)
        while pq:
            t,_,k=heapq.heappop(pq);s,phase,lag=k;l=labels[k]
            if l.when!=t:continue
            for d,dt,dist,status,method in self.net.foot.get(s,()):
                np=self.next_phase(s,d,phase,status,method)
                if np is None or not math.isfinite(dist) or not 0<=dist<=self.max_edge or dt<=0:continue
                dep=self.walk_departure(s,d,t,dt);arr=dep+dt;nk=(d,np,self.buffer)
                if arr>horizon or nk in labels and labels[nk].when<=arr:continue
                leg=dict(type='walk',**{'from':s,'to':d},departure=dep,arrival=arr,distance_m=dist,status=status,method=method,phase_before=phase,phase_after=np)
                labels[nk]=Label(d,arr,l,leg);heapq.heappush(pq,(arr,next(serial),nk))
        return labels

    def route_many(self,origin,at,destinations,initial_transfer=False,*,initial_phase=FRESH,ready_at=None):
        if origin not in self.net.stops:raise KeyError(origin)
        return self.route_from_seeds(origin,at,destinations,{origin:Label(origin,at)},initial_transfer,initial_phase=initial_phase,ready_at=ready_at)

    def route_from_seeds(self,origin,at,destinations,seeds,initial_transfer=False,*,initial_phase=FRESH,ready_at=None):
        dests=tuple(dict.fromkeys(destinations));h=at+self.H
        if initial_phase not in (FRESH,WALK,OPAQUE):raise ValueError('invalid phase')
        if any(d not in self.net.stops for d in dests):raise KeyError('unknown destination')
        cur={}
        for s,l in seeds.items():
            if not at<=l.when<=h:continue
            phase=FRESH if l.parent is not None else initial_phase
            lag=self.buffer if l.parent is not None or initial_transfer else 0
            if l.parent is None and ready_at is not None:lag=max(0,ready_at-l.when)
            cur[s,phase,lag]=l
        best={};wanted=set(dests)
        for r in range(self.K+1):
            self.closure(cur,h)
            for (s,_,_),l in cur.items():
                if s in wanted and (s not in best or l.when<best[s].when):best[s]=l
            if r==self.K or not cur:break
            # Earliest feasible position dominates later positions on one trip,
            # except that a same-stop/zero-time ride cannot reset the phase.
            # Keep earliest position for each distinct boarding stop, then the two
            # earliest distinct stops suffice for any alighting stop (monotone times).
            cand=defaultdict(dict)
            for (s,_,lag),l in cur.items():
                ts,bs=self.boardings(s)
                for tid,pos,dep in bs[bisect_left(ts,l.when+lag):bisect_right(ts,h)]:
                    old=cand[tid].get(s)
                    if old is None or pos<old[0]:cand[tid][s]=(pos,l)
            nxt={}
            for tid,choices in cand.items():
                tr=self.net.trips[tid];opts=sorted(choices.values(),key=lambda x:x[0])[:2]
                for j in range(opts[0][0]+1,len(tr.stops)):
                    c=tr.stops[j]
                    if c.arr>h:break
                    if c.dropoff!=0:continue
                    k=(c.stop,FRESH,self.buffer)
                    if k in nxt and nxt[k].when<=c.arr:continue
                    for pos,l in opts:
                        b=tr.stops[pos]
                        if pos>=j or b.stop==c.stop or c.arr<=b.dep:continue
                        leg=dict(type='ride',**{'from':b.stop,'to':c.stop},departure=b.dep,arrival=c.arr,trip_id=tr.trip_id,route_id=tr.route_id,mode=tr.mode,board_pos=pos,alight_pos=j,phase_after=FRESH)
                        nxt[k]=Label(c.stop,c.arr,l,leg);break
            cur=nxt
        return {d:self.result(origin,d,at,best.get(d)) for d in dests}

    def replay(self,plan,*,initial_phase=FRESH,ready_at=None):
        # No reoptimization: follow exact recorded sequence, with earliest legal
        # timing under this view. Waiting for reopening does not reset phase.
        now=plan['depart_sec'];where=plan['origin'];h=now+self.H;phase=initial_phase
        ready=now if ready_at is None else ready_at;trace=[];boards=0
        def finish(status,arr=None,why=None):return dict(status=status,arrival_sec=arr,reason=why,trace=trace)
        if plan['status']!='found':return finish('no_plan')
        for j,l in enumerate(plan['legs']):
            if l['from']!=where:raise ValueError('invalid path chain')
            if l['type']=='walk':
                matches=[e for e in self.net.foot.get(where,()) if e[0]==l['to'] and e[1]==l['arrival']-l['departure'] and e[2]<=self.max_edge and e[3]==l['status'] and e[4]==l['method']]
                np=self.next_phase(where,l['to'],phase,l['status'],l['method'])
                if not matches or np is None:return finish('blocked',why='walk_unavailable_or_noncomposable')
                dep=self.walk_departure(where,l['to'],now,matches[0][1]);arr=dep+matches[0][1];phase=np
            elif l['type']=='ride':
                tr=self.by_id.get(l['trip_id']);b=l['board_pos'];a=l['alight_pos'];boards+=1
                if tr is None or not 0<=b<a<len(tr.stops):return finish('blocked',why='trip_cancelled_or_truncated')
                cb,ca=tr.stops[b],tr.stops[a];dep,arr=cb.dep,ca.arr
                if cb.stop!=where or ca.stop!=l['to'] or cb.stop==ca.stop or cb.pickup!=0 or ca.dropoff!=0 or arr<=dep:return finish('blocked',why='boarding_or_alighting_forbidden')
                if dep<max(now,ready):return finish('blocked',why='missed_connection')
                phase=FRESH
            else:return finish('blocked',why='unsupported_leg')
            trace.append(dict(leg=j,kind=l['type'],changed=(dep!=l['departure'] or arr!=l['arrival']),departure=dep,arrival=arr))
            if arr>h or boards>self.K:return finish('blocked',why='routing_limit')
            now=arr;where=l['to'];ready=arr+self.buffer
        if where!=plan['destination']:raise ValueError('wrong destination')
        return finish('completed',now)
