"""Esegue una fetta di una richiesta di simulazione (dentro GitHub Actions).

Uso: python simulazione/esegui_fetta.py RICHIESTA.json GIORNO SEME K RADICE USCITA [MODO]

RADICE è la cartella con il codice (simulazione/codice) e i dati decifrati; gli orari sono in
~/disd_data/static. L'uscita del simulatore va in USCITA/log.txt e USCITA/err.txt, non nel log
pubblico del workflow: lì compare solo se la fetta è riuscita e quanto è durata.
"motore": "veloce" nella richiesta = le ricerche le fa il motore veloce (--engine veloce; installa requisiti_veloce.txt).
"""
import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from piano import cartella_d, leggi  # noqa: E402


def main():
    req, giorno, seme, k = sys.argv[1], sys.argv[2], int(sys.argv[3]), int(sys.argv[4])
    radice, uscita = Path(sys.argv[5]), Path(sys.argv[6])
    r = leggi(req)
    modo = sys.argv[7] if len(sys.argv) > 7 else 'bus'
    uscita.mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, '-X', 'utf8', 'src/interruptions_day.py', '--root', str(radice), '--out', str(uscita.resolve()),
           '--date', giorno, '--d-results', str(radice / cartella_d(r, giorno)), '--from-h', str(r['dalle_ore']),
           '--mc', str(r.get('viaggiatori_modo', {}).get(modo, r['viaggiatori'])), '--mc-seed', str(seme), '--dump-traces', '--shard', f"{k}/{r['fette']}"]
    if r.get('multimodale'):
        cmd += ['--multimodal', '--modo', modo]
    if r.get('durate_da'):
        cmd += ['--durations-from', *[str(radice / cartella_d(r, g)) for g in r['durate_da']]]
    if r.get('episodi'):
        cmd += ['--episodi', r['episodi']]
    if r.get('limita_episodi'):
        cmd += ['--limit-episodes', str(r['limita_episodi'])]
    if modo.startswith('e4_'):
        cmd = [sys.executable, '-X', 'utf8', 'src/replay_day.py', '--root', str(radice), '--out', str(uscita.resolve()),
               '--date', giorno, '--d-results', str(radice / cartella_d(r, giorno)), '--multimodal',
               '--requests', str(r['e4']['richieste']), '--unobserved', modo[3:]]
    if r.get('motore') == 'veloce':                   # stessi percorsi, cercati dal motore compilato (motore_veloce/router_veloce.py)
        subprocess.run([sys.executable, '-m', 'pip', 'install', '-q', '-r', str(Path(__file__).with_name('requisiti_veloce.txt'))], check=True)
        cmd += ['--engine', 'veloce']
    env = dict(os.environ, PYTHONHASHSEED='0', DISD_CITTA=r['citta'])   # stessa selezione in ogni fetta; città
    t = time.time()
    with open(uscita / 'log.txt', 'w', encoding='utf-8') as out, open(uscita / 'err.txt', 'w', encoding='utf-8') as err:
        rc = subprocess.run(cmd, cwd=radice / 'E_giornata_reale', stdout=out, stderr=err, env=env).returncode
    err = (uscita / 'err.txt').read_text(encoding='utf-8') if rc else ''
    if f'no interruption of {modo}' in err:
        (uscita / 'vuoto.txt').write_text('nessuna interruzione di questo modo nel giorno\n', encoding='utf-8')
        rc = 0                                        # non è un guasto: quel giorno non c'è niente da simulare
    elif 'is empty: 0 travellers for' in err:         # dal 21/12/2026: interruzioni sì, ma nessun viaggiatore estratto ha un percorso
        (uscita / 'vuoto.txt').write_text('nessun viaggiatore: le interruzioni di questo modo nel giorno non lasciano '
                                          'alcun viaggio con un percorso possibile (vedi log.txt)\n', encoding='utf-8')
        rc = 0
    print(f'giorno {giorno} {modo} seme {seme} fetta {k}/{r["fette"]}: {"riuscita" if rc == 0 else f"ERRORE (codice {rc})"} '
          f'in {time.time() - t:.0f} s')
    sys.exit(rc)


if __name__ == '__main__':
    main()
