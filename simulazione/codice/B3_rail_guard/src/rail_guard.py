"""Rail transfer guard: conservative conditional network; no physical station validation.
A lawful ride can span all intermediate calls. After alighting from a guarded mode,
boarding another trip requires an explicit admissible connector; waiting does not
reset the lock. A station-ready OD is a separate initial hypothesis. The guard
does not assert that a real transfer is impossible.
"""
from collections import defaultdict
from bisect import bisect_left,bisect_right
from network import Label
from composition import CompositionRouter, FRESH, WALK, OPAQUE
RAIL_LOCKED="rail_locked"

class RailGuardRouter(CompositionRouter):
    def __init__(self,net,*,guard_modes=("rail",),**kwargs):
        super().__init__(net,**kwargs)
        self.guard_modes=frozenset(guard_modes)
    def after_ride(self,mode):
        return RAIL_LOCKED if mode in self.guard_modes else FRESH
    def next_phase(self,s,d,phase,status,method):
        # A macro is a complete but unvalidated endpoint-to-endpoint transfer;
        # it remains opaque and cannot be chained. A self-loop must not unlock
        # an aggregate node, even if a generic walk edge was accidentally added.
        if phase==RAIL_LOCKED and s==d:return None
        return super().next_phase(s,d,FRESH if phase==RAIL_LOCKED else phase,status,method)

    def route_from_seeds(self,origin,at,destinations,seeds,initial_transfer=False,*,initial_phase=FRESH,ready_at=None):
        dests=tuple(dict.fromkeys(destinations));h=at+self.H
        if initial_phase not in (FRESH,WALK,OPAQUE,RAIL_LOCKED):raise ValueError('invalid phase')
        if any(d not in self.net.stops for d in dests):raise KeyError('unknown destination')
        cur={}
        for s,l in seeds.items():
            if not at<=l.when<=h:continue
            phase=self.after_ride(l.leg.get('mode')) if l.parent is not None else initial_phase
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
            for (s,phase,lag),l in cur.items():
                if phase==RAIL_LOCKED:continue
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
                    new_phase=self.after_ride(tr.mode)
                    k=(c.stop,new_phase,self.buffer)
                    if k in nxt and nxt[k].when<=c.arr:continue
                    for pos,l in opts:
                        b=tr.stops[pos]
                        if pos>=j or b.stop==c.stop or c.arr<=b.dep:continue
                        leg=dict(type='ride',**{'from':b.stop,'to':c.stop},departure=b.dep,arrival=c.arr,trip_id=tr.trip_id,route_id=tr.route_id,mode=tr.mode,board_pos=pos,alight_pos=j,phase_after=new_phase)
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
                if phase==RAIL_LOCKED:return finish('blocked',why='rail_change_without_explicit_connector')
                tr=self.by_id.get(l['trip_id']);b=l['board_pos'];a=l['alight_pos'];boards+=1
                if tr is None or not 0<=b<a<len(tr.stops):return finish('blocked',why='trip_cancelled_or_truncated')
                cb,ca=tr.stops[b],tr.stops[a];dep,arr=cb.dep,ca.arr
                if cb.stop!=where or ca.stop!=l['to'] or cb.stop==ca.stop or cb.pickup!=0 or ca.dropoff!=0 or arr<=dep:return finish('blocked',why='boarding_or_alighting_forbidden')
                if dep<max(now,ready):return finish('blocked',why='missed_connection')
                phase=self.after_ride(tr.mode)
            else:return finish('blocked',why='unsupported_leg')
            trace.append(dict(leg=j,kind=l['type'],changed=(dep!=l['departure'] or arr!=l['arrival']),departure=dep,arrival=arr))
            if arr>h or boards>self.K:return finish('blocked',why='routing_limit')
            now=arr;where=l['to'];ready=arr+self.buffer
        if where!=plan['destination']:raise ValueError('wrong destination')
        return finish('completed',now)
