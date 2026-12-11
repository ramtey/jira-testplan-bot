#!/usr/bin/env bash
set -euo pipefail

# Record a web walkthrough without allowlisting `node`: the driver
# (web-record.cjs, beside this script) is fixed; the runner only writes steps.
#
#   web-record.sh <steps.json> <out.mp4>
#
# Writes <out.mp4> (H.264, 30fps, 1280 wide, silent AAC: same recipe as
# `video-tools.sh normalize … landscape`) and <out.mp4>.timing.json with each
# step's start second in the final video, for the ledger and narration.
# Exit 3 = a step failed: the video still holds everything up to the failure.
#
# Env (or qa-runner.env): UAT_WEB_STORAGE_STATE (signed-in session JSON),
#      UAT_WEB_ALLOWED_HOSTS (required: comma-separated hosts, *.example.com
#      wildcards), UAT_PLAYWRIGHT. The timing file is redacted (redact.cjs).
# Output must sit under UAT_EVIDENCE_ROOT (default ~/uat-walkthroughs).

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
# shellcheck source=qa-runner-env.sh
source "$HERE/qa-runner-env.sh"
ROOT="$(cd "${UAT_EVIDENCE_ROOT:-$HOME/uat-walkthroughs}" && pwd -P)"
STEPS="${1:-}"; OUT="${2:-}"
[[ -f "$STEPS" && "$OUT" == *.mp4 ]] || { echo "Usage: web-record.sh <steps.json> <out.mp4>" >&2; exit 1; }
OUTDIR="$(cd "$(dirname "$OUT")" 2>/dev/null && pwd -P)" || { echo "Error: $(dirname "$OUT") does not exist" >&2; exit 1; }
[[ "$OUTDIR/" == "$ROOT/"* ]] || { echo "Error: $OUT is outside $ROOT" >&2; exit 1; }
OUT="$OUTDIR/$(basename "$OUT")"

export UAT_WEB_STORAGE_STATE="${UAT_WEB_STORAGE_STATE:-}"
NODE="$(command -v node || echo /opt/homebrew/bin/node)"
FFMPEG="$(command -v ffmpeg || echo /opt/homebrew/bin/ffmpeg)"

TMP="$(mktemp -d "$OUTDIR/.web-record.XXXXXX")"
trap 'rm -rf "$TMP"' EXIT
set +e
"$NODE" "$HERE/web-record.cjs" "$STEPS" "$TMP" "$OUT.timing.json" < /dev/null
CODE=$?
set -e
shopt -s nullglob; WEBMS=("$TMP"/*.webm); shopt -u nullglob
WEBM="${WEBMS[0]:-}"
[[ -n "$WEBM" && -s "$WEBM" ]] || { echo "Error: the driver left no video (exit $CODE)" >&2; exit 1; }

"$FFMPEG" -nostdin -y -loglevel error -i "$WEBM" -f lavfi -i anullsrc=channel_layout=stereo:sample_rate=48000 \
  -map 0:v -map 1:a -shortest -vf "scale=1280:-2,fps=30" \
  -c:v libx264 -crf 28 -preset medium -pix_fmt yuv420p \
  -c:a aac -b:a 64k -movflags +faststart "$OUT"
[[ -s "$OUT" ]] || { echo "Error: $OUT is empty" >&2; exit 1; }
DUR="$(ffprobe -v error -show_entries format=duration -of csv=p=0 "$OUT" 2>/dev/null || echo '?')"
echo "recorded -> $OUT (${DUR}s, $(wc -c < "$OUT" | tr -d ' ') bytes); timing -> $OUT.timing.json"
[[ $CODE -eq 0 ]] || { echo "Error: a step failed (exit $CODE); see the last entry of $OUT.timing.json" >&2; exit "$CODE"; }
