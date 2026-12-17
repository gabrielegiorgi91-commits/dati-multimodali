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
  episodi       facoltativo: tutti, non_smentiti (predefinito a Roma) o confermati, secondo il giudizio del GPS
  multimodale   facoltativo (dal 16/12/2026): true = rete con metro, Cotral e treni regionali (--multimodal)
  modi          con multimodale: {giorno: [modi]}, interruzioni incontrate dai viaggiatori (bus, metro,
                ferrovie_cotral, treni, bus_cotral); predefinito bus per ogni giorno
  viaggiatori_modo  facoltativo: {modo: viaggiatori} dove diverso da "viaggiatori"
  e4            facoltativo, con multimodale: {"giorno": ..., "richieste": N}, replay_day.py nei due limiti keep e drop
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
EPISODI = ('tutti', 'non_smentiti', 'confermati')
MODI = ('bus', 'metro', 'ferrovie_cotral', 'treni', 'bus_cotral')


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
    modi = r.setdefault('modi', {g: ['bus'] for g in r.get('giorni', [])})
    if set(modi) != set(r.get('giorni', [])) or not all(m and set(m) <= set(MODI) for m in modi.values()):
        errori.append(f'modi: per ogni giorno un elenco fra {", ".join(MODI)}')
    if not r.get('multimodale') and ('e4' in r or any(m != ['bus'] for m in modi.values())):
        errori.append('modi ed e4 richiedono "multimodale": true')
    if r.get('multimodale') and r['citta'] != 'roma':
        errori.append('multimodale: solo Roma')
    if r.get('episodi') and r['episodi'] not in EPISODI:
        errori.append(f'episodi: uno fra {", ".join(EPISODI)}')
    if 'e4' in r and not (GIORNO.match(str(r['e4'].get('giorno'))) and isinstance(r['e4'].get('richieste'), int)):
        errori.append('e4: giorno AAAAMMGG e richieste intero')
    if not errori and len(matrice(r)) > MAX_LAVORI:
        errori.append(f'lavori = {len(matrice(r))} > {MAX_LAVORI}')
    if not re.match(r'^[A-Za-z0-9_\-]+$', p.stem):
        errori.append('nome del file: solo lettere, cifre, _ e -')
    if errori:
        raise SystemExit(f'{p}: ' + '; '.join(errori))
    r.setdefault('dalle_ore', 5)
    r['cartella_d'] = cd
    r['nome'] = p.stem
    return r


def matrice(r):
    m = [dict(giorno=g, seme=s, k=k, modo=x) for g in r['giorni'] for x in r['modi'][g] for s in r['semi']
         for k in range(1, r['fette'] + 1)]
    if 'e4' in r:
        m += [dict(giorno=r['e4']['giorno'], seme=r['semi'][0], k=1, modo=x) for x in ('e4_keep', 'e4_drop')]
    return m


def cartella_d(r, giorno):
    """Cartella dei risultati D del giorno, relativa alla radice."""
    return 'D_previsione/' + r['cartella_d'].format(giorno=giorno)


def main():
    if len(sys.argv) == 4 and sys.argv[2] == '--cartella-d':
        print(cartella_d(leggi(sys.argv[1]), sys.argv[3]))
        return
    r = leggi(sys.argv[1])
    m = matrice(r)
    print(f"nome={r['nome']}")
    print(f"matrice={json.dumps(m, separators=(',', ':'))}")
    print(f"lavori={len(m)}")


if __name__ == '__main__':
    main()
