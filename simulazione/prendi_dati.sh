#!/usr/bin/env bash
# Prepara la RADICE per una fetta (dentro GitHub Actions):
#   1. copia il codice (simulazione/codice);
#   2. scarica il pacchetto dati cifrato dal ramo dati-cloud, ne controlla le impronte SHA-256
#      (MANIFEST.txt) e lo decifra con ARCHIVE_KEY dentro la RADICE;
#   3. scarica dalla release static-gtfs l'orario scelto per GIORNO (delays_report.json), lo
#      decifra e controlla che l'impronta sia quella della copia locale usata in tesi
#      (statici_sha256.txt nel pacchetto). Se qualcosa non torna si ferma.
# Uso: bash simulazione/prendi_dati.sh RICHIESTA RADICE GIORNO
set -euo pipefail
: "${ARCHIVE_KEY:?Manca il segreto ARCHIVE_KEY}"
RICHIESTA=$1; RADICE=$2; GIORNO=$3
CARTELLA_D=$(python3 simulazione/piano.py "$RICHIESTA" --cartella-d "$GIORNO")
mkdir -p "$RADICE" ~/disd_data/static
cp -r simulazione/codice/. "$RADICE/"

T=$(mktemp -d)
for i in 1 2 3 4 5; do git fetch -q --depth 1 origin dati-cloud && break; [ $i = 5 ] && exit 1; sleep $((i * 15)); done
git archive FETCH_HEAD | tar -C "$T" -xf -
(cd "$T" && sha256sum -c --quiet MANIFEST.txt)
cat "$T"/dati_e5.tar.enc.part-* > "$T/dati_e5.tar.enc"
openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 -pass env:ARCHIVE_KEY -in "$T/dati_e5.tar.enc" -out "$T/dati_e5.tar"
echo "$(cat "$T/TAR_SHA256.txt")  $T/dati_e5.tar" | sha256sum -c --quiet
tar -C "$RADICE" -xf "$T/dati_e5.tar"
rm -rf "$T"

# orario scelto dal delays_report.json della cartella D; senza report, quello del giorno stesso (come il simulatore)
F=$(python3 -c '
import json, sys
from pathlib import Path
p, g = Path(sys.argv[1]), sys.argv[2]
r = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
print(r.get("static_used", {}).get(g, {}).get("file") or f"rsm_static_gtfs_{g}.zip")
' "$RADICE/$CARTELLA_D/delays_report.json" "$GIORNO")
URL="https://github.com/${GITHUB_REPOSITORY}/releases/download/static-gtfs/$F.enc"
curl -sSfL --retry 6 --retry-delay 10 --retry-all-errors -o "$RUNNER_TEMP/$F.enc" "$URL"
openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 -pass env:ARCHIVE_KEY -in "$RUNNER_TEMP/$F.enc" -out ~/disd_data/static/"$F"
ATTESA=$(awk -v f="$F" '{n = $2; sub(/^\*/, "", n)} n == f {print $1}' "$RADICE/statici_sha256.txt")
[ -n "$ATTESA" ] || { echo "impronta di $F assente in statici_sha256.txt"; exit 1; }
echo "$ATTESA  $HOME/disd_data/static/$F" | sha256sum -c --quiet
# rete multimodale: orari Cotral (release static-gtfs) e Trenitalia (nel pacchetto) del GIORNO, stesse impronte
if python3 -c 'import json,sys; sys.exit(not json.load(open(sys.argv[1], encoding="utf-8")).get("multimodale"))' "$RICHIESTA"; then
  for F in $(awk -v g="$GIORNO" '$1 == g {print $2}' "$RADICE/statici_modi.txt"); do
    if [ -f "$RADICE/statici/$F" ]; then cp "$RADICE/statici/$F" ~/disd_data/static/"$F"; else
      curl -sSfL --retry 6 --retry-delay 10 --retry-all-errors -o "$RUNNER_TEMP/$F.enc" "https://github.com/${GITHUB_REPOSITORY}/releases/download/static-gtfs/$F.enc"
      openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 -pass env:ARCHIVE_KEY -in "$RUNNER_TEMP/$F.enc" -out ~/disd_data/static/"$F"
    fi
    ATTESA=$(awk -v f="$F" '$2 == f {print $1}' "$RADICE/statici_sha256.txt")
    [ -n "$ATTESA" ] || { echo "impronta di $F assente"; exit 1; }
    echo "$ATTESA  $HOME/disd_data/static/$F" | sha256sum -c --quiet
  done
  echo "orari degli altri modi verificati"
fi
echo "dati pronti: pacchetto verificato, orario $F verificato"
