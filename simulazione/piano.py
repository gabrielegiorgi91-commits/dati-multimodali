"""Legge una richiesta di simulazione (simulazione/richieste/<nome>.json) e scrive, per GitHub
Actions, la matrice dei lavori: un lavoro per ogni (giorno, seme, fetta).

Uso: python simulazione/piano.py simulazione/richieste/<nome>.json  >> "$GITHUB_OUTPUT"
     python simulazione/piano.py RICHIESTA --cartella-d GIORNO   (stampa la cartella dei dati D)

Campi della richiesta (vedi simulazione/README.md):
  giorni        elenco di giorni AAAAMMGG da simulare
  viaggiatori   viaggiatori Monte Carlo per giorno e per seme
  fette         in quante fette dividere ogni (giorno, seme) (lavori in parallelo)
  semi          elenco di semi Monte Carlo (oppure "seed": un solo seme)
  durate_da     facoltativo: giorni AAAAMMGG su cui stimare le durate (mai uno dei giorni
                simulati); se manca, stima sullo stesso giorno escludendo l'episodio (come il cap. 10)
  cartella_d    facoltativo: cartella dei risultati D sotto D_previsione/, con {giorno};
                predefinita "results_giorni/{giorno}"
  dalle_ore     ora da cui partono gli episodi (predefinita 5)
  limita_episodi  facoltativo: solo i primi N episodi (prove)
  citta         facoltativo (dal 15/12/2026): roma (predefinita), helsinki o napoli; il simulatore
                gira con DISD_CITTA=citta e la cartella_d predefinita diventa results_citta/<citta>/{giorno}
"""
import json
import re
import sys
from pathlib import Path

MAX_LAVORI = 256          # limite di GitHub per una matrice
GIORNO = re.compile(r'^\d{8}$')
CITTA = ('roma', 'helsinki', 'napoli')


def leggi(path):
    p = Path(path)
    r = json.loads(p.read_text(encoding='utf-8'))
    if 'semi' not in r and 'seed' in r:
        r['semi'] = [r['seed']]
    errori = []
    if not r.get('giorni') or not all(GIORNO.match(g) for g in r['giorni']):
        errori.append('giorni: elenco di date AAAAMMGG')
    if 'durate_da' in r:
        if not r['durate_da'] or not all(GIORNO.match(g) for g in r['durate_da']):
            errori.append('durate_da: elenco di date AAAAMMGG')
        elif set(r['durate_da']) & set(r.get('giorni', [])):
            errori.append('durate_da non deve contenere giorni simulati')
    for k in ('viaggiatori', 'fette'):
        if not isinstance(r.get(k), int) or r[k] < 1:
            errori.append(f'{k}: intero positivo')
    semi = r.get('semi')
    if not semi or not all(isinstance(s, int) and s >= 1 for s in semi) or len(set(semi)) != len(semi):
        errori.append('semi: elenco di interi positivi diversi')
    r.setdefault('citta', 'roma')
    if r['citta'] not in CITTA:
        errori.append(f'citta: una fra {", ".join(CITTA)}')
    cd = r.get('cartella_d', 'results_giorni/{giorno}' if r['citta'] == 'roma' else f"results_citta/{r['citta']}/{{giorno}}")
    if not re.match(r'^[A-Za-z0-9_{}/\-]+$', cd) or '..' in cd:
        errori.append('cartella_d: solo lettere, cifre, _, -, / e {giorno}')
    if not errori and r['fette'] > r['viaggiatori']:
        errori.append('fette non può superare viaggiatori')
    if not errori and len(r['giorni']) * len(semi) * r['fette'] > MAX_LAVORI:
        errori.append(f"giorni x semi x fette = {len(r['giorni']) * len(semi) * r['fette']} > {MAX_LAVORI}")
    if not re.match(r'^[A-Za-z0-9_\-]+$', p.stem):
        errori.append('nome del file: solo lettere, cifre, _ e -')
    if errori:
        raise SystemExit(f'{p}: ' + '; '.join(errori))
    r.setdefault('dalle_ore', 5)
    r['cartella_d'] = cd
    r['nome'] = p.stem
    return r


def cartella_d(r, giorno):
    """Cartella dei risultati D del giorno, relativa alla radice."""
    return 'D_previsione/' + r['cartella_d'].format(giorno=giorno)


def main():
    if len(sys.argv) == 4 and sys.argv[2] == '--cartella-d':
        print(cartella_d(leggi(sys.argv[1]), sys.argv[3]))
        return
    r = leggi(sys.argv[1])
    matrice = [dict(giorno=g, seme=s, k=k) for g in r['giorni'] for s in r['semi'] for k in range(1, r['fette'] + 1)]
    print(f"nome={r['nome']}")
    print(f"matrice={json.dumps(matrice, separators=(',', ':'))}")
    print(f"lavori={len(matrice)}")


if __name__ == '__main__':
    main()
