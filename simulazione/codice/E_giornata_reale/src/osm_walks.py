#!/usr/bin/env python3
"""Walking distances between nearby stops on the OpenStreetMap street network.

Level 4 of the ladder of answers (interruptions_day.walk_everywhere) links any two stops within
400 m *in a straight line*. A straight line ignores the river, the railways, the walls and the
blocks: this script measures, for every pair of stops within that straight-line radius, the
distance on foot along the streets and paths of OpenStreetMap, so that the links can be checked
and, if wanted, replaced by real walks.

Walkable network (declared, not validated on the ground): OSM ways with a highway tag that a
pedestrian may use (footway, pedestrian, path, steps, living_street, residential, service,
unclassified, tertiary, secondary, primary and their links, track, platform, corridor, cycleway
and bridleway unless foot=no); motorways and trunk roads only with foot=yes/designated; ways with
foot=no or access=no/private (without foot=yes) are excluded. Pedestrian squares mapped as areas
are walked along their outline (distances slightly overestimated there). Crossing a street is
possible wherever the walkable ways meet (OSM does not say whether a crossing is signalled).
Each stop is attached to the nearest node of the largest connected walkable component; that
straight attachment is added at both ends.

Output: <out>.parquet with stop_a, stop_b (GTFS ids), straight_m, osm_m (NaN if not reachable
within --limit), snap_a_m, snap_b_m; <out>.json with the summary.

With --db and --feeds (added 5/12/2026 for the stations): the stops of those feeds are read from
the project database (timetable of 12/11) and only the pairs with at least one of them are
measured, against the GTFS urban stops and against each other. Ids are then the full database
ids ('urban:...', 'trenitalia:...', 'cotral_rail:...').

With --extra FEED=ZIP (added 16/12/2026 for the Cotral buses, repeatable): the stops of those GTFS
files join the --feeds ones under the prefix FEED; the same feed may be given with several
versions of its timetable (union of the stops, the first position of an id is kept).

With --city helsinki|napoli (added 15/12/2026): same walkable network and same measure on another
city. Extract (Geofabrik, ODbL, dated 14/12/2026: finland-261214, sud-261214), box around all the city's GTFS stops, timetable of
14/12/2026 and planar coordinates from pyproj (ETRS-TM35FIN, EPSG:3067, for Helsinki; UTM 33N,
EPSG:32633, for Naples), because the equirectangular formula used for Rome loses up to 1.5% across
the Helsinki region. Rome (the default) is unchanged.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import time
import zipfile
from pathlib import Path

import numpy as np
import osmium
import pandas as pd
from scipy.sparse import coo_matrix
from scipy.sparse.csgraph import connected_components, dijkstra
from scipy.spatial import cKDTree

PBF_SHA = '2bcf5cb6ce4dc86dd886c67ded25d4bb5ec9ca6d0c54034a5f8ada49a78816bf'
BOX = (41.64, 42.10, 12.22, 12.80)            # lat0, lat1, lon0, lon1 (as viz_giornata)
DATA = Path.home() / 'disd_data'
CITIES = {   # other cities (15/12/2026): pbf sha256, box with ~2-4 km around all GTFS stops, timetable, projection
    'helsinki': dict(sha='fbdc76b04a68fafb3fc3c92e9165c8f18dea7fc8eeec0422bc2ca07417f75067', box=(59.95, 61.01, 23.97, 25.73), epsg=3067,
                     gtfs=DATA / 'static/hsl_static_gtfs_20261214.zip',
                     source='OpenStreetMap finland-261214.osm.pbf (Geofabrik, data to 14/12/2026), ODbL; HSL GTFS stops of 14/12/2026'),
    'napoli': dict(sha='2f535d8f21aa75e95aab6e216857b7fff1f9b8431e3970de9d80daac6efc143a', box=(40.73, 40.98, 14.09, 14.47), epsg=32633,
                   gtfs=DATA / 'static/anm_busone_static_gtfs_20261214.zip',
                   source='OpenStreetMap sud-261214.osm.pbf (Geofabrik, data to 14/12/2026), ODbL; ANM GTFS stops (BusOne) of 14/12/2026'),
}
PROJ = None                                   # pyproj transformer for another city, None for Rome
R = 6371000.0
WALK = {'footway', 'pedestrian', 'path', 'steps', 'living_street', 'residential', 'service', 'unclassified',
        'tertiary', 'secondary', 'primary', 'tertiary_link', 'secondary_link', 'primary_link', 'track',
        'platform', 'corridor', 'cycleway', 'bridleway', 'road'}
FAST = {'motorway', 'motorway_link', 'trunk', 'trunk_link'}


class Walkable(osmium.SimpleHandler):
    def __init__(self):
        super().__init__()
        self.node_id, self.lat, self.lon = {}, [], []
        self.u, self.v = [], []
        self.kept = self.skipped = 0

    def idx(self, n):
        i = self.node_id.get(n.ref)
        if i is None:
            i = self.node_id[n.ref] = len(self.lat)
            self.lat.append(n.location.lat)
            self.lon.append(n.location.lon)
        return i

    def way(self, w):
        t = w.tags
        hw = t.get('highway')
        if hw is None:
            return
        foot = t.get('foot')
        if foot == 'no':
            return
        if hw in FAST:
            if foot not in ('yes', 'designated'):
                return
        elif hw not in WALK:
            return
        if t.get('access') in ('no', 'private') and foot not in ('yes', 'designated', 'permissive'):
            return
        try:
            nodes = [n for n in w.nodes if n.location.valid()]
        except osmium.InvalidLocationError:
            return
        if len(nodes) < 2 or not any(BOX[0] <= n.location.lat <= BOX[1] and BOX[2] <= n.location.lon <= BOX[3]
                                     for n in nodes):
            self.skipped += 1
            return
        ids = [self.idx(n) for n in nodes]
        self.u += ids[:-1]
        self.v += ids[1:]
        self.kept += 1


class LeanWalkable(Walkable):
    """Same walkable ways as Walkable, with little memory (other cities, 15/12/2026): every node
    reference is stored in compact arrays (OSM id, lat, lon) and numbered at the end with
    np.unique, instead of a Python dict and lists; the edges are consecutive references of a way."""
    def __init__(self):
        osmium.SimpleHandler.__init__(self)
        from array import array
        self.ref, self.rlat, self.rlon = array('q'), array('d'), array('d')
        self.first = array('b')               # 1 where a way starts (no edge from the previous reference)
        self.kept = self.skipped = 0

    def way(self, w):
        t = w.tags
        hw = t.get('highway')
        if hw is None:
            return
        foot = t.get('foot')
        if foot == 'no':
            return
        if hw in FAST:
            if foot not in ('yes', 'designated'):
                return
        elif hw not in WALK:
            return
        if t.get('access') in ('no', 'private') and foot not in ('yes', 'designated', 'permissive'):
            return
        try:
            nodes = [(n.ref, n.location.lat, n.location.lon) for n in w.nodes if n.location.valid()]
        except osmium.InvalidLocationError:
            return
        if len(nodes) < 2 or not any(BOX[0] <= la <= BOX[1] and BOX[2] <= lo <= BOX[3] for _, la, lo in nodes):
            self.skipped += 1
            return
        for k, (i, la, lo) in enumerate(nodes):
            self.ref.append(i); self.rlat.append(la); self.rlon.append(lo); self.first.append(k == 0)
        self.kept += 1

    def finish(self):
        ref = np.frombuffer(self.ref, dtype=np.int64)
        ids, pos, inv = np.unique(ref, return_index=True, return_inverse=True)
        self.lat = np.frombuffer(self.rlat, dtype=np.float64)[pos]
        self.lon = np.frombuffer(self.rlon, dtype=np.float64)[pos]
        cont = np.frombuffer(self.first, dtype=np.int8)[1:] == 0
        self.u, self.v = inv[:-1][cont], inv[1:][cont]
        del self.ref, self.rlat, self.rlon, self.first


def xy(lat, lon):
    """Local equirectangular metres (good to well under 1% over Rome); projected metres for another city."""
    if PROJ is not None:
        x, y = PROJ.transform(np.asarray(lon, float), np.asarray(lat, float))
        return np.c_[x, y]
    lat, lon = np.radians(lat), np.radians(lon)
    return np.c_[lon * math.cos(math.radians(41.88)) * R, lat * R]


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--pbf', type=Path, required=True)
    ap.add_argument('--gtfs', type=Path, default=None, help='GTFS of the stops (default: the city\'s)')
    ap.add_argument('--city', choices=['roma', *CITIES], default='roma')
    ap.add_argument('--out', type=Path, required=True, help='output path without extension')
    ap.add_argument('--radius', type=float, default=400, help='straight-line radius of the pairs, m')
    ap.add_argument('--limit', type=float, default=2000, help='longest walk searched, m')
    ap.add_argument('--db', type=Path, help='project database: source of the --feeds stops')
    ap.add_argument('--feeds', help='comma-separated feed codes (e.g. trenitalia,cotral_rail)')
    ap.add_argument('--extra', action='append', default=[], metavar='FEED=ZIP',
                    help='GTFS file whose stops join those of --feeds, e.g. cotral_bus=file.zip (repeatable)')
    a = ap.parse_args(argv)
    global BOX, PBF_SHA, PROJ
    source = 'OpenStreetMap centro-261111.osm.pbf (11/11/2026), ODbL; GTFS stops of 2/12/2026'
    if a.city == 'roma':
        a.gtfs = a.gtfs or Path.home() / 'disd_data/static/rsm_static_gtfs_20261202.zip'
    else:
        import pyproj
        c = CITIES[a.city]
        BOX, PBF_SHA, source = c['box'], c['sha'], c['source']
        PROJ = pyproj.Transformer.from_crs(4326, c['epsg'], always_xy=True)
        a.gtfs = a.gtfs or c['gtfs']
        assert not a.feeds and not a.extra, '--feeds and --extra only for Rome'
    t0 = time.time()
    h = hashlib.sha256()
    with open(a.pbf, 'rb') as f:
        for b in iter(lambda: f.read(1 << 20), b''):
            h.update(b)
    assert h.hexdigest() == PBF_SHA, 'PBF diverso da quello del progetto'
    if a.city == 'roma':
        W = Walkable()
        W.apply_file(str(a.pbf), locations=True, idx='flex_mem')
    else:   # node locations of the whole extract in a file on disk, not in memory
        W = LeanWalkable()
        loc = a.out.parent / (a.out.name + '_nodi.tmp')
        W.apply_file(str(a.pbf), locations=True, idx=f'sparse_file_array,{loc}')
        W.finish()
        try:
            loc.unlink(missing_ok=True)
        except PermissionError:    # Windows keeps the mapped file open until the end of the process
            pass
    lat, lon = np.array(W.lat), np.array(W.lon)
    P = xy(lat, lon)
    u, v = np.array(W.u), np.array(W.v)
    w = np.hypot(*(P[u] - P[v]).T)
    n = len(lat)
    G = coo_matrix((np.r_[w, w], (np.r_[u, v], np.r_[v, u])), shape=(n, n)).tocsr()
    ncomp, lab = connected_components(G, directed=False)
    big = np.bincount(lab).argmax()
    main_nodes = np.where(lab == big)[0]
    print(f'walkable ways {W.kept}, nodes {n}, edges {len(u)}, largest component {len(main_nodes)} nodes '
          f'({ncomp} components) {time.time() - t0:.0f}s', flush=True)

    st = pd.read_csv(zipfile.ZipFile(a.gtfs).open('stops.txt'), dtype={'stop_id': str})
    st = st[st.stop_lat.between(BOX[0], BOX[1]) & st.stop_lon.between(BOX[2], BOX[3])].reset_index(drop=True)
    pairs = None
    if a.feeds or a.extra:
        parts = []
        if a.feeds:
            import sqlite3
            feeds = a.feeds.split(',')
            con = sqlite3.connect(f'file:{a.db}?mode=ro', uri=True)
            parts.append(pd.read_sql(f"select stop_id, lat as stop_lat, lon as stop_lon from transit_stop where "
                                     f"feed_code in ({','.join('?' * len(feeds))})", con, params=feeds))
            con.close()
        for e in a.extra:
            feed, path = e.split('=', 1)
            g = pd.read_csv(zipfile.ZipFile(path).open('stops.txt'), dtype={'stop_id': str})
            parts.append(g.assign(stop_id=feed + ':' + g.stop_id)[['stop_id', 'stop_lat', 'stop_lon']])
        ex = pd.concat(parts, ignore_index=True).drop_duplicates('stop_id')
        ex = ex[ex.stop_lat.between(BOX[0], BOX[1]) & ex.stop_lon.between(BOX[2], BOX[3])]
        st = pd.concat([st.assign(stop_id='urban:' + st.stop_id)[['stop_id', 'stop_lat', 'stop_lon']], ex],
                       ignore_index=True)
        first = len(st) - len(ex)
        print(f'stops of {a.feeds} {[e.split("=")[0] for e in a.extra]} in the box: {len(ex)}', flush=True)
    S = xy(st.stop_lat.to_numpy(), st.stop_lon.to_numpy())
    snap_d, snap_j = cKDTree(P[main_nodes]).query(S)
    snap = main_nodes[snap_j]
    if a.feeds or a.extra:
        tree = cKDTree(S)
        pairs = np.array(sorted({(min(i, j), max(i, j)) for i in range(first, len(st))
                                 for j in tree.query_ball_point(S[i], a.radius) if j != i}))
    else:
        pairs = np.array(sorted(cKDTree(S).query_pairs(a.radius)))
    straight = np.hypot(*(S[pairs[:, 0]] - S[pairs[:, 1]]).T)
    print(f'stops {len(st)} (median attachment {np.median(snap_d):.0f} m), pairs within {a.radius:.0f} m: {len(pairs)}',
          flush=True)

    # one bounded search per stop that has a partner; read only the partners' nodes
    osm = np.full(len(pairs), np.nan)
    by_src = pd.DataFrame(dict(k=np.arange(len(pairs)), s=pairs[:, 0], d=pairs[:, 1])).groupby('s')
    srcs = list(by_src.groups)
    B = 16 if a.city == 'roma' else max(1, int(64e6 // (8 * n)))   # rows of distances held at once (~64 MB)
    for i in range(0, len(srcs), B):
        chunk = srcs[i:i + B]
        D = dijkstra(G, indices=snap[chunk], limit=a.limit)
        for r, s in enumerate(chunk):
            g = by_src.get_group(s)
            osm[g.k.to_numpy()] = D[r, snap[g.d.to_numpy()]]
        if i % (B * 100) == 0:
            print(f'  {i}/{len(srcs)} {time.time() - t0:.0f}s', flush=True)
    osm[np.isinf(osm)] = np.nan
    osm = osm + snap_d[pairs[:, 0]] + snap_d[pairs[:, 1]]
    df = pd.DataFrame(dict(stop_a=st.stop_id.to_numpy()[pairs[:, 0]], stop_b=st.stop_id.to_numpy()[pairs[:, 1]],
                           straight_m=straight.round(1), osm_m=np.round(osm, 1),
                           snap_a_m=snap_d[pairs[:, 0]].round(1), snap_b_m=snap_d[pairs[:, 1]].round(1)))
    df.to_parquet(a.out.with_suffix('.parquet'), index=False)
    q = lambda s: {k: round(float(s.quantile(p)), 2) for k, p in (('p10', .1), ('median', .5), ('p90', .9), ('p99', .99))}

    def describe(x):
        ratio = (x.osm_m / x.straight_m.clip(lower=1)).dropna()
        return dict(pairs=int(len(x)), osm_over_straight=q(ratio),
                    osm_within_400m=int((x.osm_m <= 400).sum()),
                    osm_400_600m=int(x.osm_m.between(400, 600, inclusive='right').sum()),
                    osm_600_1000m=int(x.osm_m.between(600, 1000, inclusive='right').sum()),
                    osm_over_1000m=int((x.osm_m > 1000).sum()), not_reached_within_limit=int(x.osm_m.isna().sum()))
    summary = dict(
        city=a.city, source=source +
               (f'; stations {a.feeds} from the project database (12/11/2026), only pairs with a station'
                if a.feeds else '') +
               (f'; stops of {", ".join(e.split("=")[0] + " " + Path(e.split("=", 1)[1]).name for e in a.extra)}'
                if a.extra else ''),
        walkable_ways=W.kept, nodes=int(n), largest_component_nodes=int(len(main_nodes)),
        stops=int(len(st)), attachment_m=q(pd.Series(snap_d)), limit_m=a.limit,
        pairs_straight_within_m=a.radius, all_pairs=describe(df),
        straight_within_400m=describe(df[df.straight_m <= 400]),
        seconds=round(time.time() - t0))
    a.out.with_suffix('.json').write_text(json.dumps(summary, indent=1), encoding='utf-8')
    print(json.dumps(summary, indent=1), flush=True)


if __name__ == '__main__':
    main()
