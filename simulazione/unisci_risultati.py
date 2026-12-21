"""Unisce le fette e scrive le tabelle (dentro GitHub Actions).

Uso: python simulazione/unisci_risultati.py RICHIESTA.json RADICE CARTELLA_FETTE USCITA

CARTELLA_FETTE contiene una sottocartella per fetta (<giorno>_<seme>_<k>_<modo>/) già decifrata.
Struttura dell'uscita:
  USCITA/<giorno>/seme_<s>/   fette unite (src/unisci_fette.py), tabella.txt, log delle fette
  USCITA/<giorno>/mc_requests_tutti_i_semi.csv  + tabella.txt   (tutti i semi del giorno insieme)
  USCITA/tabella_tutti_i_giorni.txt                              (se più giorni)
Con "modi" (rete multimodale) la stessa struttura sta in USCITA/<modo>/ per i modi diversi da bus; E4 in
USCITA/e4_keep e USCITA/e4_drop.
Un (giorno, seme) con fette mancanti o fallite non viene unito: resta con i log e lo script termina
con errore. Nel log pubblico scrive solo l'esito, non i risultati.
"""
import shutil
import subprocess
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from piano import leggi  # noqa: E402


def main():
    req, radice, fette, uscita = sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3]), Path(sys.argv[4])
    r = leggi(req)
    src = radice / 'E_giornata_reale' / 'src'
    py = [sys.executable, '-X', 'utf8']
    n = r['fette']
    falliti = []
    for e4 in (('e4_keep', 'e4_drop') if 'e4' in r else ()):
        d = fette / f"{r['e4']['giorno']}_{r['semi'][0]}_1_{e4}"
        if d.is_dir():
            shutil.copytree(d, uscita / e4, dirs_exist_ok=True)
        if not (d / 'report.json').exists():
            falliti.append(e4)
        print(f'{e4}: {"fatto" if e4 not in falliti else "NON riuscito"}')
    for modo in sorted({m for v in r['modi'].values() for m in v}):
        falliti += un_modo(r, modo, src, py, n, fette, uscita if modo == 'bus' else uscita / modo)
    shutil.copy2(req, uscita / 'richiesta.json')
    sys.exit(1 if falliti else 0)


def un_modo(r, modo, src, py, n, fette, uscita):
    falliti, giorni_ok = [], []
    tag = '' if modo == 'bus' else '_' + modo
    for g in [g for g in r['giorni'] if modo in r['modi'][g]]:
        csv_semi = []
        for s in r['semi']:
            dest = uscita / g / f'seme_{s}'
            dest.mkdir(parents=True, exist_ok=True)
            for k in range(1, n + 1):
                d = fette / f'{g}_{s}_{k}_{modo}'
                if d.is_dir():
                    for f in d.iterdir():
                        nome = f.name if f.name not in ('log.txt', 'err.txt') else f'{f.stem}_fetta{k}di{n}.txt'
                        shutil.copy2(f, dest / nome)
            if all((fette / f'{g}_{s}_{k}_{modo}' / 'vuoto.txt').exists() for k in range(1, n + 1)):
                print(f'giorno {g} {modo} seme {s}: vuoto,', (fette / f'{g}_{s}_1_{modo}' / 'vuoto.txt').read_text(encoding='utf-8').strip())
                continue
            with open(dest / 'unione.txt', 'w', encoding='utf-8') as out:
                rc = subprocess.run(py + [str(src / 'unisci_fette.py'), str(dest), '--seed', str(s), '--modo', modo],
                                    stdout=out, stderr=subprocess.STDOUT).returncode
            if rc == 0:
                for f in dest.glob('*_fetta*di*'):    # unite: restano solo i log delle fette
                    if not f.name.startswith(('log_', 'err_')):
                        f.unlink()
                csv = dest / f'mc_requests_seed{s}{tag}.csv'
                with open(dest / 'tabella.txt', 'w', encoding='utf-8') as out:
                    subprocess.run(py + [str(src / 'e5_tabella.py'), str(csv)], stdout=out, stderr=subprocess.STDOUT, check=True)
                csv_semi.append(csv)
            else:
                falliti.append(f'{g} {modo} seme {s}')
            print(f'giorno {g} {modo} seme {s}: {"unito" if rc == 0 else "NON unito (vedi " + g + "/seme_" + str(s) + "/unione.txt)"}')
        if csv_semi and len(csv_semi) == len(r['semi']):
            tutti = uscita / g / 'mc_requests_tutti_i_semi.csv'
            pd.concat([pd.read_csv(c) for c in csv_semi], ignore_index=True).to_csv(tutti, index=False)
            with open(uscita / g / 'tabella.txt', 'w', encoding='utf-8') as out:
                subprocess.run(py + [str(src / 'e5_tabella.py'), str(tutti)], stdout=out, stderr=subprocess.STDOUT, check=True)
            giorni_ok.append(g)
    if len(giorni_ok) > 1:
        with open(uscita / 'tabella_tutti_i_giorni.txt', 'w', encoding='utf-8') as out:
            subprocess.run(py + [str(src / 'e5_tabella.py')] +
                           [str(uscita / g / 'mc_requests_tutti_i_semi.csv') for g in giorni_ok],
                           stdout=out, stderr=subprocess.STDOUT, check=True)
    return falliti


if __name__ == '__main__':
    main()
