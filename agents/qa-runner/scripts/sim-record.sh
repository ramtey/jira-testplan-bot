#!/usr/bin/env bash
set -euo pipefail

# Start and stop a simulator screen recording without allowlisting `kill`.
#
#   sim-record.sh start <udid> <out.mp4>
#   sim-record.sh stop  <out.mp4>
#
# SIGINT finalizes the file; SIGKILL corrupts it. The pid lives beside the
# output so stop never has to guess which process to signal, and never touches
# another session's recording (unlike the MCP's stop_recording, a killall).
# Output must sit under UAT_EVIDENCE_ROOT (default ~/uat-walkthroughs).

ROOT="$(cd "${UAT_EVIDENCE_ROOT:-$HOME/uat-walkthroughs}" && pwd -P)"

inside_root() {
  local dir
  dir="$(cd "$(dirname "$1")" 2>/dev/null && pwd -P)" || { echo "Error: $(dirname "$1") does not exist" >&2; return 1; }
  [[ "$dir/" == "$ROOT/"* ]] || { echo "Error: $1 is outside $ROOT" >&2; return 1; }
}

case "${1:-}" in
  start)
    UDID="${2:-}"; OUT="${3:-}"
    [[ "$UDID" =~ ^[0-9A-F-]{36}$ && -n "$OUT" ]] || { echo "Usage: sim-record.sh start <udid> <out.mp4>" >&2; exit 1; }
    inside_root "$OUT"
    if pgrep -f "simctl io $UDID recordVideo" >/dev/null; then
      echo "Error: a recording is already running on $UDID" >&2; exit 1
    fi
    xcrun simctl io "$UDID" recordVideo --codec h264 --mask black "$OUT" >"$OUT.log" 2>&1 &
    PID=$!
    echo "$PID" > "$OUT.pid"
    sleep 2
    kill -0 "$PID" 2>/dev/null || { echo "Error: recording exited at once:" >&2; cat "$OUT.log" >&2; rm -f "$OUT.pid"; exit 1; }
    echo "recording pid $PID -> $OUT"
    ;;
  stop)
    OUT="${2:-}"
    [[ -n "$OUT" ]] || { echo "Usage: sim-record.sh stop <out.mp4>" >&2; exit 1; }
    inside_root "$OUT"
    [[ -f "$OUT.pid" ]] || { echo "Error: no recording started for $OUT" >&2; exit 1; }
    PID="$(cat "$OUT.pid")"
    kill -INT "$PID" 2>/dev/null || { echo "Error: pid $PID is not running; the recording already ended" >&2; rm -f "$OUT.pid"; exit 1; }
    for _ in $(seq 1 30); do kill -0 "$PID" 2>/dev/null || break; sleep 0.5; done
    if kill -0 "$PID" 2>/dev/null; then echo "Error: pid $PID did not finish within 15s" >&2; exit 1; fi
    rm -f "$OUT.pid"
    [[ -s "$OUT" ]] || { echo "Error: $OUT is empty after stopping" >&2; cat "$OUT.log" >&2; exit 1; }
    echo "stopped; $(wc -c < "$OUT" | tr -d ' ') bytes in $OUT"
    ;;
  *) echo "Usage: sim-record.sh start <udid> <out.mp4> | stop <out.mp4>" >&2; exit 1 ;;
esac
