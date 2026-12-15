#!/usr/bin/env python3
"""D1 - observed stop passages and delays from vehicle positions.

For every trip and stop sequence s the passage is reconstructed from the vehicle
snapshots (vehicle timestamp, current_stop_sequence, current_status):
  exact      first snapshot STOPPED_AT s                    -> t_lo = t_hi = ts
  interval   last snapshot still before s (seq < s, or IN_TRANSIT_TO s) and first
             snapshot beyond s (seq > s): the passage lies in (t_lo, t_hi]
Only intervals shorter than --max-interval seconds are kept (gaps in the polling or
in the vehicle reports are not bridged). Delay = passage - scheduled arrival
(service-day seconds of the daily static GTFS, local time of the city: see citta.py). The point estimate of
an interval passage is its midpoint, always flagged.

Operator prediction check: for each TripUpdate (first stop_time_update) issued at
time tau for stop s with predicted arrival time, the error is predicted - observed,
reported together with the naive baseline that propagates the last observed delay.
"""
from __future__ import annotations

import argparse
import json
import zipfile
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

import citta  # noqa: E402  city of the analysis (DISD_CITTA, default Rome)

ROME = citta.TZ          # name kept for the modules that import it; Europe/Helsinki for HSL


def posix(series) -> pd.Series:
    """ISO strings -> integer POSIX seconds, independent of pandas' datetime unit."""
    t = pd.to_datetime(series, utc=True)
    return ((t - pd.Timestamp('1970-01-01', tz='UTC')).dt.total_seconds()).astype('int64')


def hms(s: str) -> int:
    h, m, x = (int(p) for p in s.split(':'))
    return h * 3600 + m * 60 + x


def service_day_epoch(start_date: str) -> int:
    """POSIX seconds of the GTFS service-day origin (noon minus 12 h, local time)."""
    d = datetime.strptime(start_date, '%Y%m%d').replace(hour=12, tzinfo=ROME)
    return int(d.timestamp()) - 12 * 3600


def load_schedule(static_zip: Path, trip_ids) -> pd.DataFrame:
    z = zipfile.ZipFile(static_zip)
    st = pd.read_csv(z.open('stop_times.txt'), dtype=str,
                     usecols=['trip_id', 'stop_sequence', 'stop_id', 'arrival_time', 'departure_time'])
    st = st[st.trip_id.isin(set(trip_ids))].copy()
    st['stop_seq'] = st.stop_sequence.astype(int)
    st['sched_arr'] = st.arrival_time.map(hms)
    st['sched_dep'] = st.departure_time.map(hms)
    return st[['trip_id', 'stop_seq', 'stop_id', 'sched_arr', 'sched_dep']]


def passages(vp: pd.DataFrame, max_interval: float = 180) -> pd.DataFrame:
    v = vp.dropna(subset=['trip_id', 'stop_seq', 'ts']).copy()
    v['stop_seq'] = v.stop_seq.astype(int)
    v = v.sort_values(['trip_id', 'start_date', 'ts']).drop_duplicates(['trip_id', 'start_date', 'ts', 'stop_seq', 'status'])
    out = []
    for (tid, sd), g in v.groupby(['trip_id', 'start_date'], sort=False):
        ts, seq, stat = g.ts.to_numpy(), g.stop_seq.to_numpy(), g.status.to_numpy()
        route = g.route_id.dropna().iloc[0] if g.route_id.notna().any() else None
        exact = {}
        for t, s, x in zip(ts, seq, stat):
            if x == 'STOPPED_AT' and s not in exact:
                exact[s] = t
        for s, t in exact.items():
            out.append((tid, sd, route, s, t, t, 'exact'))
        # stops passed between consecutive snapshots without a STOPPED_AT report
        for i in range(1, len(ts)):
            s0, s1 = seq[i - 1], seq[i]
            if s1 <= s0:
                continue
            # IN_TRANSIT_TO (and INCOMING_AT, used by HSL, never by Rome) s0 means s0 not yet
            # reached; STOPPED_AT s0 means s0 already reached.
            # At the later snapshot the vehicle is heading to (or at) s1, so s1-1 has been passed.
            lo_stop = s0 if stat[i - 1] in ('IN_TRANSIT_TO', 'INCOMING_AT') else s0 + 1
            hi_stop = s1 - 1
            if ts[i] - ts[i - 1] > max_interval:
                continue
            for s in range(lo_stop, hi_stop + 1):
                if s not in exact:
                    out.append((tid, sd, route, s, ts[i - 1], ts[i], 'interval'))
    p = pd.DataFrame(out, columns=['trip_id', 'start_date', 'route_id', 'stop_seq', 't_lo', 't_hi', 'kind'])
    return p.drop_duplicates(['trip_id', 'start_date', 'stop_seq'])


def attach_schedule(p: pd.DataFrame, sched: pd.DataFrame) -> pd.DataFrame:
    m = p.merge(sched, on=['trip_id', 'stop_seq'], how='inner')
    m = m.merge(sched.groupby('trip_id').stop_seq.max().rename('n_stops').reset_index(), on='trip_id', how='left')
    origin = m.start_date.map({d: service_day_epoch(d) for d in m.start_date.unique()})
    m['t_obs'] = (m.t_lo + m.t_hi) / 2
    m['delay_s'] = m.t_obs - origin - m.sched_arr
    m['delay_halfwidth_s'] = (m.t_hi - m.t_lo) / 2
    return m


def operator_check(tu: pd.DataFrame, obs: pd.DataFrame) -> pd.DataFrame:
    """Error of the operator's next-stop prediction vs observed passage, and of the
    naive constant-delay propagation (last observed delay of the same trip)."""
    t = tu.dropna(subset=['arr_time', 'stop_seq', 'ts']).copy()
    t['stop_seq'] = t.stop_seq.astype(int)
    t['tau'] = posix(t.fetch_utc)
    targets = obs[obs.delay_halfwidth_s <= 60][['trip_id', 'start_date', 'stop_seq', 't_obs', 'sched_arr', 'kind']]
    e = t.merge(targets, on=['trip_id', 'start_date', 'stop_seq'], how='inner')
    e = e[e.t_obs > e.tau]                                  # only genuine forecasts
    e['horizon_s'] = e.t_obs - e.tau
    e['op_error_s'] = e.arr_time - e.t_obs
    # naive: last observed delay of the trip before tau, propagated unchanged
    o = obs.sort_values('t_hi')[['trip_id', 'start_date', 't_hi', 'delay_s']]
    e = e.sort_values('tau')
    e = pd.merge_asof(e, o.rename(columns={'t_hi': 'tau', 'delay_s': 'last_delay'}).sort_values('tau'),
                      on='tau', by=['trip_id', 'start_date'], direction='backward', allow_exact_matches=True)
    origin = e.start_date.map({d: service_day_epoch(d) for d in e.start_date.unique()}).astype('int64')
    e['naive_pred'] = origin + e.sched_arr + e.last_delay
    e['naive_error_s'] = e.naive_pred - e.t_obs
    return e


def choose_static(static_dir: Path, sd: str, trip_ids):
    """Timetable for the vehicles of service day `sd` in one archive.

    The daily copy of the static GTFS is taken in the early morning; RSM sometimes publishes a
    new version later that day and the real-time feed switches to it at once (seen on 7/12/2026:
    with the 7/12 copy only 61-74% of the trips matched and half the 'delays' exceeded one hour,
    because trip_ids are reused with other times; with the 8/12 copy 100% matched and the median
    |delay| was 4-5 min). So the copy of `sd` and the next day's copy are both tried and the one
    in which more of the observed trip_ids exist is used (ties keep the copy of `sd`)."""
    nxt = (datetime.strptime(sd, '%Y%m%d') + timedelta(days=1)).strftime('%Y%m%d')
    best, cand = None, {}
    ids = pd.Index(trip_ids)
    for day in (sd, nxt):
        z = static_dir / citta.static_name(day)
        if not z.exists():
            continue
        tr = pd.read_csv(zipfile.ZipFile(z).open('trips.txt'), dtype=str, usecols=['trip_id']).trip_id
        share = float(ids.isin(tr).mean()) if len(ids) else 0.0
        cand[z.name] = round(share, 4)
        if best is None or share > best[2]:
            best = (z, None, share)
    return None if best is None else (*best, cand)


def static_used(results: Path, sd: str, static_dir: Path = Path.home() / 'disd_data' / 'static') -> Path:
    """Timetable file chosen by delays.py for service day `sd` (recorded in delays_report.json);
    the day's own copy if the report does not say (results made before 13/12/2026)."""
    r = results / 'delays_report.json'
    if r.exists():
        f = json.loads(r.read_text(encoding='utf-8')).get('static_used', {}).get(sd, {}).get('file')
        if f:
            return static_dir / f
    return static_dir / citta.static_name(sd)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--data', type=Path, default=Path.home() / 'disd_data')
    ap.add_argument('--out', type=Path, required=True)
    ap.add_argument('--max-interval', type=float, default=180)
    ap.add_argument('--dates', help='comma-separated service days YYYYMMDD to keep (default: all)')
    a = ap.parse_args(argv)
    keep = set(a.dates.split(',')) if a.dates else None
    a.out.mkdir(parents=True, exist_ok=True)
    rep = {}
    allobs, allerr = [], []
    # one timetable version per service day, chosen on all the day's trip_ids (see choose_static)
    vt = citta.C['vehicles'] + '.parquet'
    rep['city'] = citta.NOME
    by_keys = citta.C['match'] == 'route_dir_start'
    day_trips = {}
    for d in sorted((a.data / 'processed').glob('rt_*')):
        if (d / vt).exists():
            cols = ['start_date', 'route_id', 'direction_id', 'start_time'] if by_keys else ['start_date', 'trip_id']
            v = pd.read_parquet(d / vt, columns=cols).dropna()
            if by_keys:                # HSL night trips: calendar day -> service day (citta.py)
                v = citta.remap_night(v, a.data / 'static')
            for sd, g in v.groupby('start_date'):
                if not keep or sd in keep:
                    if by_keys:
                        day_trips.setdefault(sd, []).append(g.drop_duplicates())
                    else:
                        day_trips.setdefault(sd, set()).update(g.trip_id)
    chosen = {}
    for sd, ids in sorted(day_trips.items()):
        c = (citta.choose_static_by_keys(a.data / 'static', sd, pd.concat(ids).drop_duplicates()) if by_keys
             else choose_static(a.data / 'static', sd, list(ids)))
        if c is not None:
            chosen[sd] = c[0].name
            rep.setdefault('static_used', {})[sd] = dict(file=c[0].name, trips_matched=round(c[2], 4),
                                                         candidates=c[3])
    for d in sorted((a.data / 'processed').glob('rt_*')):
        if not (d / vt).exists():
            continue
        vp = citta.remap_night(pd.read_parquet(d / vt), a.data / 'static')
        for sd, g in vp.groupby('start_date'):
            if keep and sd not in keep:
                continue
            if sd not in chosen:
                rep.setdefault('missing_static', []).append(sd)
                continue
            g, aud = citta.normalise(g, sd, a.data / 'static' / chosen[sd])
            if aud:
                m = rep.setdefault('matching', {}).setdefault(sd, dict(rows=0, rows_with_trip=0, rows_with_seq=0))
                for k_ in ('rows', 'rows_with_trip', 'rows_with_seq'):
                    m[k_] += aud[k_]
                m['ambiguous_keys'] = aud['ambiguous_keys']
                m.setdefault('unmatched_routes', set()).update(aud['unmatched_routes'])
            p = passages(g, a.max_interval)
            sch = load_schedule(a.data / 'static' / chosen[sd], p.trip_id.unique())
            if p.empty or not p.trip_id.isin(sch.trip_id).any():   # nothing of this day to match here
                rep.setdefault('archives_without_match', []).append(f'{d.name}:{sd}:{len(g)}')
                continue
            obs = attach_schedule(p, sch)
            obs['archive'] = d.name
            allobs.append(obs)
            if citta.C['tu'] and (d / f"{citta.C['tu']}.parquet").exists():
                tu = pd.read_parquet(d / f"{citta.C['tu']}.parquet")
                allerr.append(operator_check(tu[tu.start_date == sd], obs))
    for m in rep.get('matching', {}).values():
        m['unmatched_routes'] = sorted(m['unmatched_routes'])
    obs = pd.concat(allobs, ignore_index=True)
    if not allerr:                     # no operator predictions compared (see citta.py)
        rep['operator_check'] = 'not done: no comparable operator predictions for this city'
        obs.to_parquet(a.out / 'observed_passages.parquet', index=False)
        rep.update(passages=len(obs), exact=int((obs.kind == 'exact').sum()),
                   interval=int((obs.kind == 'interval').sum()), trips=int(obs.trip_id.nunique()))
        (a.out / 'delays_report.json').write_text(json.dumps(rep, indent=1))
        print(json.dumps(rep, indent=1))
        return
    err = pd.concat(allerr, ignore_index=True)
    obs.to_parquet(a.out / 'observed_passages.parquet', index=False)
    err.to_parquet(a.out / 'operator_vs_observed.parquet', index=False)

    def q(x):
        return {k: round(float(v), 1) for k, v in x.quantile([.05, .25, .5, .75, .95]).items()}
    ok = err.dropna(subset=['naive_error_s'])
    rep.update(
        passages=len(obs), exact=int((obs.kind == 'exact').sum()), interval=int((obs.kind == 'interval').sum()),
        trips=int(obs.trip_id.nunique()), delay_quantiles_s=q(obs.delay_s),
        interval_halfwidth_median_s=float(obs.loc[obs.kind == 'interval', 'delay_halfwidth_s'].median()),
        forecasts_checked=len(err), forecasts_with_naive=len(ok),
        operator_mae_s=round(float(ok.op_error_s.abs().mean()), 1),
        naive_mae_s=round(float(ok.naive_error_s.abs().mean()), 1),
        operator_error_quantiles_s=q(ok.op_error_s), naive_error_quantiles_s=q(ok.naive_error_s),
        horizon_median_s=float(ok.horizon_s.median()),
        by_target_kind={k: dict(n=len(g), operator_mae_s=round(float(g.op_error_s.abs().mean()), 1),
                                naive_mae_s=round(float(g.naive_error_s.abs().mean()), 1))
                        for k, g in ok.groupby('kind')},
        by_horizon={str(k): dict(n=len(g), operator_mae_s=round(float(g.op_error_s.abs().mean()), 1),
                                 naive_mae_s=round(float(g.naive_error_s.abs().mean()), 1))
                    for k, g in ok.groupby(pd.cut(ok.horizon_s, [0, 60, 180, 300, 600, 3600]), observed=True)},
        scope='first check on the archives available; next-stop horizon only; not a model yet')
    (a.out / 'delays_report.json').write_text(json.dumps(rep, indent=1))
    print(json.dumps(rep, indent=1))


if __name__ == '__main__':
    main()
