#!/usr/bin/env bash
# Cifra i file indicati (AES-256-CBC, chiave derivata con PBKDF2 dal segreto
# ARCHIVE_KEY) e li carica come asset della release indicata.
# Nessun dato in chiaro viene pubblicato: nel repository restano solo i manifest
# (metadati: istanti, esiti HTTP, dimensioni, impronte).
#
# Uso:  collector/publish.sh <tag-release> <file> [<file> ...]
# Decifratura (in locale):
#   openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 -pass pass:LA_CHIAVE -in X.enc -out X
set -euo pipefail
: "${ARCHIVE_KEY:?Manca il segreto ARCHIVE_KEY (Settings > Secrets and variables > Actions)}"
TAG="$1"; shift
[ "$#" -gt 0 ] || { echo "Nessun file da pubblicare"; exit 0; }
enc=()
for f in "$@"; do
  openssl enc -aes-256-cbc -pbkdf2 -iter 200000 -salt -pass env:ARCHIVE_KEY -in "$f" -out "$f.enc"
  enc+=("$f.enc")
done
if ! gh release view "$TAG" >/dev/null 2>&1; then
  gh release create "$TAG" --title "$TAG" \
     --notes "Archivi cifrati (AES-256) della raccolta dati per la tesi Master DISD. Fonti: Roma Servizi per la Mobilita', Cotral, Trenitalia/ViaggiaTreno; Helsingin seudun liikenne HSL (CC BY 4.0); BusOne (dati ANM e Cotral)." \
  || sleep 5   # un altro workflow puo' averla creata nello stesso momento
fi
gh release upload "$TAG" "${enc[@]}" --clobber
echo "Pubblicati ${#enc[@]} file cifrati in $TAG"
