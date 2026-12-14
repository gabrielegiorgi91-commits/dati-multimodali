"""Conservative separation of GTFS IDs shared by multiple modes. Not physical platforms.
Apply event overlay before splitting, so historical events use the original IDs.
"""
from collections import defaultdict, Counter
from network import Network, Trip, StopCall
class ModeIndex:
    def __init__(self, base):
        self.modes=defaultdict(set); self.calls=Counter()
        for t in base.trips:
            for c in t.stops:
                self.modes[c.stop].add(t.mode);self.calls[c.stop,t.mode]+=1
        self.mixed={s for s,m in self.modes.items() if len(m)>1}
        self.original={}; self.node_mode={}; self.stops={}
        for s,meta in base.stops.items():
            if s in self.mixed:
                for m in sorted(self.modes[s]):
                    node=self.id(s,m)
                    if node in base.stops or node in self.stops:raise ValueError('split collision')
                    self.stops[node]={**meta,'original_stop_id':s,'mode_hypothesis':m}
                    self.original[node]=s;self.node_mode[node]=m
            else:
                self.stops[s]=meta;self.original[s]=s
                self.node_mode[s]=next(iter(self.modes[s])) if self.modes[s] else None
    def id(self,s,m):
        if m not in self.modes.get(s,()):raise ValueError(f'no active {m} service at {s}')
        return s+'::MODE='+m if s in self.mixed else s
    def project(self,net):
        n=Network(); n.stops=self.stops;n.stats=dict(net.stats);n.trips=[]
        for t in net.trips:
            if any(c.stop in self.mixed for c in t.stops):
                calls=[StopCall(self.id(c.stop,t.mode),c.arr,c.dep,c.pickup,c.dropoff) for c in t.stops]
                n.trips.append(Trip(t.trip_id,t.route_id,t.mode,calls))
            else:n.trips.append(t)
        n.boardings=defaultdict(list)
        for s,bs in net.boardings.items():
            if s in self.mixed:
                for b in bs:n.boardings[self.id(s,net.trips[b[0]].mode)].append(b)
            else:n.boardings[s]=bs
        n.stats['mode_specific_nodes']=len(self.stops)
        return n
