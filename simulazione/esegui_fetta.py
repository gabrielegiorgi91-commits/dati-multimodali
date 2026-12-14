"""Esegue una fetta di una richiesta di simulazione (dentro GitHub Actions).

Uso: python simulazione/esegui_fetta.py RICHIESTA.json GIORNO K RADICE USCITA

RADICE è la cartella con il codice (simulazione/codice) e i dati decifrati; gli orari sono in
~/disd_data/static. L'uscita del simulatore va in USCITA/log.txt e USCITA/err.txt, non nel log
pubblico del workflow: lì compare solo se la fetta è riuscita e quanto è durata.
"""
import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from piano import leggi  # noqa: E402


def main():
    req, giorno, k, radice, uscita = sys.argv[1], sys.argv[2], int(sys.argv[3]), Path(sys.argv[4]), Path(sys.argv[5])
    r = leggi(req)
    ris = radice / 'D_previsione' / 'results_giorni'
    uscita.mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, '-X', 'utf8', 'src/interruptions_day.py', '--root', str(radice), '--out', str(uscita.resolve()),
           '--date', giorno, '--d-results', str(ris / giorno), '--from-h', str(r['dalle_ore']),
           '--mc', str(r['viaggiatori']), '--mc-seed', str(r['seed']), '--dump-traces',
           '--shard', f"{k}/{r['fette']}", '--durations-from', *[str(ris / g) for g in r['durate_da']]]
    if r.get('limita_episodi'):
        cmd += ['--limit-episodes', str(r['limita_episodi'])]
    env = dict(os.environ, PYTHONHASHSEED='0')     # stessa selezione in ogni fetta
    t = time.time()
    with open(uscita / 'log.txt', 'w', encoding='utf-8') as out, open(uscita / 'err.txt', 'w', encoding='utf-8') as err:
        rc = subprocess.run(cmd, cwd=radice / 'E_giornata_reale', stdout=out, stderr=err, env=env).returncode
    print(f'giorno {giorno} fetta {k}/{r["fette"]}: {"riuscita" if rc == 0 else f"ERRORE (codice {rc})"} '
          f'in {time.time() - t:.0f} s')
    sys.exit(rc)


if __name__ == '__main__':
    main()
