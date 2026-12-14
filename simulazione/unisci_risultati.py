"""Unisce le fette di ogni giorno e scrive le tabelle (dentro GitHub Actions).

Uso: python simulazione/unisci_risultati.py RICHIESTA.json RADICE CARTELLA_FETTE USCITA

CARTELLA_FETTE contiene una sottocartella per fetta (<giorno>_<k>/) già decifrata. Per ogni giorno
copia le fette in USCITA/<giorno>/ e le unisce con src/unisci_fette.py; poi scrive la tabella di
ogni giorno e quella di tutti i giorni insieme con src/e5_tabella.py. Un giorno con fette mancanti
o fallite non viene unito: resta in USCITA/<giorno>/ con i log, e lo script termina con errore.
Nel log pubblico scrive solo l'esito per giorno, non i risultati.
"""
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from piano import leggi  # noqa: E402


def main():
    req, radice, fette, uscita = sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3]), Path(sys.argv[4])
    r = leggi(req)
    src = radice / 'E_giornata_reale' / 'src'
    py = [sys.executable, '-X', 'utf8']
    riusciti, falliti = [], []
    for g in r['giorni']:
        dest = uscita / g
        dest.mkdir(parents=True, exist_ok=True)
        for k in range(1, r['fette'] + 1):
            d = fette / f'{g}_{k}'
            if d.is_dir():
                for f in d.iterdir():
                    nome = f.name if f.name not in ('log.txt', 'err.txt') else f'{f.stem}_fetta{k}di{r["fette"]}.txt'
                    shutil.copy2(f, dest / nome)
        with open(dest / 'unione.txt', 'w', encoding='utf-8') as out:
            rc = subprocess.run(py + [str(src / 'unisci_fette.py'), str(dest), '--seed', str(r['seed'])],
                                stdout=out, stderr=subprocess.STDOUT).returncode
        if rc == 0:
            for f in dest.glob('*_fetta*di*'):        # unite: restano solo i log delle fette
                if not f.name.startswith(('log_', 'err_')):
                    f.unlink()
            with open(dest / 'tabella.txt', 'w', encoding='utf-8') as out:
                subprocess.run(py + [str(src / 'e5_tabella.py'), str(dest / f"mc_requests_seed{r['seed']}.csv")],
                               stdout=out, stderr=subprocess.STDOUT, check=True)
            riusciti.append(g)
        else:
            falliti.append(g)
        print(f'giorno {g}: {"unito" if rc == 0 else "NON unito (vedi " + g + "/unione.txt)"}')
    if len(riusciti) > 1:
        with open(uscita / 'tabella_tutti_i_giorni.txt', 'w', encoding='utf-8') as out:
            subprocess.run(py + [str(src / 'e5_tabella.py')] +
                           [str(uscita / g / f"mc_requests_seed{r['seed']}.csv") for g in riusciti],
                           stdout=out, stderr=subprocess.STDOUT, check=True)
    shutil.copy2(req, uscita / 'richiesta.json')
    sys.exit(1 if falliti else 0)


if __name__ == '__main__':
    main()
