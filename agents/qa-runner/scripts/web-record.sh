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
#
# Never overwrites evidence: when <out.mp4>, its .timing.json or its .image.json
# already exists, it writes <name>-<YYYYmmddTHHMMSSZ>.mp4 (and its sidecars)
# instead. The path actually written is printed as `out: <path>` first and in
# the closing `recorded -> <path>` line: use that path, not the one you passed.
#
# Image check: just before and just after the recording it reads the deployed
# image of the app under test (the first `goto` host listed in
# QA_RUNNER_IMAGE_TARGETS; deployed-image.sh, from Grafana) and writes both reads, with timestamps, to <out.mp4>.image.json.
# It prints one of:
#   image check: unchanged (<image>)
#   image check: could not read (<reason>)   not configured, no token, Grafana
#                                            down: says nothing about the build
#   IMAGE CHANGED MID-RUN: <before> -> <after>
#
# Exit 3 = a step failed: the video still holds everything up to the failure.
# Exit 6 = IMAGE CHANGED MID-RUN: a different build was serving by the end, so
#          the run is not evidence for either build. The video and both image
#          reads are kept. Wins over exit 3 and over any later failure.
#
# Env (or qa-runner.env): UAT_WEB_STORAGE_STATE (signed-in session JSON),
#      UAT_WEB_ALLOWED_HOSTS (required: comma-separated hosts, *.example.com
#      wildcards), UAT_PLAYWRIGHT. The timing file is redacted (redact.cjs).
#      The image check's settings are listed in deployed-image.sh.
# Output must sit under UAT_EVIDENCE_ROOT (default ~/uat-walkthroughs).

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
# shellcheck source=qa-runner-env.sh
source "$HERE/qa-runner-env.sh"
ROOT="$(cd "${UAT_EVIDENCE_ROOT:-$HOME/uat-walkthroughs}" && pwd -P)"
STEPS="${1:-}"; OUT="${2:-}"
[[ -f "$STEPS" && "$OUT" == *.mp4 ]] || { echo "Usage: web-record.sh <steps.json> <out.mp4>" >&2; exit 1; }
command -v jq >/dev/null || { echo "Error: web-record.sh needs jq (brew install jq)" >&2; exit 1; }
OUTDIR="$(cd "$(dirname "$OUT")" 2>/dev/null && pwd -P)" || { echo "Error: $(dirname "$OUT") does not exist" >&2; exit 1; }
[[ "$OUTDIR/" == "$ROOT/"* ]] || { echo "Error: $OUT is outside $ROOT" >&2; exit 1; }
OUT="$OUTDIR/$(basename "$OUT")"
# A rerun never overwrites earlier evidence: take a timestamped name instead.
taken() { [[ -e "$1" || -e "$1.timing.json" || -e "$1.image.json" ]]; }
if taken "$OUT"; then
  STAMP="$(date -u +%Y%m%dT%H%M%SZ)"; BASE="${OUT%.mp4}"; OUT="$BASE-$STAMP.mp4"; N=2
  while taken "$OUT"; do OUT="$BASE-$STAMP-$N.mp4"; N=$((N + 1)); done
fi
echo "out: $OUT"

# The host whose deployed image is checked: the first goto host that has a
# target in QA_RUNNER_IMAGE_TARGETS (a sign-in page may come first), else the
# first goto host, which then reads as "could not read: no container configured".
TARGET_HOSTS=",$(printf '%s' "${QA_RUNNER_IMAGE_TARGETS:-}" | tr '[:upper:]' '[:lower:]' | tr -d '[:space:]' | sed -E 's/=[^,]*//g'),"
HOST=""
while IFS= read -r url; do
  h="${url#*://}"; h="${h%%[/?#]*}"; h="${h##*@}"; h="${h%%:*}"; h="$(printf '%s' "$h" | tr '[:upper:]' '[:lower:]')"
  [[ -n "$h" ]] || continue
  [[ -n "$HOST" ]] || HOST="$h"
  if [[ "$TARGET_HOSTS" == *",$h,"* ]]; then HOST="$h"; break; fi
done < <(jq -r '.[] | objects | .goto? // empty | strings' "$STEPS" 2>/dev/null || true)
read_image() {
  if [[ -z "$HOST" ]]; then
    jq -cn --arg at "$(date -u +%Y-%m-%dT%H:%M:%SZ)" '{ok:false, host:"", target:"", error:"the steps open no URL", read_at:$at}'
  else
    bash "$HERE/deployed-image.sh" "$HOST" 2>/dev/null \
      || jq -cn --arg host "$HOST" --arg at "$(date -u +%Y-%m-%dT%H:%M:%SZ)" '{ok:false, host:$host, target:"", error:"deployed-image.sh failed", read_at:$at}'
  fi
}
IMAGE_BEFORE="$(read_image)"

export UAT_WEB_STORAGE_STATE="${UAT_WEB_STORAGE_STATE:-}"
NODE="$(command -v node || echo /opt/homebrew/bin/node)"
FFMPEG="$(command -v ffmpeg || echo /opt/homebrew/bin/ffmpeg)"

TMP="$(mktemp -d "$OUTDIR/.web-record.XXXXXX")"
VERDICT=""
# Once the build is known to have changed, every failing exit is exit 6: a
# broken transcode must not hide that the take was on the wrong build.
# shellcheck disable=SC2329  # run by the EXIT trap below
on_exit() {
  local rc=$?
  rm -rf "$TMP"
  if [[ "$VERDICT" == changed && $rc -ne 0 ]]; then exit 6; fi
  exit "$rc"
}
trap on_exit EXIT
set +e
"$NODE" "$HERE/web-record.cjs" "$STEPS" "$TMP" "$OUT.timing.json" < /dev/null
CODE=$?
set -e
IMAGE_AFTER="$(read_image)"
# unchanged only when both reads worked and found the same images.
IMAGE_JSON="$(jq -n --argjson b "$IMAGE_BEFORE" --argjson a "$IMAGE_AFTER" '
  {host: ($b.host // $a.host), before: $b, after: $a,
   verdict: (if ($b.ok and $a.ok) then (if $b.images == $a.images then "unchanged" else "changed" end)
             else "could not read" end)}')"
printf '%s\n' "$IMAGE_JSON" > "$OUT.image.json"
VERDICT="$(jq -r .verdict <<< "$IMAGE_JSON")"
case "$VERDICT" in
  unchanged) IMAGE_LINE="image check: unchanged ($(jq -r .after.image <<< "$IMAGE_JSON"))" ;;
  changed) IMAGE_LINE="IMAGE CHANGED MID-RUN: $(jq -r '.before.image + " -> " + .after.image' <<< "$IMAGE_JSON")" ;;
  *) IMAGE_LINE="image check: could not read ($(jq -r '[.before, .after | select(.ok | not) | .error] | unique | join("; ")' <<< "$IMAGE_JSON"))" ;;
esac
echo "$IMAGE_LINE"
shopt -s nullglob; WEBMS=("$TMP"/*.webm); shopt -u nullglob
WEBM="${WEBMS[0]:-}"
[[ -n "$WEBM" && -s "$WEBM" ]] || { echo "Error: the driver left no video (exit $CODE)" >&2; exit 1; }

"$FFMPEG" -nostdin -y -loglevel error -i "$WEBM" -f lavfi -i anullsrc=channel_layout=stereo:sample_rate=48000 \
  -map 0:v -map 1:a -shortest -vf "scale=1280:-2,fps=30" \
  -c:v libx264 -crf 28 -preset medium -pix_fmt yuv420p \
  -c:a aac -b:a 64k -movflags +faststart "$OUT"
[[ -s "$OUT" ]] || { echo "Error: $OUT is empty" >&2; exit 1; }
DUR="$(ffprobe -v error -show_entries format=duration -of csv=p=0 "$OUT" 2>/dev/null || echo '?')"
echo "recorded -> $OUT (${DUR}s, $(wc -c < "$OUT" | tr -d ' ') bytes); timing -> $OUT.timing.json; image -> $OUT.image.json"
[[ $CODE -eq 0 ]] || echo "Error: a step failed (exit $CODE); see the last entry of $OUT.timing.json" >&2
if [[ "$VERDICT" == changed ]]; then
  echo "$IMAGE_LINE: this run is not evidence for either build; rerun once the target is stable (see $OUT.image.json)" >&2
  exit 6
fi
exit "$CODE"
