#!/usr/bin/env bash
# Read the deployed image of the app behind a web host, from Grafana.
#
#   deployed-image.sh <host>
#
# Prints one JSON line and exits 0 either way; the caller reads "ok":
#   {"ok":true,"host":..,"target":"cluster/namespace/container","images":[..],"image":"..","read_at":".."}
#   {"ok":false,"host":..,"target":..,"error":"..","read_at":".."}
# "ok":false means the image could NOT be read (no target configured, no token,
# Grafana unreachable or no series). It never means "unchanged".
#
# The image is the `image` label of kube_pod_container_info, queried through
# Grafana's datasource proxy. During a rollout two images can be live at once:
# "images" lists every distinct one, "image" joins them with ", ".
#
# Env (or qa-runner.env):
#   QA_RUNNER_GRAFANA_URL            https://grafana.example.com
#   QA_RUNNER_GRAFANA_PROM_UID       the Prometheus datasource's uid
#   QA_RUNNER_GRAFANA_TOKEN_KEYCHAIN Keychain service holding a viewer service-account
#                                    token (read with `security -w`), or
#   QA_RUNNER_GRAFANA_TOKEN_FILE     a file holding it (wins when both are set)
#   QA_RUNNER_IMAGE_TARGETS          host=cluster/namespace/container, comma-separated
#                                    (namespace/container when there is one cluster)
# The token travels file/Keychain -> printf (a builtin) -> curl --config on
# stdin: never in argv, never printed.
set -euo pipefail
set +x

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
# shellcheck source=qa-runner-env.sh
source "$HERE/qa-runner-env.sh"

HOST="$(printf '%s' "${1:-}" | tr '[:upper:]' '[:lower:]')"
[[ -n "$HOST" ]] || { echo "Usage: deployed-image.sh <host>" >&2; exit 1; }
command -v jq >/dev/null || { echo "deployed-image.sh: needs jq" >&2; exit 1; }
NOW() { date -u +%Y-%m-%dT%H:%M:%SZ; }
TARGET=""

fail() {
  jq -cn --arg host "$HOST" --arg target "$TARGET" --arg error "$1" --arg at "$(NOW)" \
    '{ok:false, host:$host, target:$target, error:$error, read_at:$at}'
  exit 0
}

IFS=',' read -r -a PAIRS <<< "${QA_RUNNER_IMAGE_TARGETS:-}"
for pair in ${PAIRS[@]+"${PAIRS[@]}"}; do
  pair="${pair//[[:space:]]/}"
  [[ "$(printf '%s' "${pair%%=*}" | tr '[:upper:]' '[:lower:]')" == "$HOST" ]] && TARGET="${pair#*=}"
done
[[ -n "$TARGET" ]] || fail "no container configured for $HOST (QA_RUNNER_IMAGE_TARGETS)"
[[ "$TARGET" =~ ^[A-Za-z0-9._/-]+$ ]] || fail "bad target '$TARGET' for $HOST"

IFS='/' read -r -a PARTS <<< "$TARGET"
case ${#PARTS[@]} in
  3) SEL="cluster=\"${PARTS[0]}\",namespace=\"${PARTS[1]}\",container=\"${PARTS[2]}\"" ;;
  2) SEL="namespace=\"${PARTS[0]}\",container=\"${PARTS[1]}\"" ;;
  *) fail "bad target '$TARGET' for $HOST: want cluster/namespace/container" ;;
esac

URL="${QA_RUNNER_GRAFANA_URL:-}"; UID_="${QA_RUNNER_GRAFANA_PROM_UID:-}"
[[ -n "$URL" && -n "$UID_" ]] || fail "QA_RUNNER_GRAFANA_URL and QA_RUNNER_GRAFANA_PROM_UID are not set"

TOKEN=""
if [[ -n "${QA_RUNNER_GRAFANA_TOKEN_FILE:-}" ]]; then
  [[ -r "$QA_RUNNER_GRAFANA_TOKEN_FILE" ]] || fail "token file QA_RUNNER_GRAFANA_TOKEN_FILE is not readable"
  TOKEN="$(tr -d '\r\n' < "$QA_RUNNER_GRAFANA_TOKEN_FILE")"
elif [[ -n "${QA_RUNNER_GRAFANA_TOKEN_KEYCHAIN:-}" ]]; then
  TOKEN="$(security find-generic-password -s "$QA_RUNNER_GRAFANA_TOKEN_KEYCHAIN" -w 2>/dev/null | tr -d '\r\n')" || TOKEN=""
fi
[[ -n "$TOKEN" ]] || fail "no Grafana token (QA_RUNNER_GRAFANA_TOKEN_FILE or QA_RUNNER_GRAFANA_TOKEN_KEYCHAIN)"
[[ "$TOKEN" != *[\"\\]* ]] || fail "the Grafana token holds a quote or backslash"

BODY="$(mktemp)"; trap 'rm -f "$BODY"' EXIT
set +e
CODE="$(printf 'header = "Authorization: Bearer %s"\n' "$TOKEN" | curl -sS -G --config - -m 20 -o "$BODY" -w '%{http_code}' \
  "${URL%/}/api/datasources/proxy/uid/$UID_/api/v1/query" \
  --data-urlencode "query=kube_pod_container_info{$SEL}" 2>/dev/null)"
RC=$?
set -e
unset TOKEN
[[ $RC -eq 0 ]] || fail "Grafana unreachable (curl exit $RC)"
[[ "$CODE" == 200 ]] || fail "Grafana answered HTTP $CODE"
IMAGES="$(jq -c '[.data.result[]?.metric.image // empty] | unique' "$BODY" 2>/dev/null)" \
  || fail "Grafana's answer was not a Prometheus result"
[[ "$IMAGES" != "[]" ]] || fail "no kube_pod_container_info series for {$SEL}"
# A two-part target has no cluster filter: if it matches pods in several
# clusters, another environment's deploy would read as a change here.
CLUSTERS="$(jq -r '[.data.result[]?.metric.cluster // empty] | unique | join(", ")' "$BODY")"
[[ "$CLUSTERS" != *,* ]] || fail "{$SEL} matches several clusters ($CLUSTERS): name one as cluster/namespace/container"

jq -cn --arg host "$HOST" --arg target "$TARGET" --argjson images "$IMAGES" --arg at "$(NOW)" \
  '{ok:true, host:$host, target:$target, images:$images, image:($images | join(", ")), read_at:$at}'
