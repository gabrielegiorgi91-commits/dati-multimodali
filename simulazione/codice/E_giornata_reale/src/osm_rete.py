#!/usr/bin/env python3
"""Walks between all the stops of the multimodal network, on one street map and with one rule (17/12/2026).

Replaces, for the multimodal network, the two files of osm_walks.py (urban stops; other operators), which
attached every stop to the single nearest street node. For a station this is often the wrong side
of the tracks, or the wrong place altogether when the timetable position is wrong: Settebagni was 848 m
from the bus stop in front of it, Montebello 1,184 m. Streets allowed: the same (osm_walks.Walkable), plus
the roads for buses only (access=no, not private nor foot=no) with a bus stop of the timetable within BAY m: the
bays of a terminal, where passengers do walk. Without them seven stops of Laurentina were 630-720 m from the
metro they stand next to.

  stop      attached to the nearest street node, as before
  station   position: OpenStreetMap for the railways (table made by `posizioni`), timetable for the metro.
            It is left and entered by any of these points, and the shortest walk counts:
              - every street node within NEAR m: a station is assumed to be open on both sides of the
                tracks, because the map does not say which exits are open;
              - the entrances on the map within FAR m (metro: subway_entrance; railway: train_station_entrance);
              - railway: the entrances on the outline of the station buildings (building=train_station, not those
                for parking, staff or emergencies) within FAR m;
              - railway: the nodes of the platforms (railway=platform, not tram) within FAR m joined to the streets.
            The way from the position to the point is a straight line. Nobody walks through a station to
            go elsewhere. If there is no such point: nearest street node.

Steps
  fermate   (PC) list of the stops of every timetable version in use, with the position to be used
  cammini   (cloud) streets from the .osm.pbf extract, walk of every pair within --radius m in a straight line
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
import zipfile
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
ROOT = Path(__file__).resolve().parents[2]
NEAR, FAR, BAY = 50.0, 200.0, 15.0
POSITIONS = ROOT / 'E_giornata_reale/results_interruzioni/osm_posizioni_stazioni.csv'
CLOSED = {'Roma Pigneto'}            # not open yet (map and RFI notices, 17/12/2026): no walks at all


# ---------------------------------------------------------------- stops (PC)
def fermate(out, days):
    import real_day as rd
    pos = pd.read_csv(POSITIONS).set_index(['gestore', 'nome'])
    files = [('urban', rd.STATIC / f'rsm_static_gtfs_{d}.zip') for d in days]
    files += [(f, p) for d in days for f, p in rd.feed_files(d).items()]
    rows = {}
    for feed, path in reversed(list(dict.fromkeys(files))):       # the latest version of a stop wins
        z = zipfile.ZipFile(path)
        s = pd.read_csv(z.open('stops.txt'), dtype=str)
        metro = set()
        if feed == 'urban':
            r = pd.read_csv(z.open('routes.txt'), dtype=str)
            t = pd.read_csv(z.open('trips.txt'), dtype=str, usecols=['trip_id', 'route_id'])
            t = set(t.trip_id[t.route_id.isin(r.route_id[r.route_type == '1'])])
            for c in pd.read_csv(z.open('stop_times.txt'), dtype=str, usecols=['trip_id', 'stop_id'], chunksize=500000):
                metro |= set(c.stop_id[c.trip_id.isin(t)])
        for i, n, la, lo in zip(s.stop_id, s.stop_name, s.stop_lat.astype(float), s.stop_lon.astype(float)):
            k = f'{feed}:{i}'
            if k in rows or not (rd.BOX[0] <= la <= rd.BOX[1] and rd.BOX[2] <= lo <= rd.BOX[3]) or n in CLOSED:
                continue
            kind = 'metro' if i in metro else 'treno' if feed in ('trenitalia', 'cotral_rail') else ''
            if kind == 'treno' and (feed, n) in pos.index:
                la, lo = pos.loc[(feed, n), ['lat', 'lon']]
            rows[k] = (k, n, float(la), float(lo), kind, 'mappa' if kind == 'treno' and (feed, n) in pos.index else 'orario')
    d = pd.DataFrame(rows.values(), columns=['stop_id', 'nome', 'lat', 'lon', 'stazione', 'posizione']).sort_values('stop_id')
    d.to_parquet(out, index=False)
    return d


# ---------------------------------------------------------------- streets and walks (cloud)
def handler():
    import osm_walks as ow

    class Streets(ow.Walkable):
        """Streets of osm_walks.py, plus the platforms and the entrances of the stations."""
        def __init__(self):
            super().__init__()
            self.platform, self.entrance = set(), {'metro': set(), 'treno': set()}
            self.doors, self.on_way = set(), {}               # doors of any building; those on each way
            self.bus_roads = []                               # roads for buses only: [(node, lat, lon), ...]

        def node(self, n):
            kind = {'subway_entrance': 'metro', 'train_station_entrance': 'treno'}.get(n.tags.get('railway'))
            if kind:
                self.entrance[kind].add(n.id)
            if n.tags.get('entrance') in ('yes', 'main', 'entrance', 'public', 'secondary') and \
                    n.tags.get('access') not in ('no', 'private'):
                self.doors.add(n.id)

        def way(self, w):
            if w.tags.get('railway') == 'platform' and w.tags.get('tram') != 'yes':
                self.platform |= {n.ref for n in w.nodes}
            doors = {n.ref for n in w.nodes} & self.doors
            if doors:
                self.on_way[w.id] = doors
                if w.tags.get('building') == 'train_station':
                    self.entrance['treno'] |= doors
            t = w.tags
            if (t.get('highway') == 'busway' or t.get('highway') in ('service', 'unclassified', 'residential') and t.get('access') == 'no') \
                    and t.get('foot') is None and t.get('access') != 'private':
                self.bus_roads.append([(n.ref, n.location.lat, n.location.lon) for n in w.nodes if n.location.valid()])
            super().way(w)

        def relation(self, r):
            if r.tags.get('building') == 'train_station':
                for m in r.members:
                    if m.type == 'w':
                        self.entrance['treno'] |= self.on_way.get(m.ref, set())

        def open_bus_roads(self, lat, lon):
            """Adds the bus roads within BAY m of one of these stops; returns how many."""
            from scipy.spatial import cKDTree
            tree, n = cKDTree(ow.xy(np.asarray(lat), np.asarray(lon))), 0
            for road in self.bus_roads:
                if len(road) < 2:
                    continue
                p = ow.xy(np.array([x[1] for x in road]), np.array([x[2] for x in road]))
                points = [a + (b - a) * k for a, b in zip(p, p[1:]) for k in np.linspace(0, 1, int(np.hypot(*(b - a)) // 5) + 2)]
                if tree.query(np.array(points))[0].min() > BAY:
                    continue
                ids = []
                for ref, la, lo in road:
                    if ref not in self.node_id:
                        self.node_id[ref] = len(self.lat)
                        self.lat.append(la)
                        self.lon.append(lo)
                    ids.append(self.node_id[ref])
                self.u += ids[:-1]
                self.v += ids[1:]
                n += 1
            return n
    return Streets()


def walks(W, stops, radius, limit, log=print):
    """Table stop_a, stop_b, straight_m, osm_m (NaN: not reached within `limit`)."""
    import osm_walks as ow
    from scipy.sparse import coo_matrix
    from scipy.sparse.csgraph import connected_components, dijkstra
    from scipy.spatial import cKDTree
    bus = stops[stops.stazione == '']
    log(f'bus roads opened to passengers: {W.open_bus_roads(bus.lat, bus.lon) if len(bus) else 0} of {len(W.bus_roads)}')
    P = ow.xy(np.array(W.lat), np.array(W.lon))
    u, v = np.array(W.u), np.array(W.v)
    w = np.hypot(*(P[u] - P[v]).T)
    n = len(P)
    _, lab = connected_components(coo_matrix((np.ones(len(u)), (u, v)), shape=(n, n)), directed=False)
    good = lab == np.bincount(lab).argmax()
    main = np.where(good)[0]
    S = ow.xy(stops.lat.to_numpy(), stops.lon.to_numpy())
    tree = cKDTree(P[main])
    one_d, one_j = tree.query(S)
    inside = lambda refs: np.array(sorted(i for i in (W.node_id.get(r) for r in refs) if i is not None and good[i]), dtype=int)
    special = {'metro': inside(W.entrance['metro']), 'treno': inside(W.entrance['treno'] | W.platform)}
    access, used = [], []                                         # (nodes, metres from the stop) of every stop
    for i, kind in enumerate(stops.stazione):
        nodes = [main[one_j[i]]]
        if kind:
            q = special[kind]
            d = np.hypot(*(P[q] - S[i]).T) if len(q) else np.array([])
            near = {*main[tree.query_ball_point(S[i], NEAR)], *q[d <= FAR]}
            nodes = sorted(near) or nodes
            used.append(len(nodes))
        nodes = np.array(nodes)
        access.append((nodes, np.hypot(*(P[nodes] - S[i]).T)))
    # one extra node per stop, with arcs going out only: a search starts there, nobody passes through
    a = np.concatenate([np.full(len(q), n + i) for i, (q, _) in enumerate(access)])
    b, c = (np.concatenate([x[k] for x in access]) for k in (0, 1))
    N = n + len(stops)
    G = coo_matrix((np.maximum(np.r_[w, w, c], 1e-3), (np.r_[u, v, a], np.r_[v, u, b])), shape=(N, N)).tocsr()
    log(f'nodes {n}, main part {len(main)}, stops {len(stops)}, stations {len(used)} (points per station: median '
        f'{np.median(used) if used else 0:.0f})')
    pairs = np.array(sorted(cKDTree(S).query_pairs(radius))).reshape(-1, 2)
    osm = np.full(len(pairs), np.nan)
    by = pd.DataFrame(dict(k=np.arange(len(pairs)), s=pairs[:, 0], d=pairs[:, 1])).groupby('s')
    src = list(by.groups)
    for i in range(0, len(src), 16):
        D = dijkstra(G, indices=[n + s for s in src[i:i + 16]], limit=limit)
        for r, s in enumerate(src[i:i + 16]):
            g = by.get_group(s)
            osm[g.k.to_numpy()] = [(D[r, access[j][0]] + access[j][1]).min() for j in g.d]
        if i % 1600 == 0:
            log(f'  {i}/{len(src)}')
    osm[np.isinf(osm)] = np.nan
    ids = stops.stop_id.to_numpy()
    return pd.DataFrame(dict(stop_a=ids[pairs[:, 0]], stop_b=ids[pairs[:, 1]],
                             straight_m=np.hypot(*(S[pairs[:, 0]] - S[pairs[:, 1]]).T).round(1), osm_m=osm.round(1)))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('passo', choices=['fermate', 'cammini'])
    ap.add_argument('--days', nargs='+', help='service days whose timetables are used (fermate)')
    ap.add_argument('--stops', type=Path, help='file written by `fermate` (cammini)')
    ap.add_argument('--pbf', type=Path)
    ap.add_argument('--out', type=Path, required=True)
    ap.add_argument('--radius', type=float, default=800)
    ap.add_argument('--limit', type=float, default=2500)
    a = ap.parse_args(argv)
    if a.passo == 'fermate':
        d = fermate(a.out, a.days)
        print(d.groupby(['stazione', 'posizione']).size().to_string())
        return
    t0 = time.time()
    h = hashlib.sha256()
    with open(a.pbf, 'rb') as f:
        for x in iter(lambda: f.read(1 << 20), b''):
            h.update(x)
    W = handler()
    W.apply_file(str(a.pbf), locations=True, idx='flex_mem')
    print(f'streets read {time.time() - t0:.0f}s', flush=True)
    stops = pd.read_parquet(a.stops)
    d = walks(W, stops, a.radius, a.limit, lambda x: print(x, f'{time.time() - t0:.0f}s', flush=True))
    d.to_parquet(a.out, index=False)
    a.out.with_suffix('.json').write_text(json.dumps(dict(
        fonte=f'OpenStreetMap, {a.pbf.name} (Geofabrik), ODbL', pbf_sha256=h.hexdigest(), fermate=len(stops),
        stazioni=int((stops.stazione != '').sum()), raggio_m=a.radius, limite_m=a.limit, vicino_m=NEAR, lontano_m=FAR, banchine_m=BAY,
        coppie=len(d), entro={str(k): int((d.osm_m <= k).sum()) for k in (300, 400, 500, 600, 800)},
        secondi=round(time.time() - t0)), indent=1), encoding='utf-8')


if __name__ == '__main__':
    main()
