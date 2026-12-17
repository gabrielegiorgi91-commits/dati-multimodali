"""Tabella E5: minuti persi rispetto all'oracolo sui viaggiatori arrivati con tutti i decisori, e differenze
fra decisori con IC 95% bootstrap per episodi. Uso: e5_tabella.py mc_requests.csv [altri.csv ...] [--confronta vecchio.csv]
Con più file (un giorno ciascuno) l'episodio è (giorno, episodio) e il bootstrap ricampiona gli episodi di tutti i giorni."""
import sys
import numpy as np
import pandas as pd
P = ['solo_orario', 'gps', 'gps_avviso_linea', 'gps_fermate', 'gps_fermate_mediana', 'gps_fermate_soglia', 'gps_fermate_fine']
args = sys.argv[1:]
vecchio = None
if '--confronta' in args:
    i = args.index('--confronta'); vecchio = args[i + 1]; del args[i:i + 2]
parti = []
for f in args:
    x = pd.read_csv(f); x['giorno'] = f.replace('\\', '/').split('/')[-2]; parti.append(x)
d = pd.concat(parti, ignore_index=True)
if len(args) > 1:
    d['episode'] = d.giorno + ':' + d.episode.astype(str)
    print('giorni:', d.groupby('giorno').size().to_dict())
print('richieste', len(d), '| esiti non arrivati:', {p: int((d[p + '_status'] != 'arrived').sum()) for p in P})
print('violazioni oracolo', d.oracle_violation.astype('string').fillna('').ne('').sum() if 'oracle_violation' in d else 'n.d.')
ok = d[(d[[p + '_status' for p in P]] == 'arrived').all(axis=1)].copy()
L = pd.DataFrame({p: (ok[p] - ok.oracolo) / 60 for p in P}); L['episode'] = ok.episode.values
print(f'comuni {len(ok)}, episodi {ok.episode.nunique()}')
for p in P:
    print(f'| {p} | {L[p].mean():.2f} | {L[p].median():.2f} | {(ok[p] == ok.oracolo).mean():.0%} |')
if len(ok) < len(d):                         # chi non arriva non sparisce: conta come arrivato tre ore dopo la partenza
    tetto = d.depart + 3 * 3600
    print(f'tutti i {len(d)}, con tetto a 3 ore per chi non arriva:', ' | '.join(
        f"{p} {((d[p].where(d[p + '_status'] == 'arrived', tetto) - d.oracolo) / 60).mean():.2f}" for p in P))
rng = np.random.default_rng(0); ep = L.episode.unique(); grp = {e: L[L.episode == e] for e in ep}
def ci(a, b):
    v = []
    for _ in range(5000):
        s = pd.concat([grp[e] for e in rng.choice(ep, len(ep))]); v.append((s[b] - s[a]).mean())
    return (L[b] - L[a]).mean(), *np.percentile(v, [2.5, 97.5])
for a, b in [('gps_fermate', 'gps_fermate_soglia'), ('gps_fermate_mediana', 'gps_fermate_soglia'),
             ('gps_fermate_fine', 'gps_fermate_soglia'), ('gps_fermate', 'gps_fermate_mediana'), ('gps', 'gps_fermate')]:
    m, lo, hi = ci(a, b); print(f'{b} - {a}: {m:+.2f} [{lo:+.2f}; {hi:+.2f}] min (positivo = {b} perde di più)')
if vecchio:
    o = pd.read_csv(vecchio); k = ['episode', 'origin', 'destination', 'depart']
    m = d.merge(o, on=k, suffixes=('', '_v')); print('\nconfronto con la versione precedente:', len(m), 'viaggiatori abbinati')
    for p in P + ['oracolo']:
        ch = m[(m[p].fillna(-1) != m[p + '_v'].fillna(-1)) | (m[p + '_status'] != m[p + '_status_v'])] if p != 'oracolo' else m[m.oracolo != m.oracolo_v]
        print(f'  {p}: cambiati {len(ch)}', '' if ch.empty else f'| guadagno medio {((ch[p + "_v"] - ch[p]) / 60).mean():+.2f} min, peggiorati {int((ch[p] > ch[p + "_v"]).sum())}')
