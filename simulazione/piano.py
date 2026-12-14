"""Legge una richiesta di simulazione (simulazione/richieste/<nome>.json) e scrive, per GitHub
Actions, la matrice dei lavori: un lavoro per ogni (giorno, fetta).

Uso: python simulazione/piano.py simulazione/richieste/<nome>.json  >> "$GITHUB_OUTPUT"

Campi della richiesta (vedi simulazione/README.md):
  giorni        elenco di giorni AAAAMMGG da simulare
  viaggiatori   viaggiatori Monte Carlo per giorno
  fette         in quante fette dividere ogni giorno (lavori in parallelo)
  seed          seme Monte Carlo
  durate_da     giorni AAAAMMGG su cui stimare le durate (mai uno dei giorni simulati)
  dalle_ore     ora da cui partono gli episodi (es. 5)
  limita_episodi  facoltativo: solo i primi N episodi (prove)
"""
import json
import re
import sys
from pathlib import Path

MAX_LAVORI = 256          # limite di GitHub per una matrice


def leggi(path):
    p = Path(path)
    r = json.loads(p.read_text(encoding='utf-8'))
    giorno = re.compile(r'^\d{8}$')
    errori = []
    if not r.get('giorni') or not all(giorno.match(g) for g in r['giorni']):
        errori.append('giorni: elenco di date AAAAMMGG')
    if not r.get('durate_da') or not all(giorno.match(g) for g in r['durate_da']):
        errori.append('durate_da: elenco di date AAAAMMGG')
    elif set(r['durate_da']) & set(r.get('giorni', [])):
        errori.append('durate_da non deve contenere giorni simulati')
    for k in ('viaggiatori', 'fette', 'seed'):
        if not isinstance(r.get(k), int) or r[k] < 1:
            errori.append(f'{k}: intero positivo')
    if not errori and r['fette'] > r['viaggiatori']:
        errori.append('fette non può superare viaggiatori')
    if not errori and len(r['giorni']) * r['fette'] > MAX_LAVORI:
        errori.append(f"giorni x fette = {len(r['giorni']) * r['fette']} > {MAX_LAVORI}")
    if not re.match(r'^[A-Za-z0-9_\-]+$', p.stem):
        errori.append('nome del file: solo lettere, cifre, _ e -')
    if errori:
        raise SystemExit(f'{p}: ' + '; '.join(errori))
    r.setdefault('dalle_ore', 5)
    r['nome'] = p.stem
    return r


def main():
    r = leggi(sys.argv[1])
    matrice = [dict(giorno=g, k=k) for g in r['giorni'] for k in range(1, r['fette'] + 1)]
    print(f"nome={r['nome']}")
    print(f"matrice={json.dumps(matrice, separators=(',', ':'))}")
    print(f"fette={r['fette']}")


if __name__ == '__main__':
    main()
