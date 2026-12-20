"""Prova con i mezzi che si riempiono: piano dei lavori ed esecuzione di uno (simulazione/capienza/<nome>.json).
  capienza.py piano RICHIESTA                        -> nome e matrice per GitHub Actions (una riga per prova e ripartizione)
  capienza.py esegui RICHIESTA K A RADICE OUT         -> G_modello_generale/capienza/prova_capienza.py, fino al tempo dato
  capienza.py continua RICHIESTA K A RADICE OUT PRIMA -> riprende dallo stato lasciato in PRIMA, se la prima parte non ha finito
Richiesta: {"descrizione", "giorno", "caso", "ora", "minuti", "passo_min", "prove": [colonne del file delle ipotesi, o "nessuna"],
"persone_senza_limite": colonna usata per le persone quando la prova è "nessuna", "budget_min": minuti di calcolo per parte,
"partenze": solo le prime partenze (0 o assente = tutte; una prova con meno partenze è l'inizio del calcolo intero),
"navette": percorsi e ipotesi dei bus sostitutivi (come navette_cavour_colosseo.json), "ripartizioni": [{"nome", "bus": {percorso: numero}}]
(una macchina per ogni prova e ripartizione; senza "ripartizioni" nessuna navetta), "motore": "veloce" = ricerche con il motore veloce
(--engine veloce; installa prima requisiti_veloce.txt): stessi numeri, prima}."""
import json
import shutil
import subprocess
import sys
from pathlib import Path

azione, f = sys.argv[1], Path(sys.argv[2])
r = json.loads(f.read_text(encoding='utf-8'))
if azione == 'piano':
    rip = r.get('ripartizioni') or [dict(nome='', bus={})]
    righe = [dict(k=k, a=a, nome=p + ('--' + x['nome'] if x['nome'] else ''), giorno=r['giorno']) for k, p in enumerate(r['prove']) for a, x in enumerate(rip)]
    if len({x['nome'] for x in righe}) != len(righe) or not 0 < len(righe) <= 256:
        raise SystemExit('prove o ripartizioni ripetute, o lavori non fra 1 e 256')
    if any(set(x['bus']) - set(r.get('navette', {}).get('percorsi', {})) for x in rip):
        raise SystemExit('una ripartizione usa un percorso che non è fra le navette')
    print(f"nome={f.stem}\nmatrice={json.dumps(righe)}")
else:
    prova, bus, radice, out = r['prove'][int(sys.argv[3])], (r.get('ripartizioni') or [dict(bus={})])[int(sys.argv[4])]['bus'], Path(sys.argv[5]), Path(sys.argv[6])
    prima = Path(sys.argv[7]) if azione == 'continua' else None
    letto = lambda d: json.loads((d / 'riepilogo.json').read_text(encoding='utf-8')) if (d / 'riepilogo.json').exists() else {}
    if prima and letto(prima).get('completa'):
        shutil.copytree(prima, out, dirs_exist_ok=True)
        print(f'prova {prova}: già completa nella prima parte')
        raise SystemExit(0)
    out.mkdir(parents=True, exist_ok=True)
    c = [sys.executable, 'G_modello_generale/capienza/prova_capienza.py', '--date', r['giorno'], '--case', r['caso'], '--hour', r.get('ora', 8), '--minutes', r.get('minuti', 120),
         '--step', r.get('passo_min', 10), '--prova', prova, '--fill', r.get('persone_senza_limite', ''), '--budget', r.get('budget_min', 280), '--departures', r.get('partenze', 0), '--out', out.resolve()]
    if r.get('motore') == 'veloce':
        subprocess.run([sys.executable, '-m', 'pip', 'install', '-q', '-r', str(Path(__file__).with_name('requisiti_veloce.txt'))], check=True)
        c += ['--engine', 'veloce']
    if bus:
        (radice / 'navette_richiesta.json').write_text(json.dumps(r['navette'], ensure_ascii=False), encoding='utf-8')
        c += ['--shuttles', 'navette_richiesta.json', '--allocation', ','.join(f'{n}={v}' for n, v in bus.items())]
    if prima and (prima / 'stato.pkl').exists():
        c += ['--resume', prima.resolve()]
    with open(out / 'log.txt', 'w', encoding='utf-8') as log:
        esito = subprocess.run([str(x) for x in c], cwd=radice, stdout=log, stderr=subprocess.STDOUT).returncode
    e = letto(out)
    print(f'prova {prova}, bus {bus}:', 'riuscita' if esito == 0 else 'NON RIUSCITA (dettagli nel pacchetto cifrato)',
          {x: e.get(x) for x in ('partenze_fatte', 'completa', 'ripresa', 'secondi_rete', 'secondi_base', 'secondi_totali', 'anticipi')},
          'giri e secondi per partenza:', [(p.get('giri'), p.get('secondi')) for p in e.get('per_partenza', [])])
    raise SystemExit(esito)
