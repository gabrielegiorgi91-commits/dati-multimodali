#!/usr/bin/env python3
"""La mappa della rete multimodale: tutte le linee per tipo di mezzo, i cambi a piedi, le zone e i tempi da ogni zona a tutte le altre.

    python mappa.py --date 20261215 --hour 8 --out CARTELLA      -> CARTELLA/mappa_rete.html (una pagina sola, senza niente da scaricare)
    python mappa.py --date 20261215 --rifai PAGINA.html ...       -> riscrive pagine già calcolate con il modello e i tracciati di adesso

Che cosa c'è dentro la pagina:
  linee     ogni tratto fra due fermate di seguito percorso da almeno una corsa del giorno, con quante corse lo percorrono
            (lo spessore), per tipo: metro, treni (Trenitalia e ferrovie Cotral), tram, bus di Roma, bus Cotral;
  tracce    il tracciato vero di ogni tratto (strada o binario), se tracciati.py lo ha costruito per quel giorno; altrimenti il
            tratto è un segmento dritto da fermata a fermata. Serve solo al disegno;
  cambi     i tratti a piedi che il motore può usare: dentro le stazioni e fra fermate vicine;
  zone      gli esagoni di 1 km del modello generale;
  tempi     i minuti del viaggio più veloce da ogni zona a ogni altra per chi parte all'ora data, senza guasti (entro 90 minuti).
dal_vivo.py usa le stesse funzioni e aggiunge il guasto: che cosa è chiuso, i tempi con il guasto, i numeri della scheda.
Le posizioni sono in metri da un punto fisso (generale.xy); i tempi sono un byte per coppia di zone (255 = non arriva)."""
from __future__ import annotations

import argparse
import base64
import gzip
import json
import math
import os
import re
import sys
import time
from collections import Counter
from pathlib import Path

import numpy as np

QUI = Path(__file__).resolve().parent
sys.path[:0] = [str(QUI.parent / 'src'), str(QUI.parent / 'motore_veloce')]
import generale as G  # noqa: E402
from composition import MACRO, SURFACE  # noqa: E402

MODELLO = QUI / 'mappa_modello.html'
TRACCIATI = QUI / 'tracciati'   # i tracciati veri delle linee, uno per giorno (tracciati.py)
MARGINE = 12000                 # m attorno alle zone: quanto della rete regionale si disegna
TIPI = ('metro', 'treni', 'tram', 'bus', 'cotral')


def tipo(t):
    if t.mode == 'metro':
        return 'metro'
    if t.mode == 'rail':
        return 'treni'
    if t.mode == 'tram':
        return 'tram'
    return 'cotral' if G.feed(t.route_id) == 'cotral_bus' else 'bus'


def bello(name):
    n = re.sub(r'\s*#\s*\S+\s*$', '', re.sub(r'\s*\([^)]*\)', '', str(name)))          # via il codice della fermata Cotral
    return re.sub(r'\s*\|\s*', ', ', n).strip().title()


def nomi_zone(net):
    """La stazione di metro o treno con più passaggi, se la zona ne ha una; altrimenti la fermata principale."""
    calls = Counter(c.stop for t in net.trips if t.mode in ('metro', 'rail') for c in t.stops)
    out = []
    for z in net.zones:
        st = [s for s in z['stops'] if calls[s]]
        out.append(bello(net.base.stops[max(st, key=lambda s: (calls[s], s))]['name'] if st else z['name']))
    return out


def impacchetta(a):
    """Una tabella di byte, compressa e scritta in lettere (base64 di gzip)."""
    return base64.b64encode(gzip.compress(np.ascontiguousarray(a).tobytes(), 9)).decode('ascii')


def minuti(arr, t):
    """Arrivi (secondi del giorno, -1 = non arriva) -> minuti di viaggio in un byte, 255 = non arriva."""
    m = np.rint((arr.astype(np.int64) - t) / 60.0)
    return np.where(arr < 0, 255, np.clip(m, 0, 254)).astype(np.uint8)


def tratti(net):
    """I tratti da disegnare: per tipo, {(punto, punto) in ordine: corse che lo percorrono}; e per ognuno la prima corsa che lo percorre
    (numero della corsa, posizione della prima fermata), da cui tracciati.py prende il tracciato. Punti in metri interi."""
    S = net.base.stops
    pos = {}

    def p(s):
        if s not in pos:
            x, y = G.xy(S[s]['lat'], S[s]['lon'])
            pos[s] = (int(round(x)), int(round(y)))
        return pos[s]

    zx = [G.xy(z['lat'], z['lon']) for z in net.zones]
    x0, x1 = min(a for a, _ in zx) - MARGINE, max(a for a, _ in zx) + MARGINE
    y0, y1 = min(b for _, b in zx) - MARGINE, max(b for _, b in zx) + MARGINE
    dentro = lambda q: x0 <= q[0] <= x1 and y0 <= q[1] <= y1
    seg, prima = {k: Counter() for k in TIPI}, {k: {} for k in TIPI}
    for n, t in enumerate(net.trips):
        k = tipo(t)
        for i, (a, b) in enumerate(zip(t.stops, t.stops[1:])):
            pa, pb = p(a.stop), p(b.stop)
            if pa != pb and (dentro(pa) or dentro(pb)):
                key = (pa, pb) if pa <= pb else (pb, pa)
                seg[k][key] += 1
                prima[k].setdefault(key, (n, i))
    return seg, prima, p, dentro, pos, zx


def leggi_tracciati(date):
    """I tracciati veri dei tratti, se tracciati.py li ha già costruiti per quel giorno: {tipo: {'x1,y1,x2,y2': [x, y, ...]}}."""
    f = TRACCIATI / f'tracciati_{date}.json.gz'
    return json.loads(gzip.decompress(f.read_bytes()).decode('utf-8')) if f.exists() else None


def metti_tracciati(rete, date):
    """Aggiunge alla geometria il tracciato vero di ogni tratto, nello stesso ordine di `linee` (0 = non c'è: si disegna dritto).
    Senza il file dei tracciati di quel giorno non cambia niente."""
    T = leggi_tracciati(date)
    if T:
        rete['tracce'] = {k: [T['tracce'].get(k, {}).get('%d,%d,%d,%d' % tuple(a[i:i + 4]), 0) for i in range(0, len(a), 5)] for k, a in rete['linee'].items()}
        rete['tracce_fonte'] = T['fonte']
    return rete


def rifai(pagina_html, date):
    """Riscrive una pagina già calcolata con il modello di adesso e con i tracciati di quel giorno, senza ricalcolare niente."""
    vecchia = Path(pagina_html).read_text(encoding='utf-8')
    m = re.search(r'^const D = (.*);$', vecchia, re.M)
    if not m:
        raise ValueError(f'{pagina_html}: dati della pagina non trovati')
    d = json.loads(m.group(1))
    metti_tracciati(d['rete'], date)
    Path(pagina_html).write_text(pagina(d), encoding='utf-8')
    return len(d['rete'].get('tracce') or {})


def dati_rete(net):
    """La geometria: linee per tipo, cambi a piedi, stazioni, zone. Tutto in metri interi (generale.xy)."""
    S = net.base.stops
    seg, _, p, dentro, pos, zx = tratti(net)
    linee = {k: [v for (a, b), n in sorted(c.items()) for v in (*a, *b, n)] for k, c in seg.items()}
    # i cambi a piedi che il motore usa: gli stessi filtri di veloce.Rete
    piedi = set()
    for s, edges in net.foot.items():
        for d, sec, dist, status, method in edges:
            if not math.isfinite(dist) or not 0 <= dist <= G.MAX_EDGE or sec <= 0 or s not in S or d not in S:
                continue
            if method == MACRO:
                ok = status == 'candidate'
            else:
                ok = (method == SURFACE or status == 'verified') and s in net.anchors and d in net.anchors
            pa, pb = p(s), p(d)
            if ok and pa != pb and dentro(pa) and dentro(pb):
                piedi.add((pa, pb) if pa <= pb else (pb, pa))
    # stazioni di metro e treni: un punto per nome
    st = {}
    for t in net.trips:
        if t.mode in ('metro', 'rail'):
            for c in t.stops:
                q = p(c.stop)
                if dentro(q):
                    st.setdefault((bello(S[c.stop]['name']), tipo(t)), q)
    zone = [dict(x=int(round(x)), y=int(round(y)), q=z['q'], r=z['r'], n=n) for (x, y), z, n in zip(zx, net.zones, nomi_zone(net))]
    return metti_tracciati(dict(linee=linee, piedi=[v for a, b in sorted(piedi) for v in (*a, *b)], stazioni=[[x, y, n, k] for (n, k), (x, y) in sorted(st.items())],
                zone=zone, larghezza=G.WIDTH, conta={k: len(c) for k, c in seg.items()} | dict(piedi=len(piedi), fermate=len(pos), zone=net.Z)), net.date)


def pagina(dati):
    """La pagina: il modello con i dati dentro."""
    testo = MODELLO.read_text(encoding='utf-8')
    segno = '/*DATI*/null'
    if testo.count(segno) != 1:
        raise ValueError('mappa_modello.html: segnaposto dei dati non trovato una volta sola')
    return testo.replace(segno, json.dumps(dati, ensure_ascii=False, separators=(',', ':')).replace('</', '<\\/'))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--date', required=True)
    ap.add_argument('--hour', type=float, default=8)
    ap.add_argument('--radius', type=int, default=400)
    ap.add_argument('--rail-change', type=int, default=300)
    ap.add_argument('--station-profile', choices=('veloce', 'centrale', 'lento'), default='centrale')
    ap.add_argument('--workers', type=int, default=os.cpu_count())
    ap.add_argument('--out', type=Path)
    ap.add_argument('--rifai', type=Path, nargs='+', help='pagine già calcolate da riscrivere con il modello e i tracciati di adesso, senza ricalcolare')
    a = ap.parse_args(argv)
    if a.rifai:
        for f in a.rifai:
            print(f, 'tracciati messi' if rifai(f, a.date) else 'senza tracciati: manca il file di quel giorno')
        return
    if not a.out:
        ap.error('serve --out oppure --rifai')
    from generale_veloce import NetVeloce
    from rete_base import matrix
    a.out.mkdir(parents=True, exist_ok=True)
    t, c = int(a.hour * 3600), time.time()
    net = NetVeloce.load(a.date, radius=a.radius, rail_change=a.rail_change, profile=a.station_profile)
    B = net.set_before(t, matrix(net, t, a.workers))
    import datetime
    g = datetime.date(int(a.date[:4]), int(a.date[4:6]), int(a.date[6:]))
    giorno = f"{('lunedì', 'martedì', 'mercoledì', 'giovedì', 'venerdì', 'sabato', 'domenica')[g.weekday()]} {g.day}/{g.month}/{g.year}"
    d = dict(rete=dati_rete(net), giorno=giorno, partenza=t, prima=impacchetta(minuti(B['arr'], t)), orizzonte=G.HORIZON // 60)
    (a.out / 'mappa_dati.json').write_text(json.dumps(d, ensure_ascii=False, separators=(',', ':')), encoding='utf-8')
    (a.out / 'mappa_rete.html').write_text(pagina(d), encoding='utf-8') if MODELLO.exists() else None
    print(json.dumps(dict(giorno=a.date, conta=d['rete']['conta'], secondi=round(time.time() - c, 1),
                          byte=(a.out / 'mappa_dati.json').stat().st_size), ensure_ascii=False))


if __name__ == '__main__':
    main()
