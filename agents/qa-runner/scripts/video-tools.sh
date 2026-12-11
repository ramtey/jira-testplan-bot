#!/usr/bin/env bash
set -euo pipefail

# The ffmpeg steps the runner needs, without allowlisting ffmpeg itself (which
# can overwrite any file). Every output must sit under UAT_EVIDENCE_ROOT.
#
#   video-tools.sh normalize <in> <out.mp4> portrait|landscape
#   video-tools.sh contact-sheet <in.mp4> <out.png>      frame i = 10*i seconds
#   video-tools.sh volume <in.mp4>                        prints max_volume

ROOT="$(cd "${UAT_EVIDENCE_ROOT:-$HOME/uat-walkthroughs}" && pwd -P)"

inside_root() {
  local dir
  dir="$(cd "$(dirname "$1")" 2>/dev/null && pwd -P)" || { echo "Error: $(dirname "$1") does not exist" >&2; return 1; }
  [[ "$dir/" == "$ROOT/"* ]] || { echo "Error: $1 is outside $ROOT" >&2; return 1; }
}

case "${1:-}" in
  normalize)
    IN="${2:-}"; OUT="${3:-}"; ORIENT="${4:-}"
    case "$ORIENT" in portrait) SCALE="scale=-2:1280" ;; landscape) SCALE="scale=1280:-2" ;;
      *) echo "Usage: video-tools.sh normalize <in> <out.mp4> portrait|landscape" >&2; exit 1 ;; esac
    inside_root "$OUT"
    ffmpeg -nostdin -y -loglevel error -i "$IN" -f lavfi -i anullsrc=channel_layout=stereo:sample_rate=48000 \
      -map 0:v -map 1:a -shortest -vf "$SCALE,fps=30" \
      -c:v libx264 -crf 28 -preset medium -pix_fmt yuv420p \
      -c:a aac -b:a 64k -movflags +faststart "$OUT"
    [[ -s "$OUT" ]] || { echo "Error: $OUT is empty" >&2; exit 1; }
    echo "normalized -> $OUT ($(wc -c < "$OUT" | tr -d ' ') bytes)"
    ;;
  contact-sheet)
    IN="${2:-}"; OUT="${3:-}"
    [[ -n "$IN" && -n "$OUT" ]] || { echo "Usage: video-tools.sh contact-sheet <in.mp4> <out.png>" >&2; exit 1; }
    inside_root "$OUT"
    ffmpeg -nostdin -y -loglevel error -i "$IN" -vf "fps=1/10,scale=110:-1,tile=12x6" -frames:v 1 "$OUT"
    echo "contact sheet -> $OUT"
    ;;
  volume)
    IN="${2:-}"
    [[ -n "$IN" ]] || { echo "Usage: video-tools.sh volume <in.mp4>" >&2; exit 1; }
    ffmpeg -nostdin -i "$IN" -af volumedetect -vn -f null - 2>&1 | grep -E "max_volume|mean_volume" \
      || { echo "Error: no audio stream in $IN" >&2; exit 1; }
    ;;
  *) echo "Usage: video-tools.sh normalize|contact-sheet|volume ..." >&2; exit 1 ;;
esac
