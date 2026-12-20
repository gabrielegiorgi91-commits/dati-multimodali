"""Lo strumento dal vivo in cloud: un guasto calcolato subito, con la scheda per chi decide (simulazione/strumento/<nome>.json).
  strumento.py giorno RICHIESTA             -> il giorno della richiesta (per gli ingressi)
  strumento.py esegui RICHIESTA RADICE OUT  -> G_modello_generale/strumento/dal_vivo.py con il motore veloce (installa requisiti_veloce.txt)
Richiesta: {"descrizione", "giorno", "ora", "minuti", "guasto": [id del catalogo, più di uno = insieme; "linea|<route id>" = linea intera],
"scenari": [altre durate in minuti], "flussi": quanti collegamenti principali descrivere, "stazioni": profilo delle stazioni,
"posti": colonna del file delle ipotesi di riempimento (secondo livello; assente = niente posti), "passo_min": minuti fra le partenze,
"navette": percorsi e ipotesi dei bus sostitutivi (come navette_cavour_colosseo.json), "ripartizioni": ["Percorso=4,Altro=4", ...]}.
Con "eventi" la richiesta è una fila di segnalazioni (G_modello_generale/strumento/sequenza.py): {"descrizione", "giorno", "titolo", "inizio": "8:00",
"minuti": durata ipotizzata, "eventi": [{"ora": "8:05", "chiude": id}, {"ora": "8:50", "riapre": id}], "flussi", "stazioni"}.
Nel log pubblico solo l'esito e i tempi; la scheda e i numeri vanno nel pacchetto cifrato."""
import json
import subprocess
import sys
from pathlib import Path

azione, f = sys.argv[1], Path(sys.argv[2])
r = json.loads(f.read_text(encoding='utf-8'))
if azione == 'giorno':
    print(r['giorno'])
else:
    radice, out = Path(sys.argv[3]), Path(sys.argv[4])
    out.mkdir(parents=True, exist_ok=True)
    subprocess.run([sys.executable, '-m', 'pip', 'install', '-q', '-r', str(Path(__file__).with_name('requisiti_veloce.txt'))], check=True)
    if 'eventi' in r:
        (radice / 'scenario_richiesta.json').write_text(json.dumps({k: r[k] for k in ('titolo', 'inizio', 'minuti', 'eventi') if k in r}, ensure_ascii=False), encoding='utf-8')
        c = [sys.executable, '-X', 'utf8', 'G_modello_generale/strumento/sequenza.py', '--date', r['giorno'], '--scenario', 'scenario_richiesta.json',
             '--flussi', r.get('flussi', 4), '--station-profile', r.get('stazioni', 'centrale'), '--out', out.resolve()]
        with open(out / 'log.txt', 'w', encoding='utf-8') as log:
            esito = subprocess.run([str(x) for x in c], cwd=radice, stdout=log, stderr=subprocess.STDOUT).returncode
        tempi = {}
        if (out / 'sequenza.json').exists():
            d = json.loads((out / 'sequenza.json').read_text(encoding='utf-8'))
            tempi = dict(preparazione=d.get('preparazione'), stati=[[(x['passo'], x['pronto_dopo_s']) for x in s.get('orologi', [])] for s in d.get('stati', [])])
        print('fila di segnalazioni:', 'riuscita' if esito == 0 else 'NON RIUSCITA (dettagli nel pacchetto cifrato)', json.dumps(tempi, ensure_ascii=False))
        raise SystemExit(esito)
    c = [sys.executable, '-X', 'utf8', 'G_modello_generale/strumento/dal_vivo.py', '--date', r['giorno'], '--hour', r.get('ora', 8), '--minutes', r.get('minuti', 120),
         '--guasto', *r['guasto'], '--scenari', *r.get('scenari', [60, 180]), '--flussi', r.get('flussi', 5), '--station-profile', r.get('stazioni', 'centrale'),
         '--passo', r.get('passo_min', 10), '--out', out.resolve()]
    if r.get('posti'):
        c += ['--posti', r['posti']]
    if r.get('ripartizioni'):
        (radice / 'navette_richiesta.json').write_text(json.dumps(r['navette'], ensure_ascii=False), encoding='utf-8')
        c += ['--navette', 'navette_richiesta.json', '--ripartizioni', *r['ripartizioni']]
    with open(out / 'log.txt', 'w', encoding='utf-8') as log:
        esito = subprocess.run([str(x) for x in c], cwd=radice, stdout=log, stderr=subprocess.STDOUT).returncode
    tempi = {}
    if (out / 'scheda.json').exists():
        d = json.loads((out / 'scheda.json').read_text(encoding='utf-8'))
        tempi = dict(preparazione=d.get('preparazione'), orologi=[(x['passo'], x['pronto_dopo_s']) for x in d.get('orologi', [])], finita=d.get('finita'))
    print('strumento dal vivo:', 'riuscito' if esito == 0 else 'NON RIUSCITO (dettagli nel pacchetto cifrato)', json.dumps(tempi, ensure_ascii=False))
    raise SystemExit(esito)
