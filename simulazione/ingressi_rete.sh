#!/usr/bin/env bash
# Ingressi della rete generale: codice, pacchetto cifrato (ramo dati-rete) e orari (release static-gtfs), con impronte SHA-256.
# Uso: bash simulazione/ingressi_rete.sh RADICE GIORNO...    (variabili: ARCHIVE_KEY, GITHUB_REPOSITORY, RUNNER_TEMP)
set -euo pipefail
R=$1; shift
mkdir -p "$R" "$RUNNER_TEMP/ramo" ~/disd_data/static
cp -r simulazione/codice/. "$R/"
git fetch -q --depth 1 origin dati-rete
git archive FETCH_HEAD | tar -C "$RUNNER_TEMP/ramo" -xf -
(cd "$RUNNER_TEMP/ramo" && sha256sum -c --quiet MANIFEST.txt)
openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 -pass env:ARCHIVE_KEY -in "$RUNNER_TEMP/ramo/dati_rete.tar.enc" | tar -C "$R" -xf -
for g in "$@"; do
  grep -q "^$g " "$R/statici_rete.txt" || { echo "giorno $g assente nel pacchetto"; exit 1; }
  while read -r _ s h; do
    d="$HOME/disd_data/static/$s"
    if [ -f "$R/statici/$s" ]; then cp "$R/statici/$s" "$d"; elif [ ! -f "$d" ]; then
      curl -sSfL --connect-timeout 20 --speed-limit 100000 --speed-time 30 --retry 8 --retry-delay 5 --retry-all-errors \
        -o "$RUNNER_TEMP/s.enc" "https://github.com/${GITHUB_REPOSITORY}/releases/download/static-gtfs/$s.enc"
      openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 -pass env:ARCHIVE_KEY -in "$RUNNER_TEMP/s.enc" -out "$d"
    fi
    echo "$h  $d" | sha256sum -c --quiet
  done < <(grep "^$g " "$R/statici_rete.txt")
done
echo "ingressi verificati"
