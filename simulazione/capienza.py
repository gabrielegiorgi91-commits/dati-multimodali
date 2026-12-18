"""Prova con i mezzi che si riempiono: piano dei lavori ed esecuzione di uno (simulazione/capienza/<nome>.json).
  capienza.py piano RICHIESTA                      -> nome e matrice per GitHub Actions (una riga per prova)
  capienza.py esegui RICHIESTA K RADICE OUT         -> G_modello_generale/capienza/prova_capienza.py, fino al tempo dato
  capienza.py continua RICHIESTA K RADICE OUT PRIMA -> riprende dallo stato lasciato in PRIMA, se la prima parte non ha finito
Richiesta: {"descrizione", "giorno", "caso", "ora", "minuti", "passo_min", "prove": [colonne del file delle ipotesi, o "nessuna"],
"persone_senza_limite": colonna usata per le persone quando la prova è "nessuna", "budget_min": minuti di calcolo per parte,
"partenze": solo le prime partenze (0 o assente = tutte; una prova con meno partenze è l'inizio del calcolo intero)}."""
import json
import shutil
import subprocess
import sys
from pathlib import Path

azione, f = sys.argv[1], Path(sys.argv[2])
r = json.loads(f.read_text(encoding='utf-8'))
if azione == 'piano':
    if len(set(r['prove'])) != len(r['prove']) or not 0 < len(r['prove']) <= 12:
        raise SystemExit('prove ripetute, o non fra 1 e 12')
    print(f"nome={f.stem}\nmatrice={json.dumps([dict(k=k, prova=p, giorno=r['giorno']) for k, p in enumerate(r['prove'])])}")
else:
    prova, radice, out = r['prove'][int(sys.argv[3])], Path(sys.argv[4]), Path(sys.argv[5])
    prima = Path(sys.argv[6]) if azione == 'continua' else None
    letto = lambda d: json.loads((d / 'riepilogo.json').read_text(encoding='utf-8')) if (d / 'riepilogo.json').exists() else {}
    if prima and letto(prima).get('completa'):
        shutil.copytree(prima, out, dirs_exist_ok=True)
        print(f'prova {prova}: già completa nella prima parte')
        raise SystemExit(0)
    out.mkdir(parents=True, exist_ok=True)
    c = [sys.executable, 'G_modello_generale/capienza/prova_capienza.py', '--date', r['giorno'], '--case', r['caso'], '--hour', r.get('ora', 8), '--minutes', r.get('minuti', 120),
         '--step', r.get('passo_min', 10), '--prova', prova, '--fill', r.get('persone_senza_limite', ''), '--budget', r.get('budget_min', 280), '--departures', r.get('partenze', 0), '--out', out.resolve()]
    if prima and (prima / 'stato.pkl').exists():
        c += ['--resume', prima.resolve()]
    with open(out / 'log.txt', 'w', encoding='utf-8') as log:
        esito = subprocess.run([str(x) for x in c], cwd=radice, stdout=log, stderr=subprocess.STDOUT).returncode
    e = letto(out)
    print(f'prova {prova}:', 'riuscita' if esito == 0 else 'NON RIUSCITA (dettagli nel pacchetto cifrato)',
          {x: e.get(x) for x in ('partenze_fatte', 'completa', 'ripresa', 'secondi_rete', 'secondi_base', 'secondi_totali', 'anticipi')},
          'giri e secondi per partenza:', [(p.get('giri'), p.get('secondi')) for p in e.get('per_partenza', [])])
    raise SystemExit(esito)
