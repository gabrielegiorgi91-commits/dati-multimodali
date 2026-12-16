"""Unisce le fette di un'esecuzione Monte Carlo divisa con --shard K/N (es. in cloud).

Uso: python src/unisci_fette.py CARTELLA [--seed 101]

Nella CARTELLA devono esserci tutte le fette 1..N di mc_requests_seed<S>_fettaKdiN.csv e il
relativo mc_report_seed<S>_fettaKdiN.json (e, se presenti, traces_fettaKdiN.jsonl).
Controlla che:
  - ci siano tutte le fette e che dichiarino lo stesso N;
  - la selezione dei viaggiatori sia identica in ogni fetta (stesso numero selezionato, stessa
    impronta SHA-256 dell'elenco ordinato dei viaggiatori, stesse statistiche di selezione): altrimenti le fette non vengono dalla stessa popolazione e si ferma;
  - i blocchi [lo, hi) coprano 0..totale esattamente una volta;
  - nessun viaggiatore compaia due volte.
Scrive mc_requests_seed<S>.csv, traces.jsonl e mc_report_seed<S>.json come un'esecuzione intera
(il riepilogo è ricalcolato su tutte le righe; tempi e memoria sono quelli di ogni fetta, in 'shards').
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from interruptions_day import summarize  # noqa: E402


def unisci(cart: Path, seed: int, modo: str = 'bus') -> dict:
    tag = '' if modo == 'bus' else '_' + modo          # interruptions_day.py --modo
    pat = re.compile(rf'mc_report_seed{seed}{tag}_fetta(\d+)di(\d+)\.json$')
    reps = {}
    for p in cart.iterdir():
        m = pat.match(p.name)
        if m:
            reps[(int(m[1]), int(m[2]))] = json.loads(p.read_text(encoding='utf-8'))
    if not reps:
        raise SystemExit(f'nessuna fetta mc_report_seed{seed}_fetta*.json in {cart}')
    ns = {n for _, n in reps}
    if len(ns) != 1:
        raise SystemExit(f'fette con N diversi: {sorted(ns)}')
    n = ns.pop()
    manca = sorted(set(range(1, n + 1)) - {k for k, _ in reps})
    if manca:
        raise SystemExit(f'mancano le fette {manca} di {n}')
    sel = {k: (r['shard']['travellers_selected'], r['shard'].get('selected_sha256'),
               json.dumps(r['selection'] | {'mc_selection_sec': None}, sort_keys=True))
           for (k, _), r in reps.items()}
    if len(set(sel.values())) != 1:
        raise SystemExit(f'selezione diversa tra le fette: {sel}')
    tot = reps[(1, n)]['shard']['travellers_selected']
    blocchi = sorted((r['shard']['lo'], r['shard']['hi']) for r in reps.values())
    if blocchi[0][0] != 0 or blocchi[-1][1] != tot or any(a[1] != b[0] for a, b in zip(blocchi, blocchi[1:])):
        raise SystemExit(f'blocchi che non coprono 0..{tot}: {blocchi}')
    parti = [pd.read_csv(cart / f'mc_requests_seed{seed}{tag}_fetta{k}di{n}.csv') for k in range(1, n + 1)]
    df = pd.concat(parti, ignore_index=True)
    chiave = ['episode', 'origin', 'destination', 'depart']
    if len(df) != tot or df.duplicated(chiave).any():
        raise SystemExit(f'righe {len(df)} (attese {tot}), duplicati {int(df.duplicated(chiave).sum())}')
    df.to_csv(cart / f'mc_requests_seed{seed}{tag}.csv', index=False)
    tr = [cart / f'traces{tag}_fetta{k}di{n}.jsonl' for k in range(1, n + 1)]
    if all(p.exists() for p in tr):
        with open(cart / f'traces{tag}.jsonl', 'w', encoding='utf-8') as f:
            for p in tr:
                f.write(p.read_text(encoding='utf-8'))
    rep = {k: v for k, v in reps[(1, n)].items() if k not in ('shard', 'runtime_sec', 'peak_memory_mb',
                                                                  'sim_sec_per_traveller')}
    rep['summary'] = summarize(df)
    rep['oracle_violations'] = int(df.oracle_violation.astype('string').fillna('').ne('').sum())
    rep['sim_sec_per_traveller'] = dict(mean=round(float(df.sim_sec.mean()), 2),
                                        median=round(float(df.sim_sec.median()), 2),
                                        max=round(float(df.sim_sec.max()), 2))
    rep['shards'] = [dict(k=k, lo=r['shard']['lo'], hi=r['shard']['hi'], runtime_sec=r.get('runtime_sec'),
                          peak_memory_mb=r.get('peak_memory_mb')) for (k, _), r in sorted(reps.items())]
    (cart / f'mc_report_seed{seed}{tag}.json').write_text(json.dumps(rep, indent=1, ensure_ascii=False), encoding='utf-8')
    return rep


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('cartella', type=Path)
    ap.add_argument('--seed', type=int, default=101)
    ap.add_argument('--modo', default='bus')
    a = ap.parse_args(argv)
    rep = unisci(a.cartella, a.seed, a.modo)
    print(f"unite {len(rep['shards'])} fette: {rep['summary']['requests']} viaggiatori, "
          f"violazioni oracolo {rep['oracle_violations']}")


if __name__ == '__main__':
    main()
