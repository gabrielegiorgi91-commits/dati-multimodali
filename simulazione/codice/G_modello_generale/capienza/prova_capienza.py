#!/usr/bin/env python3
"""Un'interruzione con i mezzi che si riempiono: chi non entra aspetta il mezzo dopo o cambia strada.

Chi viaggia   le persone sui treni che l'interruzione taglia: posti di quei treni × riempimento ipotizzato. Sono divise
              in parti uguali fra tutti i viaggi colpiti: ogni coppia di zone e ogni partenza (ogni `--step` minuti
              nella finestra) il cui viaggio più veloce passava di lì pesa uguale. Una partenza con meno viaggi
              colpiti porta quindi meno persone. Non è domanda osservata: è un'ipotesi dichiarata.
Posti liberi  per ogni corsa: posti del mezzo × (1 − quota già occupata). La quota viene dal file delle ipotesi
              (`ipotesi_riempimento.csv`, una colonna per prova): per i bus di Roma pesa le classi osservate
              (`linee_urbane.csv`), per metro e treni è un'ipotesi. I posti liberi valgono per ogni tratto della corsa.
Posti nuovi   un viaggiatore occupa un posto libero solo sui tratti che nel suo viaggio normale non faceva (stessa linea,
              stesse due fermate di seguito = stesso tratto, anche se la corsa è un'altra). Sui tratti che faceva già
              era fra i passeggeri abituali, contati nella quota già occupata: con l'interruzione prende una corsa
              diversa, ma su quella corsa trova il posto lasciato da chi a sua volta è in ritardo.
Regola        chi sale prima ha il posto. Si procede per ora di partenza. A ogni giro ciascuno prende la strada più
              veloce fra quelle ancora aperte; si accettano i viaggi in ordine di prima salita finché c'è posto su tutti
              i tratti nuovi; un tratto pieno si chiude (nessun altro lo attraversa) e chi è rimasto fuori cerca di
              nuovo. È una soluzione ammissibile costruita con questa regola, non l'ottimo.
Con `--prova nessuna` i posti non hanno limite: è il calcolo del catalogo, ripetuto per ogni partenza (confronto).
Navette       con `--shuttles FILE --allocation "Percorso=4,Altro=2"` si aggiungono bus sostitutivi alla rete con
              l'interruzione (non a quella normale). Il file dà i percorsi (fermate esistenti), i posti, la sosta al
              capolinea e dopo quanti minuti partono; i tempi fra le fermate sono la mediana delle corse di una linea
              esistente nella finestra, usata nei due versi. Con n bus su un percorso parte una corsa da ogni
              capolinea ogni (2 × (tempo + sosta)) / n minuti: metà dei bus comincia da ogni capolinea. Le navette
              partono vuote. Il totale dei minuti persi è lo stesso del modello: qui si sceglie solo dove mettere i bus.
Limiti: le persone già a bordo non si muovono; i viaggi colpiti pesano tutti uguale; mezzi in orario; un tratto chiuso
è chiuso anche per chi lo faceva già nel viaggio normale.
Una corsa lunga si può fermare e riprendere: con `--budget` si ferma dopo la partenza in corso quando il tempo è finito e
scrive lo stato (stato.pkl) insieme all'esito delle partenze fatte; con `--resume` riparte da lì e dà lo stesso risultato.
Con `--engine veloce` le ricerche le fa il motore veloce (G_modello_generale/motore_veloce, serve numba): stessi numeri, prima.
Uscita: riepilogo.json, linee.csv, gruppi.npz, stato.pkl."""
from __future__ import annotations

import argparse
import json
import multiprocessing as mp
import os
import pickle
import sys
import time
import zipfile
from collections import defaultdict
from pathlib import Path

import numpy as np
import pandas as pd

QUI = Path(__file__).resolve().parent
sys.path.insert(0, str(QUI.parent / 'src'))
import generale as g  # noqa: E402
from generale import AFTER, WORSE, Net, feed, legs, rd  # noqa: E402
from network import Network, StopCall, Trip  # noqa: E402

SEP = '#@'                       # pezzo di una corsa tagliata: id della corsa + SEP + posizione della prima fermata
NET = RT = SEC = None
SHUTTLES = ()                    # runs that exist only with the interruption
SHUTTLE_SEATS = 0


# ------------------------------------------------------------------ posti e riempimento
def seats(net, date, hyp):
    """(posti di ogni corsa, quota già occupata di ogni corsa, da dove viene il dato per linea)."""
    M = pd.read_csv(QUI / 'modelli.csv')
    L = pd.read_csv(QUI / 'linee_urbane.csv', dtype={'route_id': str}).set_index('route_id')
    P = pd.read_csv(QUI / 'treni_posti.csv', dtype={'treno': str}).sort_values('giorni_2026', ascending=False).drop_duplicates('treno').set_index('treno').posti_totali
    tr = pd.read_csv(zipfile.ZipFile(rd.feed_files(date)['trenitalia']).open('trips.txt'), dtype=str)
    number = dict(zip('trenitalia:' + tr.trip_id, tr.trip_short_name)) if 'trip_short_name' in tr else {}
    w = lambda r: float((r.posti_totali * r.esemplari).sum() / r.esemplari.sum())
    ok = M.dropna(subset=['posti_totali', 'esemplari'])
    cotral = w(ok[(ok.gestore == 'Cotral') & (ok.modo == 'bus')])
    fer = ok[ok.gestore == 'Cotral (ferrovie)']
    rail = {'ROMALIDO': w(fer[fer.modello.str.contains('MA300|MA200')]), 'RVURB': w(fer[fer.modello.str.contains('E84 ')]), 'RVEXT': w(fer[fer.modello.str.contains('E84A|MRP236')])}
    known = [float(x) for x in P.reindex([v for v in number.values() if v in P.index]).values]
    train = float(np.mean(known))
    h = hyp.astype(float) / 100
    with_data = L[L.con_dato > 0]
    bus_fill = (with_data.vuoto * h.bus_vuoto + with_data.posti_liberi * h.bus_posti_liberi + with_data.solo_in_piedi * h.bus_solo_in_piedi)
    no_data = float(h.bus_senza_dato) if pd.notna(h.bus_senza_dato) else float(bus_fill.mean())
    cap, fill, src = np.zeros(len(net.trips)), np.zeros(len(net.trips)), {}
    for k, t in enumerate(net.trips):
        fd, rid = t.route_id.split(':', 1)
        if fd == 'navetta':
            cap[k], fill[k], src[net.lines[k]] = SHUTTLE_SEATS, 0.0, 'navetta vuota'
            continue
        if fd == 'urban':
            c, s = (L.posti.get(rid), 'linea') if rid in L.index else (None, '')
            f = h.metro if t.mode == 'metro' else float(bus_fill[rid]) if rid in bus_fill.index else no_data
            s = 'ipotesi' if t.mode == 'metro' else 'classi osservate' if rid in bus_fill.index else 'media delle linee con il dato'
        elif fd == 'trenitalia':
            c, f, s = P.get(number.get(t.trip_id, ''), train), h.treno, 'ipotesi'
        elif fd == 'cotral_rail':
            c, f, s = rail.get(rid, train), h.treno, 'ipotesi'
        else:
            c, f, s = cotral, no_data, 'media delle linee con il dato'
        if c is None or not c > 0:
            raise ValueError(f'no seats for {t.route_id}')
        cap[k], fill[k] = c, f
        src[net.lines[k]] = s
    return cap, fill, src


# ------------------------------------------------------------------ rete con i tagli
def pieces(t, rule, pos):
    if rule == 'via':
        return []
    out, cur, first = [], [], 0
    for i, c in enumerate(t.stops):
        cur.append(c)
        if i in pos:
            out.append((first, cur))
            cur, first = [], i + 1
    out.append((first, cur))
    return [Trip(t.trip_id + (f'{SEP}{f}' if f else ''), t.route_id, t.mode, p) for f, p in out if len(p) >= 2]


def cut_network(net, hits):
    """As generale.Net.apply, from runs already chosen: {run: ('via', ()) | ('taglia', positions)}."""
    n = Network()
    n.stops, n.foot = net.base.stops, net.foot
    n.trips, touched, extra = list(net.trips), set(), []
    for k, (rule, pos) in hits.items():
        t = net.trips[k]
        touched |= {c.stop for c in t.stops}
        ps = pieces(t, rule, pos)
        n.trips[k] = ps[0] if ps else Trip(t.trip_id, t.route_id, t.mode, [])
        extra += ps[1:]
    first = len(n.trips)
    n.trips += extra
    n.boardings = dict(net.base.boardings)
    new = defaultdict(list)
    for k in SHUTTLES:
        touched |= {c.stop for c in net.trips[k].stops}
    for s in touched:
        new[s] = [b for b in net.base.boardings.get(s, ()) if b[0] not in hits]
    for k in [*hits, *(k for k in SHUTTLES if k not in hits), *range(first, len(n.trips))]:
        for p, c in enumerate(n.trips[k].stops[:-1]):
            if c.pickup == 0:
                new[c.stop].append((k, p, c.dep))
    n.boardings.update(new)
    return n


def add_shuttles(net, cfg, alloc, t0, t1):
    """Adds the shuttle runs to net.trips (not to the network without interruptions). Returns their indices and a
    description of each route. alloc: {route name: number of buses}."""
    like = [t for t in net.trips if t.route_id == cfg['linea_dei_tempi']]
    out, info, lay = [], {}, int(cfg['sosta_capolinea_min'] * 60)
    for name, n in alloc.items():
        if not n:
            continue
        stops, hop = cfg['percorsi'][name], []
        for x, y in zip(stops, stops[1:]):
            d = []
            for t in like:
                s = [c.stop for c in t.stops]
                if x in s and y in s and s.index(x) < s.index(y) and t0 <= t.stops[s.index(x)].dep < t1:
                    d.append(t.stops[s.index(y)].arr - t.stops[s.index(x)].dep)
            if not d:
                raise SystemExit(f'no run of {cfg["linea_dei_tempi"]} between {x} and {y} in the window')
            hop.append(int(np.median(d)))
        cycle = 2 * (sum(hop) + lay)
        head, runs = cycle / n, 0
        for way, (ss, hh) in enumerate(((stops, hop), (stops[::-1], hop[::-1]))):
            m = 0
            while (dep := int(t0 + cfg['inizio_min_dopo'] * 60 + m * head)) < t1:
                calls, at = [], dep
                for i, s in enumerate(ss):
                    calls.append(StopCall(s, at, at, 0, 0))
                    at += hh[i] if i < len(hh) else 0
                net.trips.append(Trip(f'navetta:{name}:{way}:{m}', f'navetta:{name}', like[0].mode, calls))
                net.trip_index[net.trips[-1].trip_id] = len(net.trips) - 1
                net.lines.append(f'navetta:{name}')
                out.append(len(net.trips) - 1)
                m, runs = m + 1, runs + 1
        net.names[f'navetta:{name}'] = f'navetta {name}'
        info[name] = dict(bus=n, fermate=[net.base.stops[s]['name'] for s in stops], secondi_fra_le_fermate=hop, minuti_del_giro=round(cycle / 60, 1), una_corsa_ogni_minuti=round(head / 60, 1), corse=runs)
    return tuple(out), info


def sections(net):
    """For every run, the id of each section: same line and same two stops in a row = same section."""
    ids, out = {}, []
    for k, t in enumerate(net.trips):
        line, s = net.lines[k], [c.stop for c in t.stops]
        out.append(np.array([ids.setdefault((line, x, y), len(ids)) for x, y in zip(s, s[1:])], np.int32))
    return out


def merge(case_hits, closed):
    hits = dict(case_hits)
    for k, pos in closed.items():
        rule, old = hits.get(k, ('taglia', ()))
        if rule == 'taglia':
            hits[k] = ('taglia', tuple(sorted(set(old) | pos)))
    return hits


# ------------------------------------------------------------------ ricerche (in parallelo dove si può)
def _base(x):
    """Destinations of zone i, leaving at t, whose fastest path uses something the case takes away: arrival and sections of that path."""
    i, t = x
    arr, n, rides = NET.origin(i, t)
    ptr, out = np.concatenate([[0], np.cumsum(n)]), []
    for j in np.where(n > 0)[0]:
        if j == i:
            continue
        mine = rides[ptr[j]:ptr[j + 1]]
        for k, b, a in mine:
            hit = HITS.get(int(k))
            if hit and (hit[0] == 'via' or any(b <= p < a for p in hit[1])):
                out.append((int(j), int(arr[j]), np.unique(np.concatenate([SEC[k2][b2:a2] for k2, b2, a2 in mine])).tobytes()))
                break
    return i, t, out


def _search(x):
    """Arrival and rides (run, boarding and alighting position on the whole run) of zone i towards the zones js."""
    i, t, js = x
    arr, lab = NET.search(RT, i, t)
    fast = hasattr(NET, 'rides_of')                 # the fast engine gives the rides without writing the legs
    out = []
    for j in js:
        rides = []
        if arr[j] >= 0:
            for tid, b, e, dep in (NET.rides_of(lab, j) if fast else
                                   [(leg['trip_id'], leg['board_pos'], leg['alight_pos'], leg['departure']) for leg in legs(lab[j]) if leg['type'] == 'ride']):
                k, off = NET.trip_index.get(tid), 0
                if k is None:
                    base, _, o = tid.rpartition(SEP)
                    k, off = NET.trip_index[base], int(o)
                rides.append((k, off + b, off + e, dep))
        out.append((j, int(arr[j]), rides))
    return i, out


def pool_map(fn, todo, workers):
    if workers > 1 and 'fork' in mp.get_all_start_methods() and len(todo) > 1:
        with mp.get_context('fork').Pool(workers) as pool:
            return list(pool.imap_unordered(fn, todo, chunksize=4))
    return list(map(fn, todo))


# ------------------------------------------------------------------ la prova
def main(argv=None):
    global NET, RT, HITS, SEC, SHUTTLES, SHUTTLE_SEATS
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--date', required=True)
    ap.add_argument('--cases', type=Path, help='casi.jsonl of the catalogue; without it the case is built again (--hour, --minutes)')
    ap.add_argument('--hour', type=float, default=8)
    ap.add_argument('--minutes', type=float, default=120)
    ap.add_argument('--case', required=True)
    ap.add_argument('--step', type=int, default=10, help='minutes between departures')
    ap.add_argument('--hypotheses', type=Path, default=QUI / 'ipotesi_riempimento.csv')
    ap.add_argument('--prova', required=True, help="column of the hypotheses file, or 'nessuna' for no limit")
    ap.add_argument('--fill', default='', help="column used for the people on the cut trains when --prova is 'nessuna'")
    ap.add_argument('--sample', type=float, default=1.0, help='share of the origin zones (tests): people and seats scale with it')
    ap.add_argument('--departures', type=int, default=0, help='only the first departures (tests)')
    ap.add_argument('--shuttles', type=Path, help='file of the shuttle routes and hypotheses')
    ap.add_argument('--allocation', default='', help='buses for each route: "Name=4,Other=2"; empty = no shuttle')
    ap.add_argument('--rounds', type=int, default=40)
    ap.add_argument('--budget', type=float, default=0, help='minutes: stop after the departure in progress when they are over')
    ap.add_argument('--resume', type=Path, help='folder with the stato.pkl of a run that stopped')
    ap.add_argument('--seed', type=int, default=17)
    ap.add_argument('--workers', type=int, default=os.cpu_count())
    ap.add_argument('--engine', choices=('attuale', 'veloce'), default='attuale')
    ap.add_argument('--out', type=Path, required=True)
    a = ap.parse_args(argv)
    a.out.mkdir(parents=True, exist_ok=True)
    clock = start = time.time()
    H = pd.read_csv(a.hypotheses).set_index('voce').drop(columns='nota')
    limit = a.prova != 'nessuna'
    hyp = H[a.prova if limit else (a.fill or H.columns[0])]
    cls = Net
    if a.engine == 'veloce':
        sys.path.insert(0, str(QUI.parent / 'motore_veloce'))
        from generale_veloce import NetVeloce as cls
    net = NET = cls.load(a.date)
    if a.cases:
        every = map(json.loads, open(a.cases, encoding='utf-8'))
    else:
        import catalogo
        every = catalogo.catalogue(net, int(a.hour * 3600), int(a.hour * 3600 + a.minutes * 60), a.seed)
    case = next(c for c in every if c['id'] == a.case)
    case = {**case, 'fermate': set(case['fermate']), 'coppie': {tuple(p) for p in case.get('coppie', ())}}
    _, HITS = net.apply(case)
    if any(r not in ('via', 'taglia') for r, _ in HITS.values()):
        raise SystemExit('only cases that cut or cancel runs (tratta, corsa, linea)')
    alloc, shuttle_info = {}, {}
    if a.shuttles and a.allocation.strip():
        cfg = json.loads(a.shuttles.read_text(encoding='utf-8'))
        alloc = {x.split('=')[0].strip(): int(x.split('=')[1]) for x in a.allocation.split(',')}
        SHUTTLE_SEATS = float(cfg['posti'])
        SHUTTLES, shuttle_info = add_shuttles(net, cfg, alloc, case['inizio'], case['fine'])
    cap, fill, src = seats(net, a.date, hyp)
    SEC = sections(net)
    free = cap * (1 - fill) * a.sample if limit else np.full(len(cap), np.inf)
    people = float(hyp.metro if net.trips[next(iter(HITS))].mode == 'metro' else hyp.treno) / 100 * sum(cap[k] for k in HITS) * a.sample
    rnd = np.random.default_rng(a.seed)
    zones = np.sort(rnd.choice(net.Z, max(1, round(net.Z * a.sample)), replace=False)) if a.sample < 1 else np.arange(net.Z)
    every_time = list(range(case['inizio'], case['fine'], a.step * 60))
    times = every_time[:a.departures or None]       # a test with fewer departures is the beginning of the whole run
    rep = dict(caso=case['id'], nome=case['nome'], giorno=a.date, motore=a.engine, prova=a.prova, ipotesi=hyp.to_dict(), partenze=[f'{t // 3600}:{t // 60 % 60:02}' for t in times], campione=a.sample,
               zone=len(zones), corse_tagliate=len(HITS), navette=shuttle_info, persone=round(people, 1), secondi_rete=round(time.time() - clock, 1))

    key = dict(caso=case['id'], giorno=a.date, prova=a.prova, navette=shuttle_info, ipotesi=hyp.to_dict(), campione=a.sample, partenze=times, seme=a.seed, giri=a.rounds)
    old = pickle.loads((a.resume / 'stato.pkl').read_bytes()) if a.resume and (a.resume / 'stato.pkl').exists() else None
    if old and json.dumps(old['key'], sort_keys=True, default=str) != json.dumps(key, sort_keys=True, default=str):
        raise SystemExit('the state to resume from belongs to another run')

    # 1. chi è colpito, per tutte le partenze della finestra: ogni viaggio colpito porta lo stesso numero di persone
    clock = time.time()
    bases = {t: {(i, j): (a0, secs) for i, _, out in pool_map(_base, [(int(i), t) for i in zones], a.workers) for j, a0, secs in out} for t in every_time}
    w = people / max(sum(map(len, bases.values())), 1)
    rep.update(viaggi_colpiti_nella_finestra=sum(map(len, bases.values())), persone_per_gruppo=round(w, 6), secondi_base=round(time.time() - clock, 1))

    # 2. una partenza alla volta
    load = {}                                                    # run -> people on each section
    closed = defaultdict(set)                                    # run -> sections that are full
    G, per_time = [], []
    used, turned = defaultdict(float), defaultdict(float)        # line -> people on sections new to them, people turned away
    if old:
        load, closed, G, per_time, used, turned = (old[x] for x in ('load', 'closed', 'G', 'per_time', 'used', 'turned'))
        rnd.bit_generator.state = old['rnd']
    rep.update(ripresa=bool(old))
    for t in times[len(per_time):]:
        if a.budget and time.time() - start > a.budget * 60:
            break
        clock = time.time()
        base = bases[t]
        pending = {x: base[x][0] for x in sorted(base)}          # the order must not depend on the machine
        tries, rounds, searches, s_net, s_search = defaultdict(int), 0, 0, 0.0, 0.0
        stat = dict(partenza=f'{t // 3600}:{t // 60 % 60:02}', gruppi=len(pending), persone=round(w * len(pending), 1), con_tratti_nuovi=0)
        while pending and rounds < a.rounds:
            rounds += 1
            tick = time.time()
            RT = g.router(cut_network(net, merge(HITS, closed)), net.anchors, net.rail_change, horizon=AFTER)
            if a.engine == 'veloce':
                net.rete(RT.net)                                 # the vectors of this network, before the processes are born
            s_net += time.time() - tick
            tick = time.time()
            by = defaultdict(list)
            for i, j in pending:
                by[i].append(j)
            found = [(i, j, arr, rides) for i, out in pool_map(_search, [(i, t, js) for i, js in sorted(by.items())], a.workers) for j, arr, rides in out]
            found.sort(key=lambda x: x[:2])                      # the order must not depend on the machine
            searches += len(by)
            s_search += time.time() - tick
            order = rnd.permutation(len(found))
            order = order[np.argsort([found[x][3][0][3] if found[x][3] else 0 for x in order], kind='stable')]
            for x in order:
                i, j, arr, rides = found[x]
                if arr < 0:                                      # not even in 3 hours
                    G.append((t, i, j, pending.pop((i, j)), -1, tries[i, j]))
                    continue
                mine = set(np.frombuffer(base[i, j][1], np.int32).tolist())
                new = [(k, p) for k, b, e, _ in rides for p, s in zip(range(b, e), SEC[k][b:e].tolist()) if s not in mine]
                full = [(k, p) for k, p in new if (load[k][p] if k in load else 0.0) + w > free[k] + 1e-9]
                if full:
                    tries[i, j] += 1
                    for k, p in full:
                        closed[k].add(p)
                    for k in {k for k, _ in full}:
                        turned[net.lines[k]] += w
                    continue
                for k, p in new:
                    if k not in load:
                        load[k] = np.zeros(len(net.trips[k].stops) - 1)
                    load[k][p] += w
                for k in {k for k, _ in new}:
                    used[net.lines[k]] += w
                stat['con_tratti_nuovi'] += bool(new)
                G.append((t, i, j, pending.pop((i, j)), arr, tries[i, j]))
        for (i, j), a0 in pending.items():                       # still without a seat after all the rounds
            G.append((t, i, j, a0, -2, tries[i, j]))
        stat.update(giri=rounds, ricerche=searches, secondi_reti=round(s_net, 1), secondi_ricerche=round(s_search, 1), senza_posto_dopo_i_giri=len(pending), tratti_chiusi=sum(map(len, closed.values())), secondi=round(time.time() - clock, 1))
        per_time.append(stat)
        print(json.dumps(stat, ensure_ascii=False), flush=True)
        (a.out / 'stato.pkl').write_bytes(pickle.dumps(dict(key=key, load=load, closed=closed, G=G, per_time=per_time, used=used, turned=turned, rnd=rnd.bit_generator.state)))

    # 3. esito
    A = np.array(G, np.int64).reshape(-1, 6)
    if not len(A):
        (a.out / 'riepilogo.json').write_text(json.dumps({**rep, 'partenze_fatte': 0, 'completa': False}, ensure_ascii=False, indent=1), encoding='utf-8')
        raise SystemExit('no departure done within the budget')
    a0, a1, tr = A[:, 3], A[:, 4], A[:, 5]
    w = np.full(len(A), w)
    ok = a1 >= 0
    cdf = lambda q: float(late[np.argsort(late)][np.searchsorted(np.cumsum(w[ok][np.argsort(late)]), q * w[ok].sum())])
    late = (a1 - a0)[ok] / 60
    top = max((float(v.max()) / free[k] for k, v in load.items() if free[k] > 0), default=0.0) if limit else 0.0
    rep.update(per_partenza=per_time, partenze_fatte=len(per_time), completa=len(per_time) == len(times), carico_massimo_su_posti_liberi=round(top, 4),
               gruppi=len(A), arrivano=int(ok.sum()), isolati=int((a1 == -1).sum()), senza_posto=int((a1 == -2).sum()), con_tratti_nuovi=sum(s['con_tratti_nuovi'] for s in per_time),
               persone_arrivano=round(float(w[ok].sum()), 1), persone_isolate=round(float(w[a1 == -1].sum()), 1), persone_senza_posto=round(float(w[a1 == -2].sum()), 1),
               minuti_medi=round(float((late * w[ok]).sum() / w[ok].sum()), 2), minuti_mediana=round(cdf(.5), 2), minuti_p90=round(cdf(.9), 2),
               minuti_persona_totali=round(float((late * w[ok]).sum()), 1), minuti_persona_con_chi_non_arriva_a_3_ore=round(float((late * w[ok]).sum() + ((A[:, 0] + AFTER - a0)[~ok] / 60 * w[~ok]).sum()), 1), secondi_totali_non_pesati=int((a1 - a0)[ok].sum()),
               persone_oltre_5_minuti=round(float(w[ok][late * 60 > WORSE].sum()), 1), persone_rimandate=round(float(w[tr > 0].sum()), 1),
               corse_con_tratti_pieni=len(closed), tratti_pieni=sum(map(len, closed.values())),
               anticipi=int((late < 0).sum()), secondi_totali=round(sum(s['secondi'] for s in per_time), 1))
    rep['navette_carico'] = {net.names[l]: dict(saliti=round(used.get(l, 0.0), 1), carico_massimo_su_posti=round(max((float(load[k].max()) / (cap[k] * a.sample) for k in SHUTTLES if net.lines[k] == l and k in load), default=0.0), 3),
                                               corse_usate=sum(1 for k in SHUTTLES if net.lines[k] == l and k in load)) for l in sorted({net.lines[k] for k in SHUTTLES})}
    lines = pd.DataFrame([dict(linea=net.names.get(l, l), saliti_su_tratti_nuovi=round(used[l], 1), rimandati=round(turned.get(l, 0), 1), riempimento=src.get(l, '')) for l in sorted(used, key=used.get, reverse=True)])
    full_runs = defaultdict(int)
    for k in closed:
        full_runs[net.names.get(net.lines[k], net.lines[k])] += 1
    lines['corse_piene'] = lines.linea.map(full_runs).fillna(0).astype(int)
    lines.to_csv(a.out / 'linee.csv', index=False, encoding='utf-8')
    np.savez_compressed(a.out / 'gruppi.npz', gruppi=A, colonne=np.array(['partenza', 'da', 'a', 'arrivo_senza_interruzione', 'arrivo', 'volte_rimandato']), persone_per_gruppo=w[0])
    # arrivo: -1 = non arriva entro 3 ore, -2 = ancora senza posto dopo tutti i giri
    (a.out / 'riepilogo.json').write_text(json.dumps(rep, ensure_ascii=False, indent=1), encoding='utf-8')
    print(json.dumps({k: v for k, v in rep.items() if k not in ('per_partenza', 'ipotesi')}, ensure_ascii=False))
    print(lines.head(15).to_string(index=False))
    if (rep['anticipi'] and not SHUTTLES) or top > 1 + 1e-6:      # with shuttles a trip may become faster than normal
        raise SystemExit('ERROR: an interruption made something faster, or a section holds more people than its free seats')


if __name__ == '__main__':
    main()
