#!/usr/bin/env bash
set -euo pipefail

usage() {
  echo "Usage: $0 <walkthrough-dir>"
  echo ""
  echo "Deterministic capture checks for a UAT walkthrough directory."
  echo "Reports zero-byte files and byte-identical duplicate groups."
  echo "Exits 1 when anything needs the agent's attention."
  exit 1
}

[[ $# -ne 1 ]] && usage
DIR="${1%/}"

[[ -d "$DIR" ]] || { echo "FAIL: $DIR does not exist"; exit 1; }

shopt -s nullglob
PNGS=("$DIR"/*.png)
shopt -u nullglob

if [[ ${#PNGS[@]} -eq 0 ]]; then
  echo "FAIL: no PNGs in $DIR"
  exit 1
fi

echo "captures: ${#PNGS[@]}"

PROBLEMS=0

EMPTY=()
for f in "${PNGS[@]}"; do
  [[ -s "$f" ]] || EMPTY+=("$f")
done

if [[ ${#EMPTY[@]} -gt 0 ]]; then
  echo ""
  echo "ZERO-BYTE (invalid, re-shoot):"
  printf '  %s\n' "${EMPTY[@]}"
  PROBLEMS=1
fi

DUPES=$(md5sum "${PNGS[@]}" | awk '{h=$1; $1=""; sub(/^ +/,""); m[h]=m[h]"\n  "$0; c[h]++} END {for (k in c) if (c[k]>1) print "hash "k":"m[k]}')

if [[ -n "$DUPES" ]]; then
  echo ""
  echo "BYTE-IDENTICAL GROUPS (capture-timing failure unless the case genuinely expects an unchanged screen):"
  echo "$DUPES"
  PROBLEMS=1
fi

if [[ $PROBLEMS -eq 0 ]]; then
  echo "OK: no zero-byte files, no duplicate groups"
  echo "Still owed: filename-vs-content review on state-transition captures only."
  exit 0
fi

echo ""
echo "Resolve every group above before marking any case PASS."
exit 1
