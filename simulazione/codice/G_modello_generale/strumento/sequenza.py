#!/usr/bin/env python3
"""Più segnalazioni in fila: la rete regolare, poi guasti che arrivano e si chiudono a orari diversi, ognuno calcolato subito.

    python sequenza.py --date 20261215 --scenario SCENARIO.json --out CARTELLA

Lo scenario lo scrive una persona (non sono segnalazioni vere):
    {"titolo": "...", "inizio": "8:00", "minuti": 120,
     "eventi": [{"ora": "8:05", "chiude": "tratta|urban|metro|CAVOUR|COLOSSEO"},
                {"ora": "8:25", "chiude": "tratta|urban|metro|BARBERINI|SPAGNA", "minuti": 90},
                {"ora": "8:50", "riapre": "tratta|urban|metro|CAVOUR|COLOSSEO"}]}
  chiude  un guasto del catalogo (o "linea|<route id>") che comincia a quell'ora e dura i minuti ipotizzati;
  riapre  un guasto aperto prima finisce a quell'ora.

A ogni evento l'orologio riparte e si calcola lo stato della rete per chi parte a quell'ora, con tutti i guasti aperti in quel
momento, ognuno con la sua finestra (Net.effect del modello generale con il motore veloce, caso `insieme` se sono più di uno):
che cosa è fermo, il quadro della città a tappe, il percorso nuovo dei collegamenti principali; se i guasti aperti sono più di
uno, anche ognuno da solo, per vedere quanto pesa averli insieme. Prima degli eventi (preparazione, non contata negli orologi):
la rete del giorno, i guasti possibili per ogni finestra, i viaggi senza guasti per ogni ora dello scenario.

Esce una pagina sola (scheda.html, fatta con mappa.py e mappa_modello.html) con la linea del tempo: ogni stato sulla mappa e
«Segui la mattina», che li fa scorrere con i tempi misurati. I numeri sono in sequenza.json.
Posti e navette non ci sono: quel calcolo vale per un guasto alla volta."""
from __future__ import annotations

import argparse
import datetime
import json
import os
import sys
import time
from collections import Counter
from pathlib import Path

import numpy as np

QUI = Path(__file__).resolve().parent
sys.path[:0] = [str(QUI), str(QUI.parent / 'src'), str(QUI.parent / 'motore_veloce')]
import generale as G  # noqa: E402
import mappa as M  # noqa: E402
from catalogo import catalogue, line_case, ready  # noqa: E402
from dal_vivo import TIPI, bello, flussi, nome_linea, nomi_zone, ora, percorso  # noqa: E402
from generale_veloce import NetVeloce  # noqa: E402
from rete_base import matrix  # noqa: E402


def sec(testo):
    h, m = testo.split(':')
    return int(h) * 3600 + int(m) * 60


def insieme(parts):
    """Il guasto da calcolare: uno solo, oppure più insieme, ognuno con la sua finestra."""
    if len(parts) == 1:
        return parts[0]
    return dict(id='insieme|' + '++'.join(c['id'] for c in parts), tipo='insieme', nome=' + '.join(c['nome'] for c in parts),
                inizio=min(c['inizio'] for c in parts), fine=max(c['fine'] for c in parts), fermate=sorted({s for c in parts for s in c['fermate']}),
                lat=round(float(np.mean([c['lat'] for c in parts])), 5), lon=round(float(np.mean([c['lon'] for c in parts])), 5), parti=parts)


def disegno(net, caso, nuovo=False):
    """Che cosa è chiuso, da disegnare: le fermate del guasto e i tratti fra due di loro lungo le corse toccate."""
    S, chiuse, seg = net.base.stops, set(caso['fermate']), set()
    punto = lambda s: tuple(int(round(v)) for v in G.xy(S[s]['lat'], S[s]['lon']))
    for k in net.hits_of(ready(caso)):
        for x, y in zip(net.trips[k].stops, net.trips[k].stops[1:]):
            if x.stop in chiuse and y.stop in chiuse and punto(x.stop) != punto(y.stop):
                seg.add(tuple(sorted((punto(x.stop), punto(y.stop)))))
    nomi = {}
    for s in sorted(chiuse):
        if s in S:
            nomi.setdefault(bello(S[s]['name']), punto(s))
    return dict(nome=caso['nome'], nuovo=nuovo, segmenti=[v for x, y in sorted(seg) for v in (*x, *y)], fermate=[[x, y, n] for n, (x, y) in sorted(nomi.items())])


def cosa_dire(net, caso, last, t, quanti, zona):
    """Il percorso prima e con il guasto dei collegamenti danneggiati principali (dal_vivo.flussi), per chi parte a t."""
    scelti = flussi(net, last, quanti)
    cut, _ = net.apply(ready(caso))
    long = G.router(cut, net.anchors, net.rail_change, horizon=G.AFTER)
    out = []
    for i in dict.fromkeys(i for i, _ in scelti):
        arr0, lab0 = net.search(net.router, i, t)
        arr1, lab1 = net.search(long, i, t)
        for j in [j for o, j in scelti if o == i]:
            _, linee0, disegno0 = percorso(net, lab0, j, t)
            passi, _, disegno1 = percorso(net, lab1, j, t) if arr1[j] >= 0 else ([], [], [])
            out.append(dict(da=zona[i], a=zona[j], da_zona=int(i), a_zona=int(j), minuti_prima=round((int(arr0[j]) - t) / 60),
                            linee_prima=list(dict.fromkeys(linee0)), minuti_dopo=round((int(arr1[j]) - t) / 60) if arr1[j] >= 0 else None,
                            passi=passi, disegno_prima=disegno0, disegno_dopo=disegno1))
    return out


def regolare(net, t, giorno, testo, titolo='Rete regolare'):
    return dict(regolare=True, partenza=t, evento=dict(ora=ora(t), testo=testo, tipo='regolare'), titolo=titolo, sotto=f'orari di {giorno} · per chi parte alle {ora(t)}',
                giorno_scritto=giorno, guasto=dict(nome=titolo, inizio=t, parti=[], corse=0, linee=[]), attivi=[], geo=dict(parti=[], riaperte=[]),
                danni_da=[0] * net.Z, pronta_s=[0] * net.Z, quadro=dict(danneggiate=0, coppie=0, minuti_medi=None, isolate=0), orologi=[], flussi=[], linee_usate=[],
                finita=True, stato='nessuna criticità segnalata', secondi_totali=0)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--date', required=True)
    ap.add_argument('--scenario', type=Path, required=True)
    ap.add_argument('--flussi', type=int, default=4, help='quanti collegamenti principali descrivere a ogni stato')
    ap.add_argument('--radius', type=int, default=400)
    ap.add_argument('--rail-change', type=int, default=300)
    ap.add_argument('--station-profile', choices=('veloce', 'centrale', 'lento'), default='centrale')
    ap.add_argument('--workers', type=int, default=os.cpu_count())
    ap.add_argument('--out', type=Path, required=True)
    a = ap.parse_args(argv)
    sc = json.loads(a.scenario.read_text(encoding='utf-8'))
    a.out.mkdir(parents=True, exist_ok=True)
    t0, eventi, durata_ip = sec(sc['inizio']), sc['eventi'], int(sc.get('minuti', 120))
    ore = [sec(e['ora']) for e in eventi]
    if ore != sorted(set(ore)) or (ore and ore[0] <= t0):
        raise SystemExit('ERRORE: gli eventi devono essere in ordine di ora, uno per ora, dopo l\'inizio')

    # ---- prima degli eventi
    c = time.time()
    net = NetVeloce.load(a.date, radius=a.radius, rail_change=a.rail_change, profile=a.station_profile)
    prep = dict(rete_s=round(time.time() - c, 1))
    c = time.time()
    casi = {}
    for e, t in zip(eventi, ore):
        if 'chiude' in e:
            t1 = t + int(e.get('minuti', durata_ip)) * 60
            if e['chiude'].startswith('linea|'):
                casi[e['chiude']] = line_case(net, e['chiude'].split('|', 1)[1], t, t1)
            else:
                by = {x['id']: x for x in catalogue(net, t, t1)}
                if e['chiude'] not in by:
                    raise SystemExit(f"ERRORE: {e['chiude']} non è fra i guasti possibili alle {e['ora']}")
                casi[e['chiude']] = by[e['chiude']]
    prep['catalogo_s'] = round(time.time() - c, 1)
    c = time.time()
    prima = {}
    for t in [t0, *ore]:
        prima[t] = M.impacchetta(M.minuti(net.set_before(t, matrix(net, t, a.workers))['arr'], t))
    prep['base_s'], prep['ore_base'] = round(time.time() - c, 1), len(prima)
    c = time.time()
    g = datetime.date(int(a.date[:4]), int(a.date[4:6]), int(a.date[6:]))
    giorno = f"{('lunedì', 'martedì', 'mercoledì', 'giovedì', 'venerdì', 'sabato', 'domenica')[g.weekday()]} {g.day}/{g.month}/{g.year}"
    pagina = dict(rete=M.dati_rete(net), partenza=t0, prima=prima[t0], orizzonte=G.HORIZON // 60, giorno=giorno)
    prep['mappa_s'] = round(time.time() - c, 1)
    zona = nomi_zone(net)
    forks = 'fork' in __import__('multiprocessing').get_all_start_methods()
    macchina = f"{os.cpu_count()} processori, {a.workers if forks else 1} processi usati"

    stati = [regolare(net, t0, giorno, 'rete regolare')]
    mappe = [dict(prima=prima[t0])]                      # le tabelle grosse della pagina: non vanno in sequenza.json
    aperti, prec = {}, 0                                # guasti aperti (id -> caso), collegamenti danneggiati dello stato prima

    def scrivi():
        d = dict(titolo=sc.get('titolo', 'Segnalazioni in fila'), giorno=a.date, giorno_scritto=giorno, scenario=sc, preparazione=prep, macchina=macchina,
                 motore='veloce', profilo_stazioni=a.station_profile, stati=stati)
        (a.out / 'sequenza.json').write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding='utf-8')
        (a.out / 'scheda.html').write_text(M.pagina(pagina | dict(sequenza=d | dict(stati=[s | m for s, m in zip(stati, mappe)]))), encoding='utf-8')

    for e, t in zip(eventi, ore):
        orologio = time.time()
        dopo = lambda: round(time.time() - orologio, 1)
        riaperte = []
        if 'chiude' in e:
            aperti[e['chiude']] = casi[e['chiude']]
            testo = f"chiude {casi[e['chiude']]['nome']}"
        else:
            if e['riapre'] not in aperti:
                raise SystemExit(f"ERRORE: alle {e['ora']} riapre {e['riapre']}, che non è aperto")
            chiuso = aperti.pop(e['riapre'])
            riaperte, testo = [disegno(net, chiuso)], f"riapre {chiuso['nome']}"
        parts = list(aperti.values())
        if not parts:
            s = regolare(net, t, giorno, testo, 'Tutto riaperto')
            s['geo']['riaperte'], s['delta'], prec = riaperte, -prec, 0
            stati.append(s)
            mappe.append(dict(prima=prima[t]))
            scrivi()
            continue
        caso = insieme(parts)
        hits = net.hits_of(ready(caso))
        per_linea = Counter(net.lines[k] for k in hits)
        s = dict(regolare=False, partenza=t, evento=dict(ora=e['ora'], testo=testo, tipo='chiude' if 'chiude' in e else 'riapre'), titolo=f"{e['ora']} · {testo}",
                 sotto=('In corso: ' + '; '.join(f"{p['nome']} (dalle {ora(p['inizio'])}, ipotizzato fino alle {ora(p['fine'])})" for p in parts)
                        + f" · per chi parte alle {e['ora']} · orari di {giorno}"),
                 giorno_scritto=giorno, macchina=macchina, preparazione=prep, finita=True,
                 attivi=[dict(id=p['id'], nome=p['nome'], tipo_scritto=TIPI.get(p['tipo'], p['tipo']), dalle=p['inizio'], fino=p['fine']) for p in parts],
                 guasto=dict(id=caso['id'], nome=caso['nome'], tipo=caso['tipo'], tipo_scritto=TIPI.get(caso['tipo'], caso['tipo']), inizio=t, corse=len(hits),
                             parti=[dict(tipo=p['tipo'], tipo_scritto=TIPI.get(p['tipo'], p['tipo']), nome=p['nome'], fermate=len(p['fermate'])) for p in parts],
                             linee=[(nome_linea(net, l), k) for l, k in per_linea.most_common()]),
                 geo=dict(parti=[disegno(net, p, nuovo=p['id'] == e.get('chiude')) for p in parts], riaperte=riaperte),
                 orologi=[dict(passo='che cosa è fermo', pronto_dopo_s=dopo())])
        # il quadro della città, a tappe
        row, _ = net.effect(ready(caso), t, first=True, workers=a.workers)
        last = net.last
        if row['anticipi']:
            raise SystemExit(f"ERRORE: alle {e['ora']} con i guasti {row['anticipi']} collegamenti arrivano prima")
        s['quadro'] = row
        for q, passo in ((50, 'metà dei viaggi danneggiati'), (90, 'il 90%'), (100, 'tutto il quadro della città')):
            if row['tappe'].get(f'danneggiate_{q}'):
                s['orologi'].append(dict(passo=passo, pronto_dopo_s=round(row['tappe'][f'danneggiate_{q}']['secondi'], 1), zone=row['tappe'][f'danneggiate_{q}']['zone']))
        s['orologi'][-1]['pronto_dopo_s'] = max(s['orologi'][-1]['pronto_dopo_s'], row['secondi'])
        harm_zone = last['harm'].sum(1)
        pronta = np.zeros(net.Z)
        pronta[last['todo']] = last['clock']
        s['danni_da'], s['pronta_s'] = [int(v) for v in harm_zone], [round(float(v), 2) for v in pronta]
        s['linee_usate'] = [(nome_linea(net, l), k) for l, k in row['linee_usate']]
        s['delta'], prec = row['danneggiate'] - prec, row['danneggiate']
        mappe.append(dict(prima=prima[t], dopo=M.impacchetta(M.minuti(last['A'], t))))
        # cosa dire: il percorso nuovo dei collegamenti principali
        s['flussi'] = cosa_dire(net, caso, last, t, a.flussi, zona)
        s['flussi_pronti_dopo_s'] = dopo()
        s['orologi'].append(dict(passo='cosa dire ai viaggiatori', pronto_dopo_s=dopo()))
        # ognuno da solo, per vedere quanto pesa averli insieme
        if len(parts) > 1:
            s['soli'] = []
            for p in parts:
                r1, _ = net.effect(ready(p), t, workers=a.workers)
                s['soli'].append(dict(nome=p['nome'], danneggiate=r1['danneggiate'], minuti_medi=r1['minuti_medi'], isolate=r1['isolate']))
            s['soli_pronti_dopo_s'] = dopo()
            s['orologi'].append(dict(passo='ogni guasto da solo', pronto_dopo_s=dopo()))
        s['secondi_totali'], s['stato'] = dopo(), f"risposta completa dopo {dopo()} s"
        stati.append(s)
        scrivi()
    print(json.dumps(dict(titolo=sc.get('titolo'), preparazione=prep,
                          stati=[dict(ora=s['evento']['ora'], evento=s['evento']['testo'], danneggiate=s['quadro']['danneggiate'], minuti_medi=s['quadro'].get('minuti_medi'),
                                      isolate=s['quadro']['isolate'], orologi=[(o['passo'], o['pronto_dopo_s']) for o in s['orologi']],
                                      soli=[(x['nome'], x['danneggiate']) for x in s.get('soli', [])]) for s in stati]), ensure_ascii=False))


if __name__ == '__main__':
    main()
