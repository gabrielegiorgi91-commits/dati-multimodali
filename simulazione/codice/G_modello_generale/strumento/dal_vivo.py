#!/usr/bin/env python3
"""Lo strumento dal vivo: arriva un guasto, si calcola subito e si scrive la scheda di una pagina per chi decide.

    python dal_vivo.py --date 20261215 --hour 8 --minutes 120 --guasto "tratta|urban|metro|CAVOUR|COLOSSEO" --out CARTELLA
        [--guasto idA idB "linea|urban:MEA"]     più guasti insieme (id del catalogo; linea|<route id> = una linea intera ferma)
        [--cerca colosseo]                       elenca gli id dei guasti possibili che contengono quel nome, e basta
        [--scenari 60 180]                       altre durate del guasto, in minuti: la durata vera non si sa
        [--posti centrale]                       secondo livello: i posti sui mezzi (colonna di capienza/ipotesi_riempimento.csv)
        [--navette FILE --ripartizioni "Termini-Colosseo=8" "Cavour-Colosseo=4,Termini-Colosseo=4"]   bus sostitutivi da confrontare

Che cosa fa, nell'ordine, con l'orologio che parte quando il guasto è stato scritto:
  prima     (preparazione, fatta una volta al mattino) la rete del giorno, l'elenco dei guasti possibili, i viaggi senza guasti;
  livello 1 toglie dalla rete ciò che è fermo e ricalcola i viaggi colpiti, le zone con più viaggi colpiti per prime (Net.effect
            del modello generale, con il motore veloce); poi gli stessi conti per le altre durate; poi il percorso nuovo dei
            collegamenti principali;
  livello 2 (facoltativo) i posti sui mezzi e le navette, con capienza/prova_capienza.py: un programma a parte per ogni prova.
La pagina (scheda.html: la mappa della rete con il guasto e i numeri accanto, fatta con mappa.py e mappa_modello.html) e i suoi
numeri (scheda.json) si riscrivono a ogni passo: chi la guarda vede arrivare i blocchi. scheda_testo.html è la scheda senza mappa.

I numeri sono quelli del modello generale: collegamenti fra zone, non persone; orari, non il giorno reale; durata data.
Le persone compaiono solo nel livello 2 e sono un'ipotesi dichiarata. Niente qui legge i flussi in tempo reale."""
from __future__ import annotations

import argparse
import csv
import html
import json
import os
import re
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

import numpy as np

QUI = Path(__file__).resolve().parent
sys.path[:0] = [str(QUI.parent / 'src'), str(QUI.parent / 'motore_veloce')]
import generale as G  # noqa: E402
import veloce as V  # noqa: E402
from catalogo import catalogue, line_case, ready  # noqa: E402
from generale_veloce import NetVeloce  # noqa: E402
from rete_base import matrix  # noqa: E402
sys.path.insert(0, str(QUI))
import mappa as M  # noqa: E402

MODI = dict(bus='bus', tram='tram', metro='metro', rail='treno')
METRO = dict(MEA='metro A', MEB='metro B', MEB1='metro B1', MEC='metro C')
TIPI = dict(stazione='stazione chiusa', tratta='tratta interrotta', strada='strada chiusa', corsa='corsa soppressa', fermata='fermata non servita',
            salto='fermata saltata da una corsa', linea='linea ferma', insieme='più guasti insieme')


def ora(s):
    """L'ora scritta, al minuto più vicino (8:06:54 -> 8:07), come i minuti dei viaggi."""
    m = (int(s) + 30) // 60
    return f'{m // 60}:{m % 60:02}'


def num(x, dec=0):
    """Numero scritto all'italiana."""
    if x is None:
        return 'n.d.'
    s = f'{x:,.{dec}f}'
    return s.replace(',', ' ').replace('.', ',').replace(' ', '.')


def nome_linea(net, line):
    """Come la chiama un viaggiatore."""
    feed, _, code = line.partition(':')
    if feed == 'trenitalia':
        return 'treno ' + code.title()
    if code in METRO:
        return METRO[code]
    name = str(net.names.get(line, code))
    return {'ROMALIDO': 'Roma-Lido', 'ROMANORD': 'Roma-Nord'}.get(name, name)


def nome_csv(x):
    """Il nome di una linea come lo scrive prova_capienza.py in linee.csv, per chi legge."""
    if x.startswith('trenitalia:'):
        return 'treno ' + x.split(':', 1)[1].title()
    return METRO.get(x, {'ROMALIDO': 'Roma-Lido', 'ROMANORD': 'Roma-Nord'}.get(x, x))


def bello(name):
    """Il nome di una fermata senza le sigle fra parentesi: 'TERMINI (MA-MB-FS)' -> 'Termini'."""
    return re.sub(r'\s*\([^)]*\)', '', name).strip().title()


def nomi_zone(net):
    """Il nome di ogni zona per chi legge: la stazione di metro o treno con più passaggi, se la zona ne ha una; altrimenti la fermata principale."""
    calls = Counter(c.stop for t in net.trips if t.mode in ('metro', 'rail') for c in t.stops)
    out = []
    for z in net.zones:
        st = [s for s in z['stops'] if calls[s]]
        out.append(bello(net.base.stops[max(st, key=lambda s: (calls[s], s))]['name'] if st else z['name']))
    return out


def crea_caso(ids, cataloghi, net, t, minuti):
    """Il guasto da una lista di id: uno solo, oppure più insieme (come catalogo.py --together e --lines)."""
    t1 = t + int(minuti * 60)
    by = {c['id']: c for c in cataloghi[minuti]}
    parts = []
    for i in ids:
        if i.startswith('linea|'):
            parts.append(line_case(net, i.split('|', 1)[1], t, t1))
        elif i in by:
            parts.append(by[i])
        else:
            raise KeyError(i)
    if len(parts) == 1:
        return parts[0]
    return dict(id='insieme|' + '++'.join(ids), tipo='insieme', nome=' + '.join(c['nome'] for c in parts), inizio=t, fine=t1,
                fermate=sorted({s for c in parts for s in c['fermate']}), lat=round(float(np.mean([c['lat'] for c in parts])), 5),
                lon=round(float(np.mean([c['lon'] for c in parts])), 5), parti=parts)


def percorso(net, lab, j, t):
    """Il percorso verso la zona j: i passi in parole, le linee usate, i tratti da disegnare (tipo di mezzo e punti in metri)."""
    zl, P, R = lab
    S, steps, lines, now, draw, pos = net.base.stops, [], [], t, [], None

    def punto(s):
        x, y = G.xy(S[s]['lat'], S[s]['lon'])
        return [int(round(x)), int(round(y))]
    for kind, stop, when, a, b, c in V.legs(P, int(zl[j])):
        if kind == V.RIDE:
            tr = R.network.trips[a]
            x, y = tr.stops[b], tr.stops[c]
            name = nome_linea(net, G.line(tr, S))
            lines.append(name)
            label = name if name.startswith(('metro', 'treno')) else f'{MODI.get(tr.mode, tr.mode)} {name}'
            steps.append(f"{label} da {bello(S[x.stop]['name'])} ({ora(x.dep)}) a {bello(S[y.stop]['name'])} ({ora(y.arr)})")
            draw.append(dict(t=M.tipo(tr), p=[v for k in tr.stops[b:c + 1] for v in punto(k.stop)]))
            pos = punto(y.stop)
        else:
            m = max(1, round((when - now) / 60))
            if steps and steps[-1].startswith('a piedi'):          # due tratti a piedi di seguito: uno solo
                m += int(steps.pop().split()[2])
            steps.append(f"a piedi {m} min fino a {bello(S[R.ids[stop]]['name'])}")
            if pos:
                draw.append(dict(t='piedi', p=pos + punto(R.ids[stop])))
            pos = punto(R.ids[stop])
        now = when
    return steps, lines, draw


def flussi(net, last, quanti):
    """I collegamenti danneggiati fra le zone con più passaggi di mezzi (non c'è domanda osservata): al più due per zona."""
    calls = np.array([z['calls'] for z in net.zones], float)
    w = np.where(last['harm'], np.outer(calls, calls), 0)
    out, per_o, per_d = [], Counter(), Counter()
    for p in np.argsort(-w, axis=None, kind='stable'):
        i, j = divmod(int(p), net.Z)
        if w[i, j] <= 0 or len(out) >= quanti:
            break
        if per_o[i] >= 2 or per_d[j] >= 2 or (j, i) in out:
            continue
        out.append((i, j))
        per_o[i] += 1
        per_d[j] += 1
    return out


def secondo_livello(a, caso, radice_out, nome, allocazione, orologio):
    """Una prova con i posti (e le navette) con prova_capienza.py, come programma a parte. Torna i numeri che servono alla scheda."""
    out = radice_out / 'posti' / nome
    out.mkdir(parents=True, exist_ok=True)
    c = [sys.executable, '-X', 'utf8', str(QUI.parent / 'capienza' / 'prova_capienza.py'), '--date', a.date, '--case', caso['id'], '--hour', a.hour, '--minutes', a.minutes,
         '--step', a.passo, '--prova', a.posti, '--engine', 'veloce', '--workers', a.workers, '--out', out]
    if allocazione:
        c += ['--shuttles', Path(a.navette).resolve(), '--allocation', allocazione]
    if a.prova_campione < 1 or a.prova_partenze:
        c += ['--sample', a.prova_campione, '--departures', a.prova_partenze]
    t0 = time.time()
    with open(out / 'log.txt', 'w', encoding='utf-8') as log:
        rc = subprocess.run([str(x) for x in c], stdout=log, stderr=subprocess.STDOUT).returncode
    if rc or not (out / 'riepilogo.json').exists():
        return dict(nome=nome, errore=f'prova_capienza.py è uscito con codice {rc}: vedi posti/{nome}/log.txt', pronto_dopo_s=round(time.time() - orologio, 1))
    r = json.loads((out / 'riepilogo.json').read_text(encoding='utf-8'))
    linee = list(csv.DictReader(open(out / 'linee.csv', encoding='utf-8')))
    f = lambda x: float(x or 0)
    return dict(nome=nome, bus=allocazione, persone=r['persone'], persone_oltre_5_minuti=r['persone_oltre_5_minuti'], persone_isolate=r['persone_isolate'],
                persone_rimandate=r['persone_rimandate'], minuti_medi=r['minuti_medi'], minuti_persona=r['minuti_persona_con_chi_non_arriva_a_3_ore'],
                tratti_pieni=r['tratti_pieni'], corse_con_tratti_pieni=r['corse_con_tratti_pieni'], ipotesi=r.get('ipotesi'), partenze=len(r.get('partenze', [])),
                navette=r.get('navette_carico'),
                linee_piene=[dict(linea=nome_csv(x['linea']), rimandati=f(x['rimandati']), corse_piene=int(f(x['corse_piene'])), saliti=f(x['saliti_su_tratti_nuovi']))
                             for x in sorted(linee, key=lambda x: -f(x['rimandati'])) if f(x['rimandati']) > 0][:6],
                linee_cariche=[dict(linea=nome_csv(x['linea']), saliti=f(x['saliti_su_tratti_nuovi'])) for x in sorted(linee, key=lambda x: -f(x['saliti_su_tratti_nuovi']))[:6]],
                secondi_rete=r.get('secondi_rete'), secondi_base=r.get('secondi_base'), secondi_calcolo=r.get('secondi_totali'),
                secondi=round(time.time() - t0, 1), pronto_dopo_s=round(time.time() - orologio, 1))


# ------------------------------------------------------------------ la scheda
CSS = """
:root{--ink:#1b1f24;--muted:#5b6570;--line:#d9dee4;--bg:#f6f7f9;--card:#fff;--accent:#0b5cad;--warn:#a23b00;--ok:#1d6b3a}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.45 system-ui,"Segoe UI",Arial,sans-serif}
.page{max-width:1120px;margin:0 auto;padding:20px 22px 28px}
header{display:flex;justify-content:space-between;align-items:flex-end;gap:16px;flex-wrap:wrap;border-bottom:2px solid var(--ink);padding-bottom:10px}
h1{font-size:23px;margin:0 0 2px}h2{font-size:15px;margin:0 0 8px;letter-spacing:.02em;text-transform:uppercase}
.sub{color:var(--muted)}.stato{font-weight:600;padding:4px 10px;border-radius:999px;background:#e6eef8;color:var(--accent);white-space:nowrap}
.stato.fine{background:#e4f2e9;color:var(--ok)}
.grid{display:grid;grid-template-columns:repeat(6,1fr);gap:12px;margin-top:14px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:13px 15px}
.c2{grid-column:span 2}.c3{grid-column:span 3}.c4{grid-column:span 4}.c6{grid-column:span 6}
@media(max-width:820px){.c2,.c3,.c4{grid-column:span 6}}
.big{font-size:27px;font-weight:650;line-height:1.1}.kpis{display:flex;gap:18px;flex-wrap:wrap;margin-bottom:8px}.kpi small{display:block;color:var(--muted)}
table{border-collapse:collapse;width:100%}th,td{text-align:left;padding:4px 8px 4px 0;border-bottom:1px solid var(--line);vertical-align:top}
th{font-weight:600;color:var(--muted);font-size:12px}td.n,th.n{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
ul{margin:4px 0 0;padding-left:18px}li{margin:2px 0}
.tag{display:inline-block;font-size:11px;text-transform:none;letter-spacing:0;font-weight:400;padding:1px 7px;border-radius:999px;border:1px solid var(--line);color:var(--muted);margin-left:6px;vertical-align:middle;white-space:nowrap}
.tag.ip{border-color:#e3b58f;color:var(--warn)}.tag.ca{border-color:#a9c9ea;color:var(--accent)}
.attesa{color:var(--muted);font-style:italic}.nota{color:var(--muted);font-size:12.5px;margin-top:8px}
.orologi{display:flex;gap:0;flex-wrap:wrap;margin-top:6px}.orologi div{padding:6px 14px 6px 0;margin-right:14px;border-right:1px solid var(--line)}
.orologi div:last-child{border-right:0}.orologi b{display:block;font-size:17px;font-variant-numeric:tabular-nums}
.flusso{margin:0 0 9px}.flusso b{font-weight:600}.prima{color:var(--muted)}
@media print{body{background:#fff}.page{padding:0}.card{break-inside:avoid}}
"""


def tag(testo, classe=''):
    return f'<span class="tag {classe}">{html.escape(testo)}</span>'


def durata(s):
    s = float(s)
    return f'{num(s, 1)} s' if s < 60 else f'{int(s // 60)} min {int(s % 60):02} s'


def curva(punti):
    """Quota dei viaggi danneggiati che ha già la risposta, secondo per secondo (linea in SVG)."""
    if len(punti) < 2:
        return ''
    W, H, L, B = 330, 120, 34, 22
    xmax = max(p[0] for p in punti) or 1
    px = lambda s: L + (W - L - 8) * s / xmax
    py = lambda q: 8 + (H - B - 8) * (1 - q)
    d = ' '.join(f'{px(s):.1f},{py(q):.1f}' for s, q in [(0, 0), *punti])
    ticks = ''.join(f'<line x1="{L}" x2="{W - 8}" y1="{py(q):.1f}" y2="{py(q):.1f}" stroke="#e3e7ec"/><text x="{L - 5}" y="{py(q) + 4:.1f}" text-anchor="end" font-size="10" fill="#5b6570">{int(q * 100)}%</text>'
                    for q in (0, .5, 1))
    return (f'<svg viewBox="0 0 {W} {H}" width="100%" role="img" aria-label="Quota dei viaggi danneggiati con la risposta, nel tempo">{ticks}'
            f'<polyline points="{d}" fill="none" stroke="#0b5cad" stroke-width="2"/>'
            f'<text x="{L}" y="{H - 5}" font-size="10" fill="#5b6570">0 s</text><text x="{W - 8}" y="{H - 5}" text-anchor="end" font-size="10" fill="#5b6570">{num(xmax, 1)} s</text></svg>')


def scheda(d):
    e = html.escape
    g, r = d['guasto'], d.get('quadro')
    out = [f'<!doctype html><html lang="it"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">',
           '' if d['finita'] else '<meta http-equiv="refresh" content="5">',
           f"<title>Scheda del guasto: {e(g['nome'])}</title><style>{CSS}</style></head><body><div class=\"page\">",
           f"<header><div><h1>{e(g['nome'])}</h1><div class=\"sub\">{e(TIPI.get(g['tipo'], g['tipo']))} · orari di {e(d['giorno_scritto'])} · dalle {ora(g['inizio'])} "
           f"per {num(d['minuti'])} minuti (durata ipotizzata) · chi parte alle {ora(d['partenza'])}</div></div>"
           f"<div class=\"stato {'fine' if d['finita'] else ''}\">{e(d['stato'])}</div></header>"]
    # orologi
    o = ''.join(f"<div><b>{durata(x['pronto_dopo_s'])}</b>{e(x['passo'])}</div>" for x in d['orologi'])
    p = d['preparazione']
    out.append(f'<div class="grid"><section class="card c6"><h2>Gli orologi {tag("misurati in questo calcolo", "ca")}</h2><div class="orologi">{o}</div>'
               f"<div class=\"nota\">Il tempo parte quando il guasto è stato scritto. Prima del guasto, una volta al mattino: rete del giorno {durata(p['rete_s'])}, "
               f"elenco dei guasti possibili {durata(p['catalogo_s'])}, viaggi senza guasti da tutte le {num(d['zone'])} zone {durata(p['base_s'])}. "
               f"Macchina: {e(d['macchina'])}.</div></section>")
    # 1 cosa è fermo
    parti = ''.join(f"<li>{e(TIPI.get(x['tipo'], x['tipo']))}: <b>{e(x['nome'])}</b> ({num(x['fermate'])} fermate)</li>" for x in g['parti'])
    linee = ', '.join(f"{e(n)} ({num(k)} corse)" for n, k in g['linee'][:8]) or 'nessuna'
    out.append(f'<section class="card c2"><h2>1 · Cosa è fermo {tag("dato in ingresso")}</h2><ul>{parti}</ul>'
               f"<p>Corse toccate nella finestra: <b>{num(g['corse'])}</b>.<br>Linee: {linee}.</p></section>")
    # 2 quanto è grave
    if r:
        q = f"""<div class="kpis"><div class="kpi"><span class="big">{num(r['danneggiate'])}</span><small>collegamenti fra zone danneggiati<br>({num(100 * r['danneggiate'] / r['coppie'], 1)}% di {num(r['coppie'])})</small></div>
<div class="kpi"><span class="big">{num(r['minuti_medi'], 1)} min</span><small>ritardo medio di chi è colpito<br>(mediana {num(r['minuti_mediana'], 1)}, uno su dieci oltre {num(r['minuti_p90'], 1)})</small></div>
<div class="kpi"><span class="big">{num(r['isolate'])}</span><small>collegamenti che non arrivano<br>entro 3 ore</small></div></div>"""
        sc = ''.join(f"<tr><td>{num(x['minuti'])} min{' (questa scheda)' if x['minuti'] == d['minuti'] else ''}</td><td class=n>{num(x['danneggiate'])}</td><td class=n>{num(x['minuti_medi'], 1)}</td>"
                     f"<td class=n>{num(x['isolate'])}</td><td class=n>{durata(x['pronto_dopo_s'])}</td></tr>" if 'danneggiate' in x else
                     f"<tr><td>{num(x['minuti'])} min</td><td colspan=4 class=attesa>{e(x.get('nota', 'in calcolo'))}</td></tr>" for x in d['scenari'])
        zone = ', '.join(f"{e(n)} ({num(k)})" for n, k in d['zone_colpite'])
        out.append(f'<section class="card c4"><h2>2 · Quanto è grave {tag("calcolato sugli orari", "ca")}</h2>{q}'
                   f'<table><tr><th>Se il guasto dura</th><th class=n>danneggiati</th><th class=n>ritardo medio, min</th><th class=n>non arrivano</th><th class=n>risposta dopo</th></tr>{sc}</table>'
                   f"<p>Zone di partenza più danneggiate (collegamenti): {zone}.</p>"
                   f'<div class="nota">Danneggiato = oltre 5 minuti in più, oppure non arriva più. Sono collegamenti fra zone di 1 km, uno per ogni coppia: non sono persone.</div></section>')
    else:
        out.append('<section class="card c4"><h2>2 · Quanto è grave</h2><p class="attesa">in calcolo…</p></section>')
    # 3 dove va la gente
    if r:
        us = ''.join(f"<tr><td>{e(n)}</td><td class=n>{num(k)}</td></tr>" for n, k in d['linee_usate'][:8])
        pe = ', '.join(f"{e(n)} ({num(k)})" for n, k in d['linee_perse'][:4])
        posti = d.get('posti')
        if posti and 'errore' not in posti:
            pieni = ', '.join(f"{e(x['linea'])} ({num(x['corse_piene'])} corse piene, {num(x['rimandati'])} persone rimandate)" for x in posti['linee_piene']) or 'nessuna linea lascia a terra qualcuno'
            ci = (f"<p><b>Ci stanno?</b> {tag('ipotesi sulle persone', 'ip')}<br>Con {num(posti['persone'])} persone sui treni tagliati, {num(posti['persone_rimandate'])} "
                  f"trovano un mezzo pieno e aspettano il successivo o cambiano strada ({num(posti['tratti_pieni'])} tratti pieni su {num(posti['corse_con_tratti_pieni'])} corse). "
                  f"Linee che non ce la fanno: {pieni}.<br><span class=sub>Risposta dopo {durata(posti['pronto_dopo_s'])}.</span></p>")
        elif posti:
            ci = f"<p class=attesa>Posti: {e(posti['errore'])}</p>"
        else:
            ci = f"<p class=attesa>{e(d.get('posti_nota', 'Posti sui mezzi: in calcolo…'))}</p>"
        out.append(f'<section class="card c3"><h2>3 · Dove va la gente {tag("calcolato sugli orari", "ca")}</h2>'
                   f'<table><tr><th>Linee prese al posto di quelle ferme</th><th class=n>collegamenti</th></tr>{us}</table>'
                   f"<p>Linee che non servono più quei viaggi: {pe}. A piedi fino in fondo: {num(r['a_piedi'])} collegamenti.</p>{ci}</section>")
    else:
        out.append('<section class="card c3"><h2>3 · Dove va la gente</h2><p class="attesa">in calcolo…</p></section>')
    # 4 cosa dire
    if d.get('flussi') is not None:
        fl = ''
        for x in d['flussi']:
            dopo = (f"ora {num(x['minuti_dopo'])} min: " + '; '.join(e(s) for s in x['passi'])) if x['minuti_dopo'] is not None else 'ora non arriva entro 3 ore'
            fl += (f"<p class=flusso><b>{e(x['da'])} → {e(x['a'])}</b><br><span class=prima>prima {num(x['minuti_prima'])} min con {e(', '.join(x['linee_prima']) or 'solo a piedi')}</span><br>{dopo}</p>")
        out.append(f'<section class="card c3"><h2>4 · Cosa dire ai viaggiatori {tag("calcolato sugli orari", "ca")}</h2>{fl}'
                   f'<div class="nota">Collegamenti danneggiati fra le zone con più passaggi di mezzi: non abbiamo dati di domanda. Percorso più veloce con il guasto per chi parte alle {ora(d["partenza"])}; '
                   f'risposta dopo {durata(d["flussi_pronti_dopo_s"])}. Un viaggio qualsiasi si chiede allo stesso modo in meno di un secondo.</div></section>')
    else:
        out.append('<section class="card c3"><h2>4 · Cosa dire ai viaggiatori</h2><p class="attesa">in calcolo…</p></section>')
    # 5 cosa fare
    if r:
        rinf = ', '.join(e(n) for n, _ in d['linee_usate'][:4])
        nav = ''
        posti = d.get('posti')
        if d.get('navette'):
            base = posti['minuti_persona'] if posti and 'errore' not in posti else None
            rows = ''
            if base:
                rows += f"<tr><td>nessuna navetta</td><td class=n>{num(posti['persone_oltre_5_minuti'])}</td><td class=n>{num(base)}</td><td class=n>—</td><td class=n>{durata(posti['pronto_dopo_s'])}</td></tr>"
            for x in d['navette']:
                if 'errore' in x:
                    rows += f"<tr><td>{e(x['nome'])}</td><td colspan=4 class=attesa>{e(x['errore'])}</td></tr>"
                elif 'minuti_persona' in x:
                    diff = f"{num(100 * (x['minuti_persona'] / base - 1), 1)}%" if base else 'n.d.'
                    rows += (f"<tr><td>{e(x['bus'].replace('=', ': ').replace(',', ', '))} bus</td><td class=n>{num(x['persone_oltre_5_minuti'])}</td><td class=n>{num(x['minuti_persona'])}</td>"
                             f"<td class=n>{diff}</td><td class=n>{durata(x['pronto_dopo_s'])}</td></tr>")
                else:
                    rows += f"<tr><td>{e(x['bus'].replace('=', ': ').replace(',', ', '))} bus</td><td colspan=4 class=attesa>in calcolo…</td></tr>"
            nav = (f'<p><b>Dove mettere i bus sostitutivi</b> {tag("ipotesi su persone e posti", "ip")}</p><table><tr><th>Ripartizione</th><th class=n>persone oltre 5 min</th>'
                   f'<th class=n>minuti persi in tutto</th><th class=n>rispetto a nessuna navetta</th><th class=n>risposta dopo</th></tr>{rows}</table>'
                   f"<div class=\"nota\">{e(d.get('navette_nota', ''))}</div>")
        elif d.get('navette_nota'):
            nav = f"<p class=attesa>{e(d['navette_nota'])}</p>"
        out.append(f'<section class="card c4"><h2>5 · Cosa fare</h2><p><b>Dove rinforzare</b> {tag("calcolato sugli orari", "ca")}<br>Le linee che assorbono più collegamenti: {rinf}.</p>{nav}</section>')
    else:
        out.append('<section class="card c4"><h2>5 · Cosa fare</h2><p class="attesa">in calcolo…</p></section>')
    # curva e limiti
    out.append(f'<section class="card c2"><h2>La risposta nel tempo</h2>{curva(d.get("curva", []))}'
               f'<div class="nota">Quota dei collegamenti danneggiati che ha già la risposta: le zone con più viaggi colpiti si ricalcolano per prime.</div></section>')
    out.append('<section class="card c6"><h2>Che cosa questa scheda non sa</h2><ul>'
               '<li><b>Le persone.</b> I blocchi 1–4 contano collegamenti fra zone, tutti con lo stesso peso. Le persone del blocco 5 e del «ci stanno?» sono un\'ipotesi dichiarata sul riempimento dei mezzi.</li>'
               '<li><b>Il giorno reale.</b> I mezzi sono in orario: ritardi, traffico e folla che rallenta le altre linee non ci sono. Nessun flusso in tempo reale è collegato.</li>'
               '<li><b>La durata.</b> È data: per questo la tabella del blocco 2 mostra più durate.</li>'
               '<li><b>Il comportamento.</b> Tutti sanno del guasto e prendono l\'alternativa più veloce.</li></ul></section>')
    out.append('</div></div></body></html>')
    return '\n'.join(out)


# ------------------------------------------------------------------ il calcolo
def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--date', required=True)
    ap.add_argument('--hour', type=float, default=8)
    ap.add_argument('--minutes', type=int, default=120)
    ap.add_argument('--guasto', nargs='+', default=[], help='id dei guasti (più di uno: insieme); linea|<route id> = linea intera')
    ap.add_argument('--cerca', help='elenca gli id dei guasti possibili con questo testo nel nome')
    ap.add_argument('--scenari', type=int, nargs='*', default=[60, 180], help='altre durate in minuti')
    ap.add_argument('--flussi', type=int, default=5, help='quanti collegamenti principali descrivere')
    ap.add_argument('--posti', default='', help='colonna di ipotesi_riempimento.csv per il secondo livello; vuoto = niente posti')
    ap.add_argument('--navette', help='file dei percorsi delle navette (come capienza/navette_cavour_colosseo.json)')
    ap.add_argument('--ripartizioni', nargs='*', default=[], help='"Percorso=4,Altro=4" ...: una prova per ognuna')
    ap.add_argument('--passo', type=int, default=10, help='minuti fra le partenze nel secondo livello')
    ap.add_argument('--prova-campione', type=float, default=1.0, help='solo per provare il programma: quota delle zone nel secondo livello')
    ap.add_argument('--prova-partenze', type=int, default=0, help='solo per provare il programma: prime partenze nel secondo livello')
    ap.add_argument('--radius', type=int, default=400)
    ap.add_argument('--rail-change', type=int, default=300)
    ap.add_argument('--station-profile', choices=('veloce', 'centrale', 'lento'), default='centrale')
    ap.add_argument('--workers', type=int, default=os.cpu_count())
    ap.add_argument('--out', type=Path, required=True)
    a = ap.parse_args(argv)
    if not a.guasto and not a.cerca:
        ap.error('serve --guasto oppure --cerca')
    if a.ripartizioni and not (a.navette and a.posti):
        ap.error('--ripartizioni vuole --navette e --posti')
    a.out.mkdir(parents=True, exist_ok=True)
    t = int(a.hour * 3600)
    durate = sorted({a.minutes, *a.scenari})

    # ---- prima del guasto
    c = time.time()
    net = NetVeloce.load(a.date, radius=a.radius, rail_change=a.rail_change, profile=a.station_profile)
    prep = dict(rete_s=round(time.time() - c, 1))
    c = time.time()
    cataloghi = {m: catalogue(net, t, t + m * 60) for m in durate}
    prep['catalogo_s'] = round(time.time() - c, 1)
    if a.cerca:
        for x in cataloghi[a.minutes]:
            if a.cerca.lower() in x['nome'].lower() and x['tipo'] in ('stazione', 'tratta', 'strada'):
                print(x['id'], '|', x['nome'])
        return
    c = time.time()
    B = net.set_before(t, matrix(net, t, a.workers))
    prep['base_s'] = round(time.time() - c, 1)
    c = time.time()
    pagina = dict(rete=M.dati_rete(net), partenza=t, prima=M.impacchetta(M.minuti(B['arr'], t)), orizzonte=G.HORIZON // 60)
    prep['mappa_s'] = round(time.time() - c, 1)

    # ---- arriva il guasto
    orologio = time.time()
    dopo = lambda: round(time.time() - orologio, 1)
    caso = crea_caso(a.guasto, cataloghi, net, t, a.minutes)
    giorni = ('lunedì', 'martedì', 'mercoledì', 'giovedì', 'venerdì', 'sabato', 'domenica')
    import datetime
    g = datetime.date(int(a.date[:4]), int(a.date[4:6]), int(a.date[6:]))
    forks = 'fork' in __import__('multiprocessing').get_all_start_methods()
    d = dict(giorno=a.date, giorno_scritto=f'{giorni[g.weekday()]} {g.day}/{g.month}/{g.year}', partenza=t, minuti=a.minutes, zone=net.Z, preparazione=prep,
             macchina=f"{os.cpu_count()} processori, {a.workers if forks else 1} processi usati", finita=False, stato='livello 1 in calcolo', orologi=[],
             scenari=[dict(minuti=m) for m in durate], motore='veloce', profilo_stazioni=a.station_profile)
    hits = net.hits_of(ready(caso))
    per_linea = Counter(net.lines[k] for k in hits)
    pagina['giorno'] = d['giorno_scritto']
    d['guasto'] = dict(id=caso['id'], nome=caso['nome'], tipo=caso['tipo'], tipo_scritto=TIPI.get(caso['tipo'], caso['tipo']), inizio=caso['inizio'], fine=caso['fine'],
                       corse=len(hits),
                       parti=[dict(tipo=p['tipo'], tipo_scritto=TIPI.get(p['tipo'], p['tipo']), nome=p['nome'], fermate=len(p['fermate'])) for p in caso.get('parti', [caso])],
                       linee=[(nome_linea(net, l), k) for l, k in per_linea.most_common()])
    if a.posti and caso['tipo'] == 'insieme':
        d['posti_nota'] = d['navette_nota'] = 'Posti e navette: il programma dei posti calcola un guasto alla volta, non più guasti insieme.'
    elif not a.posti:
        d['posti_nota'] = 'Posti sui mezzi: non chiesti in questo calcolo.'

    # che cosa è chiuso, da disegnare: le fermate del guasto e i tratti fra due di loro lungo le corse toccate
    S, chiuse, seg = net.base.stops, set(caso['fermate']), set()
    punto = lambda s: tuple(int(round(v)) for v in G.xy(S[s]['lat'], S[s]['lon']))
    for k in hits:
        for x, y in zip(net.trips[k].stops, net.trips[k].stops[1:]):
            if x.stop in chiuse and y.stop in chiuse and punto(x.stop) != punto(y.stop):
                seg.add(tuple(sorted((punto(x.stop), punto(y.stop)))))
    nomi = {}
    for s in sorted(chiuse):
        if s in S:
            nomi.setdefault(bello(S[s]['name']), punto(s))
    d['geo'] = dict(segmenti=[v for x, y in sorted(seg) for v in (*x, *y)], fermate=[[x, y, n] for n, (x, y) in sorted(nomi.items())])
    mappe = {}                      # le tabelle grosse della pagina: non vanno in scheda.json

    def scrivi():
        (a.out / 'scheda.json').write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding='utf-8')
        (a.out / 'scheda_testo.html').write_text(scheda(d), encoding='utf-8')
        (a.out / 'scheda.html').write_text(M.pagina(pagina | dict(scheda=d | mappe)), encoding='utf-8')

    d['orologi'].append(dict(passo='che cosa è fermo', pronto_dopo_s=dopo()))
    scrivi()

    # ---- livello 1: il quadro della città, a tappe
    row, zones = net.effect(ready(caso), t, first=True, workers=a.workers)
    last = net.last
    if row['anticipi']:
        raise SystemExit(f"ERRORE: con il guasto {row['anticipi']} collegamenti arrivano prima")
    d['quadro'] = row
    tp = row['tappe']
    for q, testo in ((50, 'metà dei viaggi danneggiati'), (90, 'il 90%'), (100, 'tutto il quadro della città')):
        if tp.get(f'danneggiate_{q}'):
            d['orologi'].append(dict(passo=testo, pronto_dopo_s=round(tp[f'danneggiate_{q}']['secondi'], 1), zone=tp[f'danneggiate_{q}']['zone']))
    d['orologi'][-1]['pronto_dopo_s'] = max(d['orologi'][-1]['pronto_dopo_s'], row['secondi'])
    harm_zone = last['harm'].sum(1)
    d['danni_da'] = [int(v) for v in harm_zone]
    pronta = np.zeros(net.Z)
    pronta[last['todo']] = last['clock']                   # dopo quanti secondi dal guasto la riga di ogni zona era pronta
    d['pronta_s'] = [round(float(v), 2) for v in pronta]
    mappe['dopo'] = M.impacchetta(M.minuti(last['A'], t))
    done = np.cumsum(harm_zone[last['todo']])
    if len(done) and done[-1]:
        idx = sorted({*np.linspace(0, len(done) - 1, 60).astype(int)})
        d['curva'] = [(round(last['clock'][k], 2), round(float(done[k] / done[-1]), 4)) for k in idx]
    zona = nomi_zone(net)
    d['zone_colpite'] = [(zona[i], int(harm_zone[i])) for i in np.argsort(-harm_zone, kind='stable')[:5] if harm_zone[i]]
    d['linee_usate'] = [(nome_linea(net, l), k) for l, k in row['linee_usate']]
    d['linee_perse'] = [(nome_linea(net, l), k) for l, k in row['linee_perse']]
    for x in d['scenari']:
        if x['minuti'] == a.minutes:
            x.update(danneggiate=row['danneggiate'], minuti_medi=row['minuti_medi'], isolate=row['isolate'], pronto_dopo_s=dopo())
    d['stato'] = 'livello 1: quadro pronto, altre durate e percorsi in calcolo'
    scrivi()

    # ---- cosa dire: il percorso nuovo dei collegamenti principali
    scelti = flussi(net, last, a.flussi)
    cut, _ = net.apply(ready(caso))
    long = G.router(cut, net.anchors, net.rail_change, horizon=G.AFTER)
    d['flussi'] = []
    for i in dict.fromkeys(i for i, _ in scelti):
        arr0, lab0 = net.search(net.router, i, t)
        arr1, lab1 = net.search(long, i, t)
        for j in [j for o, j in scelti if o == i]:
            _, linee0, disegno0 = percorso(net, lab0, j, t)
            passi, _, disegno1 = percorso(net, lab1, j, t) if arr1[j] >= 0 else ([], [], [])
            d['flussi'].append(dict(da=zona[i], a=zona[j], da_zona=int(i), a_zona=int(j), minuti_prima=round((int(arr0[j]) - t) / 60),
                                    linee_prima=list(dict.fromkeys(linee0)), minuti_dopo=round((int(arr1[j]) - t) / 60) if arr1[j] >= 0 else None, passi=passi,
                                    disegno_prima=disegno0, disegno_dopo=disegno1))
    d['flussi_pronti_dopo_s'] = dopo()
    d['orologi'].append(dict(passo='cosa dire ai viaggiatori', pronto_dopo_s=dopo()))
    scrivi()

    # ---- le altre durate
    for x in d['scenari']:
        if x['minuti'] == a.minutes:
            continue
        try:
            altro = crea_caso(a.guasto, cataloghi, net, t, x['minuti'])
        except (KeyError, ValueError):
            x['nota'] = 'questo guasto non è fra quelli possibili con questa durata'
            continue
        r2, _ = net.effect(ready(altro), t, first=True, workers=a.workers)
        x.update(danneggiate=r2['danneggiate'], minuti_medi=r2['minuti_medi'], isolate=r2['isolate'], secondi=r2['secondi'], pronto_dopo_s=dopo())
        scrivi()
    d['orologi'].append(dict(passo='le altre durate', pronto_dopo_s=dopo()))
    d['stato'] = 'livello 1 completo' + (', posti in calcolo' if a.posti and caso['tipo'] != 'insieme' else '')
    scrivi()

    # ---- livello 2: posti e navette
    if a.posti and caso['tipo'] != 'insieme':
        if a.ripartizioni:
            nv = json.loads(Path(a.navette).read_text(encoding='utf-8'))
            d['navette'] = [dict(nome=f'navette_{k + 1}', bus=r) for k, r in enumerate(a.ripartizioni)]
            d['navette_nota'] = (f"Bus da {nv.get('posti')} posti, in servizio {nv.get('inizio_min_dopo')} minuti dopo l'inizio del guasto, sosta al capolinea {nv.get('sosta_capolinea_min')} minuti. "
                                 f"Minuti persi in tutto = la stessa somma del modello, pesata con le persone; chi non arriva conta 3 ore. Partenze ogni {a.passo} minuti nella finestra. "
                                 "Ogni prova è un programma a parte che ricarica la rete: in un servizio sempre acceso quel tempo non ci sarebbe.")
        else:
            d['navette_nota'] = 'Navette: nessuna ripartizione chiesta in questo calcolo.'
        scrivi()
        d['posti'] = secondo_livello(a, caso, a.out, 'senza_navette', '', orologio)
        d['orologi'].append(dict(passo='i posti sui mezzi', pronto_dopo_s=dopo()))
        d['stato'] = 'posti pronti' + (', navette in calcolo' if a.ripartizioni else '')
        scrivi()
        for k, r in enumerate(a.ripartizioni):
            d['navette'][k] = secondo_livello(a, caso, a.out, f'navette_{k + 1}', r, orologio)
            d['navette'][k].setdefault('bus', r)
            scrivi()
        if a.ripartizioni:
            d['orologi'].append(dict(passo=f'{len(a.ripartizioni)} ripartizioni di navette', pronto_dopo_s=dopo()))
    d['finita'], d['stato'] = True, f'scheda completa dopo {durata(dopo())}'
    if a.prova_campione < 1 or a.prova_partenze:
        d['stato'] = 'PROVA DEL PROGRAMMA: posti e navette su una parte delle zone e delle partenze, numeri non validi'
    d['secondi_totali'] = dopo()
    scrivi()
    print(json.dumps(dict(guasto=caso['id'], preparazione=prep, orologi=d['orologi'], secondi_totali=d['secondi_totali']), ensure_ascii=False))


if __name__ == '__main__':
    main()
