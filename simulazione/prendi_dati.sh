#!/usr/bin/env bash
# Prepara la RADICE per una fetta (dentro GitHub Actions):
#   1. copia il codice (simulazione/codice);
#   2. scarica il pacchetto dati cifrato dal ramo dati-cloud, ne controlla le impronte SHA-256
#      (MANIFEST.txt) e lo decifra con ARCHIVE_KEY dentro la RADICE;
#   3. scarica dalla release static-gtfs l'orario scelto per GIORNO (delays_report.json), lo
#      decifra e controlla che l'impronta sia quella della copia locale usata in tesi
#      (statici_sha256.txt nel pacchetto). Se qualcosa non torna si ferma.
# Uso: bash simulazione/prendi_dati.sh RADICE GIORNO
set -euo pipefail
: "${ARCHIVE_KEY:?Manca il segreto ARCHIVE_KEY}"
RADICE=$1; GIORNO=$2
mkdir -p "$RADICE" ~/disd_data/static
cp -r simulazione/codice/. "$RADICE/"

T=$(mktemp -d)
git fetch -q --depth 1 origin dati-cloud
git archive FETCH_HEAD | tar -C "$T" -xf -
(cd "$T" && sha256sum -c --quiet MANIFEST.txt)
cat "$T"/dati_e5.tar.enc.part-* > "$T/dati_e5.tar.enc"
openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 -pass env:ARCHIVE_KEY -in "$T/dati_e5.tar.enc" -out "$T/dati_e5.tar"
echo "$(cat "$T/TAR_SHA256.txt")  $T/dati_e5.tar" | sha256sum -c --quiet
tar -C "$RADICE" -xf "$T/dati_e5.tar"
rm -rf "$T"

F=$(python3 -c "
import json, sys
r = json.load(open('$RADICE/D_previsione/results_giorni/$GIORNO/delays_report.json'))
print(r.get('static_used', {}).get('$GIORNO', {}).get('file') or 'rsm_static_gtfs_$GIORNO.zip')")
URL="https://github.com/${GITHUB_REPOSITORY}/releases/download/static-gtfs/$F.enc"
curl -sSfL -o "$RUNNER_TEMP/$F.enc" "$URL"
openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 -pass env:ARCHIVE_KEY -in "$RUNNER_TEMP/$F.enc" -out ~/disd_data/static/"$F"
ATTESA=$(awk -v f="$F" '{n = $2; sub(/^\*/, "", n)} n == f {print $1}' "$RADICE/statici_sha256.txt")
[ -n "$ATTESA" ] || { echo "impronta di $F assente in statici_sha256.txt"; exit 1; }
echo "$ATTESA  $HOME/disd_data/static/$F" | sha256sum -c --quiet
echo "dati pronti: pacchetto verificato, orario $F verificato"
