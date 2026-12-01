#!/usr/bin/env bash
# Copia i manifest CSV (solo metadati) in manifests/<giorno UTC>/ e li committa.
# Uso:  collector/commit_manifests.sh <file.csv> [...]
set -uo pipefail
[ "$#" -gt 0 ] || exit 0
DAY="$(date -u +%Y-%m-%d)"
mkdir -p "manifests/$DAY"
cp "$@" "manifests/$DAY/"
git config user.name "github-actions[bot]"
git config user.email "41898341+github-actions[bot]@users.noreply.github.com"
git add manifests
git commit -q -m "manifest $DAY $(basename "$1")" || exit 0
for i in 1 2 3 4 5; do
  git pull -q --rebase && git push -q && exit 0
  sleep $((RANDOM % 10 + 3))
done
echo "Impossibile salvare i manifest dopo 5 tentativi" >&2
exit 1
