"""Catalogo delle interruzioni: piano dei lavori ed esecuzione di uno (simulazione/catalogo/<nome>.json).
  catalogo.py piano RICHIESTA                     -> nome e matrice per GitHub Actions (una riga per prova e fetta)
  catalogo.py esegui RICHIESTA PROVA K RADICE OUT  -> G_modello_generale/src/catalogo.py
Richiesta: {"descrizione", "prove": [{"nome", "giorno", "ora", "minuti", "raggio_m", "cambio_treni_s", "stazioni", "campione",
"includi", "insieme", "controlli", "macchine"}]}; "campione" vuoto, niente "includi" e niente "insieme" = catalogo intero;
"insieme": ["idA++idB", ...] = quei casi chiusi nello stesso momento; "linee": [id di linea] = linee intere ferme (casi "linea|<id>");
"a_tappe": true = un caso alla volta con tutti i processi, prima le zone più colpite, con i tempi della risposta.
"confronto_motori": true = non il catalogo ma il confronto fra il motore veloce e quello attuale (G_modello_generale/motore_veloce/confronto.py):
gli stessi casi, da tutte le zone divise fra le macchine; "zone": N = solo le prime N zone di ogni macchina. Installa prima requisiti_veloce.txt (numba).
"motore": "veloce" = il catalogo calcolato con il motore veloce (--engine veloce): stessi numeri, prima. Installa anch'esso requisiti_veloce.txt."""
import json
import subprocess
import sys
from pathlib import Path

azione, f = sys.argv[1], Path(sys.argv[2])
prove = json.loads(f.read_text(encoding='utf-8'))['prove']
if azione == 'piano':
    if len({p['nome'] for p in prove}) != len(prove):
        raise SystemExit('nomi di prova ripetuti')
    righe = [dict(prova=i, nome=p['nome'], giorno=p['giorno'], k=k) for i, p in enumerate(prove) for k in range(p.get('macchine', 1))]
    if not 0 < len(righe) <= 256:
        raise SystemExit(f'{len(righe)} lavori: devono essere da 1 a 256')
    print(f'nome={f.stem}\nmatrice={json.dumps(righe)}')
else:
    p, k, radice, out = prove[int(sys.argv[3])], int(sys.argv[4]), Path(sys.argv[5]), Path(sys.argv[6])
    out.mkdir(parents=True, exist_ok=True)
    motori = bool(p.get('confronto_motori'))
    veloce = p.get('motore') == 'veloce'
    if motori or veloce:
        subprocess.run([sys.executable, '-m', 'pip', 'install', '-q', '-r', str(Path(__file__).with_name('requisiti_veloce.txt'))], check=True)
    c = [sys.executable, 'G_modello_generale/motore_veloce/confronto.py' if motori else 'G_modello_generale/src/catalogo.py', '--date', p['giorno'], '--hour', p['ora'], '--minutes', p['minuti'], '--radius', p.get('raggio_m', 400),
         '--rail-change', p.get('cambio_treni_s', 300), '--station-profile', p.get('stazioni', 'centrale'), '--slice', f"{k}/{p.get('macchine', 1)}",
         '--sample=' + p.get('campione', ''), '--out', out.resolve()]
    c += ['--zones', p.get('zone', 0)] if motori else ['--check', p.get('controlli', 0)]
    if p.get('includi'):
        c += ['--include', *p['includi']]
    if p.get('insieme'):
        c += ['--together', *p['insieme']]
    if p.get('linee'):
        c += ['--lines', *p['linee']]
    if p.get('a_tappe'):
        c += ['--stages']
    if veloce and not motori:
        c += ['--engine', 'veloce']
    with open(out / 'log.txt', 'w', encoding='utf-8') as log:
        esito = subprocess.run([str(x) for x in c], cwd=radice, stdout=log, stderr=subprocess.STDOUT).returncode
    r = json.loads((out / 'corsa.json').read_text(encoding='utf-8')) if (out / 'corsa.json').exists() else {}
    print(f"prova {p['nome']}, fetta {k}:", 'riuscita' if esito == 0 else 'NON RIUSCITA (dettagli nel pacchetto cifrato)',
          {x: r.get(x) for x in (('compilato', 'zone_di_partenza', 'ricerche', 'confronti', 'arrivi_diversi', 'percorsi_diversi', 'secondi_attuale', 'secondi_nuovo', 'secondi_confronto')
                                 if motori else ('casi', 'secondi_base', 'secondi_casi', 'secondi_di_calcolo', 'anticipi', 'diverse'))})
    raise SystemExit(esito)
