"""V08: stop-ready OD registry, exact residual-plan replay and batch routing.
No observed passenger counts, capacity or endogenous passenger congestion.
The V07 event overlay is inherited. Unknown events are excluded from decisions.
"""
from collections import defaultdict
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
import heapq
from network import Label
from perturbation_rerouting import build_view

@dataclass(frozen=True)
class Request:
    request_id: str
    origin: str
    destination: str
    at: int  # at stop and ready to board; not in a vehicle

class BatchRouter:
    def __init__(self, net, max_boardings=4, horizon_sec=5400, buffer_sec=45, max_edge_m=900):
        if max_boardings < 0 or horizon_sec < 0 or buffer_sec < 0 or max_edge_m < 0:
            raise ValueError('negative routing parameter')
        self.net=net; self.K=max_boardings; self.H=horizon_sec
        self.buffer=buffer_sec; self.max_edge=max_edge_m
        self.by_id={t.trip_id:t for t in net.trips}
        if len(self.by_id)!=len(net.trips): raise ValueError('duplicate trip IDs')
        self.index={}
        # Sort by departure for bounded lookup; prepare lazily per stop.
    def boardings(self,stop):
        if stop not in self.index:
            bs=sorted(self.net.boardings.get(stop,()),key=lambda r:(r[2],r[0],r[1]))
            self.index[stop]=([b[2] for b in bs],bs)
        return self.index[stop]
    def walks(self,best,seeds,horizon):
        pq=[]; counter=0; improvements={}
        for s,lab in seeds.items():
            heapq.heappush(pq,(lab.when,counter,s));counter+=1
        while pq:
            t,_,s=heapq.heappop(pq); lab=best[s]
            if lab.when!=t: continue
            for dest,dt,dist,status,method in self.net.foot.get(s,()):
                if dist>self.max_edge or dt<=0 or t+dt>horizon: continue
                if dest in best and best[dest].when<=t+dt: continue
                leg=dict(type='walk',**{'from':s,'to':dest},departure=t,arrival=t+dt,
                         distance_m=dist,status=status,method=method)
                nl=Label(dest,t+dt,lab,leg);best[dest]=nl;improvements[dest]=nl
                heapq.heappush(pq,(nl.when,counter,dest));counter+=1
        return improvements
    def route_many(self, origin, at, destinations, initial_transfer=False):
        dests=tuple(dict.fromkeys(destinations))
        if origin not in self.net.stops or any(d not in self.net.stops for d in dests): raise KeyError('unknown stop')
        return self.route_from_seeds(origin,at,dests,{origin:Label(origin,at)},initial_transfer)
    def route_from_seeds(self, origin, at, destinations, seeds, initial_transfer=False):
        dests=tuple(dict.fromkeys(destinations))
        if any(d not in self.net.stops for d in dests): raise KeyError("unknown destination")
        horizon=at+self.H
        cur={s:l for s,l in seeds.items() if at<=l.when<=horizon}
        self.walks(cur,dict(cur),horizon)
        frontier=dict(cur)
        for r in range(self.K):
            if not frontier: break
            cand={}
            # A label already expanded in a previous round cannot create a new
            # earliest-arrival improvement unless its time improves.
            for s,l in frontier.items():
                ready=l.when+(self.buffer if l.parent is not None or initial_transfer else 0)
                ts,bs=self.boardings(s)
                for tid,pos,dep in bs[bisect_left(ts,ready):bisect_right(ts,horizon)]:
                    old=cand.get(tid)
                    if old is None or pos<old[0]: cand[tid]=(pos,l)
            nxt=dict(cur); improved={}
            for tid,(pos,l) in cand.items():
                trip=self.net.trips[tid]; b=trip.stops[pos]
                for j in range(pos+1,len(trip.stops)):
                    c=trip.stops[j]
                    if c.arr>horizon: break
                    if c.dropoff!=0: continue
                    if c.stop in nxt and nxt[c.stop].when<=c.arr: continue
                    leg=dict(type='ride',**{'from':b.stop,'to':c.stop},departure=b.dep,arrival=c.arr,
                             trip_id=trip.trip_id,route_id=trip.route_id,mode=trip.mode,
                             board_pos=pos,alight_pos=j)
                    nl=Label(c.stop,c.arr,l,leg);nxt[c.stop]=nl;improved[c.stop]=nl
            self.walks(nxt,improved,horizon)
            frontier={s:l for s,l in nxt.items() if s not in cur or l.when<cur[s].when}
            cur=nxt
        return {d:self.result(origin,d,at,cur.get(d)) for d in dests}
    def result(self,origin,dest,at,label):
        legs=[]; final=label
        while label is not None and label.parent is not None:
            legs.append(label.leg);label=label.parent
        legs.reverse()
        return dict(status='found' if final else 'no_path',origin=origin,destination=dest,
                    depart_sec=at,arrival_sec=final.when if final else None,
                    duration_sec=final.when-at if final else None,legs=legs,
                    modes_used=sorted({l['mode'] for l in legs if l['type'] in ('ride','onboard')}),
                    transfers_unverified=any(l['type']=='walk' and l['status']!='verified' for l in legs),
                    boardings=sum(l['type']=='ride' for l in legs))
    def batch(self,requests):
        groups=defaultdict(list); out={}
        for r in requests: groups[r.origin,r.at].append(r)
        for (src,t),rs in groups.items():
            found=self.route_many(src,t,[r.destination for r in rs])
            for r in rs: out[r.request_id]=found[r.destination]
        return out
    def replay(self,plan):
        """Replay exact trip positions, preserving chain, buffer, horizon, walk identity.
        Trace includes earlier retiming and first blocked/missed leg. No rerouting.
        """
        trace=[]; now=plan['depart_sec']; where=plan['origin']; previous=False
        horizon=now+self.H
        def finish(status,arr=None,why=None):
            return dict(status=status,arrival_sec=arr,reason=why,trace=trace)
        if plan['status']!='found': return finish('no_plan')
        for j,l in enumerate(plan['legs']):
            if l['from']!=where: raise ValueError('invalid path chain')
            if l['type']=='walk':
                matches=[e for e in self.net.foot.get(where,()) if e[0]==l['to'] and e[1]==l['arrival']-l['departure'] and e[2]<=self.max_edge and e[3]==l['status'] and e[4]==l['method']]
                if not matches:
                    trace.append(dict(leg=j,kind='walk_unavailable',changed=True));return finish('blocked',why='walk_unavailable')
                dep,arr=now,now+matches[0][1]
                trace.append(dict(leg=j,kind='walk',changed=(dep!=l['departure'] or arr!=l['arrival']),departure=dep,arrival=arr))
            else:
                tr=self.by_id.get(l['trip_id']);b=l['board_pos'];a=l['alight_pos']
                if tr is None or not 0<=b<a<len(tr.stops):
                    trace.append(dict(leg=j,kind='ride_unavailable',trip_id=l['trip_id'],changed=True));return finish('blocked',why='trip_cancelled_or_truncated')
                cb,ca=tr.stops[b],tr.stops[a]
                if cb.stop!=where or ca.stop!=l['to'] or cb.pickup!=0 or ca.dropoff!=0:
                    trace.append(dict(leg=j,kind='ride_unavailable',trip_id=l['trip_id'],changed=True));return finish('blocked',why='boarding_or_alighting_forbidden')
                dep,arr=cb.dep,ca.arr;ready=now+(self.buffer if previous else 0)
                changed=dep!=l['departure'] or arr!=l['arrival']
                trace.append(dict(leg=j,kind='ride',trip_id=l['trip_id'],changed=changed,departure=dep,arrival=arr,ready=ready))
                if dep<ready: return finish('blocked',why='missed_connection' if previous else 'departure_missed')
            if arr>horizon:return finish('blocked',why='horizon_exceeded')
            now=arr;where=l['to'];previous=True
        if where!=plan['destination']:raise ValueError('wrong destination')
        return finish('completed',now)

def classify(plan,replay):
    if plan['status']!='found': return 'nominal_no_path'
    if replay['status']!='completed':
        return 'indirect_missed_connection' if replay['reason']=='missed_connection' else 'direct_or_other_block'
    if replay['arrival_sec']!=plan['arrival_sec']:return 'arrival_changed'
    if any(t['changed'] for t in replay['trace']):return 'retimed_same_arrival'
    return 'unchanged'

def changed_services(base, view):
    """List all changed trip records; distinguish retiming, truncation/removal, restrictions."""
    after={t.trip_id:t for t in view.trips}
    result=[]
    for t in base.trips:
        v=after.get(t.trip_id)
        if v is not None and t.stops==v.stops: continue
        original=len(t.stops); remaining=len(v.stops) if v else 0
        pairs=list(zip(t.stops,v.stops)) if v else []
        retimed=sum((a.arr,a.dep)!=(b.arr,b.dep) for a,b in pairs)
        restricted=sum((a.pickup,a.dropoff)!=(b.pickup,b.dropoff) for a,b in pairs)
        result.append(dict(trip_id=t.trip_id,route_id=t.route_id,mode=t.mode,
                           original_calls=original,remaining_calls=remaining,
                           retimed_retained_calls=retimed,restricted_retained_calls=restricted,
                           status='removed' if v is None else 'truncated' if remaining<original else 'modified'))
    return result

def run_snapshot(base,requests,nominal,events,at,**kwargs):
    """All requests at one shared decision instant; no future information in decision output."""
    if any(r.at!=at for r in requests):raise ValueError('single snapshot requires common at')
    if len({r.request_id for r in requests})!=len(requests):raise ValueError('duplicate request IDs')
    visible=[e for e in events if e.known_at<=at]
    view,audit=build_view(base,visible,asof=at)
    router=BatchRouter(view,**kwargs)
    replays={r.request_id:router.replay(nominal[r.request_id]) for r in requests}
    classes={r.request_id:classify(nominal[r.request_id],replays[r.request_id]) for r in requests}
    # Distinguish impact-driven recalculation from a full snapshot optimum.
    # Nominal-no-path requests are also checked in full mode, not called affected.
    affected=[r for r in requests if classes[r.request_id] not in ('unchanged','nominal_no_path')]
    updates=router.batch(affected)
    # Full batch provides exact reference and can detect beneficial changes for nominally unchanged requests.
    full=router.batch(requests)
    rows=[]
    for r in requests:
        k=r.request_id;n=nominal[k];f=full[k];rep=replays[k];cl=classes[k]
        if k in updates:
            assert updates[k]['arrival_sec']==f['arrival_sec'],(k,'batch inconsistency')
        if f['status']=='found':
            rr=router.replay(f)
            assert rr['status']=='completed' and rr['arrival_sec']==f['arrival_sec'],(k,'invalid route')
        if rep['status']=='completed':
            assert f['status']=='found' and f['arrival_sec']<=rep['arrival_sec'],(k,'nonoptimal vs feasible incumbent')
        rows.append(dict(request_id=k,origin=r.origin,destination=r.destination,classification=cl,
                         nominal=n,nominal_replay=rep,selective=updates.get(k),full=f))
    return dict(decision_at=at,visible_events=[e.event_id for e in visible],view_audit=audit,changed_services=changed_services(base,view),rows=rows)
