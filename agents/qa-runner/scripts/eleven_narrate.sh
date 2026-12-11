#!/usr/bin/env bash
# Usage: eleven_narrate.sh <slides.tsv> <images-dir> <out.mp4>
# slides.tsv rows: NN<TAB>caption<TAB>narration ; images-dir holds NN-*.png
set -euo pipefail
: "${ELEVENLABS_API_KEY:?set ELEVENLABS_API_KEY}"
voice="${ELEVENLABS_VOICE_ID:-nPczCjzI2devNBz1zQrb}"  # Brian (male narrator)
tsv=$1; imgs=$2; out=$3
work=$(mktemp -d); here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
: > "$work/concat.txt"
while IFS=$'\t' read -r n cap narr; do
  python3 "$here/frame.py" "$(ls "$imgs"/"$n"-*.png)" "$cap" "$work/$n.png"
  body=$(python3 -c 'import json,sys; print(json.dumps({"text":sys.argv[1],"model_id":"eleven_multilingual_v2"}))' "$narr")
  code=$(curl -s -m 60 -o "$work/$n.mp3" -w '%{http_code}' -X POST \
    "https://api.elevenlabs.io/v1/text-to-speech/$voice?output_format=mp3_44100_128" \
    -H "xi-api-key: $ELEVENLABS_API_KEY" -H "Content-Type: application/json" -d "$body")
  if [[ $code != 200 ]]; then echo "ElevenLabs HTTP $code on slide $n: $(head -c 300 "$work/$n.mp3")" >&2; exit 1; fi
  d=$(ffprobe -v error -show_entries format=duration -of csv=p=0 "$work/$n.mp3")
  t=$(python3 -c "print(max(3.5,$d+1.0))")
  ffmpeg -nostdin -loglevel error -y -loop 1 -i "$work/$n.png" -i "$work/$n.mp3" -af apad -t "$t" \
    -vf format=yuv420p -r 30 -c:v libx264 -c:a aac -ar 44100 -ac 1 "$work/$n.mp4"
  echo "file '$work/$n.mp4'" >> "$work/concat.txt"
done < "$tsv"
ffmpeg -nostdin -loglevel error -y -f concat -safe 0 -i "$work/concat.txt" -c copy "$out"
rm -rf "$work"
echo "wrote $out"
