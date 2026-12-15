#!/usr/bin/env python3
"""City of the analysis (Rome, Helsinki, Naples), chosen with the environment variable
DISD_CITTA (default 'roma': without it every script behaves exactly as before 15/12/2026).

Each city says where its data are in the ingest output and in the static timetables:
  tz        time zone of the GTFS service day (Helsinki is Europe/Helsinki)
  vehicles  vehicle-position table of the hourly archives (ingest.py)
  feed      name of that feed in the collector manifest (fetches.parquet): covered time
  tu        operator next-stop predictions (None: not compared)
  alerts    service-alert table (None: the city publishes none in the collected feeds)
  alerts_feed  name of the alert feed in the manifest
  static    prefix of the daily static GTFS (<static>_static_gtfs_<YYYYMMDD>.zip)
  match     how a vehicle is tied to a scheduled trip:
              'trip_id'          the feed gives trip_id and current_stop_sequence (Rome, Naples)
              'route_dir_start'  the feed gives route_id, direction_id, start_date, start_time
                                 and stop_id, not trip_id nor the stop sequence (HSL). The trip
                                 is the scheduled trip of that service day with the same route,
                                 direction and first departure time (the GTFS-Realtime rule for
                                 frequency-free trips); a key shared by two scheduled trips is
                                 ambiguous and dropped. The stop sequence is the first
                                 occurrence of the reported stop_id along the trip at or after
                                 the last one assigned (stops visited twice on loop routes).

Provenance (declared in the thesis): HSL Helsinki, official open GTFS and GTFS-Realtime
(CC BY 4.0, "Helsingin seudun liikenne HSL"); ANM Napoli through BusOne, an unofficial
republisher (personal, non-commercial use; timetable republished by BusOne, whose trip_ids
match its positions).
"""
from __future__ import annotations

import os
import zipfile
from datetime import date as _date
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

CITTA = {
    'roma': dict(tz='Europe/Rome', vehicles='vehicles', feed='vehicle_positions', tu='tu_next',
                 alerts='alerts_snap', alerts_feed='service_alerts', static='rsm', match='trip_id'),
    'helsinki': dict(tz='Europe/Helsinki', vehicles='hsl_vehicles', feed='hsl_vehicle_positions', tu=None,
                     alerts='hsl_alerts_snap', alerts_feed='hsl_service_alerts', static='hsl',
                     match='route_dir_start'),
    'napoli': dict(tz='Europe/Rome', vehicles='anm_vehicles', feed='anm_vehicle_positions', tu=None,
                   alerts=None, alerts_feed=None, static='anm_busone', match='trip_id'),
}
NOME = os.environ.get('DISD_CITTA', 'roma')
if NOME not in CITTA:
    raise SystemExit(f'DISD_CITTA={NOME!r}: città sconosciuta (note: {", ".join(CITTA)})')
C = CITTA[NOME]
TZ = ZoneInfo(C['tz'])


def static_name(day: str) -> str:
    return f"{C['static']}_static_gtfs_{day}.zip"


def active_services(z: zipfile.ZipFile, day: str) -> set:
    """service_ids running on `day`: calendar.txt (weekday and date range) when present,
    then calendar_dates.txt additions (1) and removals (2). Rome and Naples have only
    calendar_dates.txt, so for them this is the rule used before."""
    names = set(z.namelist())
    s = set()
    if 'calendar.txt' in names:
        cal = pd.read_csv(z.open('calendar.txt'), dtype=str)
        wd = ('monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday')[
            _date(int(day[:4]), int(day[4:6]), int(day[6:])).weekday()]
        s |= set(cal[(cal[wd] == '1') & (cal.start_date <= day) & (cal.end_date >= day)].service_id)
    if 'calendar_dates.txt' in names:
        cd = pd.read_csv(z.open('calendar_dates.txt'), dtype=str)
        cd = cd[cd.date == day]
        s |= set(cd[cd.exception_type == '1'].service_id)
        s -= set(cd[cd.exception_type == '2'].service_id)
    return s


@lru_cache(maxsize=6)
def _day_trips(static_zip: str, day: str):
    """Scheduled trips of `day`: key table (route_id, direction_id, start_time -> trip_id, without
    ambiguous keys) and the stop list of every trip [(stop_seq, stop_id), ...]."""
    z = zipfile.ZipFile(static_zip)
    tr = pd.read_csv(z.open('trips.txt'), dtype=str, usecols=['route_id', 'service_id', 'trip_id', 'direction_id'])
    tr = tr[tr.service_id.isin(active_services(z, day))]
    ids = set(tr.trip_id)
    parts = []
    for ch in pd.read_csv(z.open('stop_times.txt'), dtype=str, chunksize=2_000_000,
                          usecols=['trip_id', 'stop_sequence', 'stop_id', 'departure_time']):
        parts.append(ch[ch.trip_id.isin(ids)])
    st = pd.concat(parts, ignore_index=True)
    st['seq'] = st.stop_sequence.astype(int)
    st = st.sort_values(['trip_id', 'seq'])
    first = st.groupby('trip_id', sort=False).departure_time.first()
    tr = tr.assign(start_time=tr.trip_id.map(first)).dropna(subset=['start_time'])
    n = tr.groupby(['route_id', 'direction_id', 'start_time']).trip_id.transform('size')
    keys = tr[n == 1].set_index(['route_id', 'direction_id', 'start_time']).trip_id
    stops = {t: list(zip(g.seq.to_numpy(), g.stop_id.to_numpy())) for t, g in st.groupby('trip_id', sort=False)}
    audit = dict(trips=len(tr), ambiguous_keys=int((n > 1).sum()))
    return keys, stops, audit


def choose_static_by_keys(static_dir: Path, sd: str, v: pd.DataFrame):
    """For 'route_dir_start' cities: the copy of `sd`, the next day's or the previous day's
    (the HSL collection of timetables starts on 14/12/2026), the one matching more vehicle keys."""
    from datetime import datetime, timedelta
    d0 = datetime.strptime(sd, '%Y%m%d')
    best, cand = None, {}
    k = v.drop_duplicates(['route_id', 'direction_id', 'start_time'])
    for off in (0, 1, -1, 2):
        day = (d0 + timedelta(days=off)).strftime('%Y%m%d')
        z = static_dir / static_name(day)
        if not z.exists():
            continue
        keys, _, _ = _day_trips(str(z), sd)
        idx = pd.MultiIndex.from_arrays([k.route_id, k.direction_id.astype('Int64').astype(str), k.start_time])
        share = float(idx.isin(keys.index).mean()) if len(k) else 0.0
        cand[z.name] = round(share, 4)
        if best is None or share > best[1] + 1e-9:
            best = (z, share)
    return None if best is None else (best[0], None, best[1], cand)


def static_for(static_dir: Path, day: str):
    """The copy of `day`, else the next day's, else the previous day's (None if none exists)."""
    from datetime import datetime, timedelta
    d0 = datetime.strptime(day, '%Y%m%d')
    for off in (0, 1, -1):
        z = static_dir / static_name((d0 + timedelta(days=off)).strftime('%Y%m%d'))
        if z.exists():
            return z
    return None


def remap_night(v: pd.DataFrame, static_dir: Path) -> pd.DataFrame:
    """HSL writes a trip running after midnight on the calendar day ('20261214', '00:30:00') while
    the timetable keeps it on the previous service day ('20261213', '24:30:00'). A row starting
    before 06:00 whose key is not a trip of its own day but is one of the previous service day
    with 24 h added is moved to that service day. Other cities and other rows are unchanged."""
    if C['match'] != 'route_dir_start' or v.empty:
        return v
    from datetime import datetime, timedelta
    v = v.copy()
    h = pd.to_numeric(v.start_time.str[:2], errors='coerce')
    d = v.direction_id.astype('Int64').astype(str)
    for sd in sorted(v.loc[h < 6, 'start_date'].dropna().unique()):
        prev = (datetime.strptime(sd, '%Y%m%d') - timedelta(days=1)).strftime('%Y%m%d')
        z_sd, z_prev = static_for(static_dir, sd), static_for(static_dir, prev)
        if z_prev is None:
            continue
        k_prev = _day_trips(str(z_prev), prev)[0].index
        k_sd = _day_trips(str(z_sd), sd)[0].index if z_sd is not None else pd.MultiIndex.from_tuples([], names=k_prev.names)
        rows = (v.start_date == sd) & (h < 6)
        t24 = (h + 24).astype('Int64').astype(str).str.zfill(2) + v.start_time.str[2:]
        own = pd.MultiIndex.from_arrays([v.route_id, d, v.start_time]).isin(k_sd)
        night = pd.MultiIndex.from_arrays([v.route_id, d, t24]).isin(k_prev)
        move = rows.to_numpy() & ~own & night
        v.loc[move, 'start_date'] = prev
        v.loc[move, 'start_time'] = t24[move]
    return v


def normalise(v: pd.DataFrame, sd: str, static_zip: Path) -> tuple[pd.DataFrame, dict]:
    """Vehicle rows of service day `sd` with trip_id and stop_seq filled in, for
    'route_dir_start' cities (see the module docstring); other cities unchanged."""
    if C['match'] != 'route_dir_start':
        return v, {}
    keys, stops, audit = _day_trips(str(static_zip), sd)
    v = v.copy()
    d = v.direction_id.astype('Int64').astype(str)
    idx = pd.MultiIndex.from_arrays([v.route_id, d, v.start_time])
    pos = keys.index.get_indexer(idx)
    v['trip_id'] = pd.Series(keys.to_numpy()[pos], index=v.index).where(pos >= 0)
    v['direction_id'] = d.where(d != '<NA>')
    v = v.sort_values(['trip_id', 'ts'])
    seq = []
    last_trip, last = None, -1
    for t, s in zip(v.trip_id.to_numpy(), v.stop_id.to_numpy()):
        if t != last_trip:
            last_trip, last = t, -1
        q = None
        if isinstance(t, str) and isinstance(s, str):
            for qq, ss in stops.get(t, ()):
                if qq >= last and ss == s:
                    q = qq
                    break
        if q is not None:
            last = q
        seq.append(q)
    v['stop_seq'] = pd.array(seq, dtype='Int64')
    vehicles_keys = v.drop_duplicates(['route_id', 'direction_id', 'start_time'])
    audit = dict(audit, rows=len(v), rows_with_trip=int(v.trip_id.notna().sum()),
                 rows_with_seq=int(v.stop_seq.notna().sum()),
                 trips_seen=int(len(vehicles_keys)), trips_matched=int(vehicles_keys.trip_id.notna().sum()),
                 unmatched_routes=sorted(set(vehicles_keys.loc[vehicles_keys.trip_id.isna(), 'route_id'].dropna()))[:30])
    return v, audit
