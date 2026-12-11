#!/usr/bin/env bash
# Copy a runner login from Vault into the macOS login Keychain.
# NOT for the runner: a human or a worker runs it once per login (and again on
# a machine move or a password rotation). Never on the runner's allowlist.
#
#   keychain-load.sh <label> <mount> <path> <EMAIL_KEY> <PASSWORD_KEY>
#   keychain-load.sh --check <label> <mount> <path> <PASSWORD_KEY>
#
# Writes service "tpb-uat:<label>", account = the login's email, trusted app
# /usr/bin/security (so launchd reads raise no dialog). The password travels
# vault -> xxd -> printf (a shell builtin) -> `security -i` on stdin: never in
# argv, never printed. --check compares sha256(Vault) with sha256(Keychain)
# and prints only "match" or "MISMATCH".
#
# Needs a live Vault token (log in to Vault first; this never logs in). The
# Vault address is VAULT_ADDR, else QA_RUNNER_VAULT_ADDR from qa-runner.env.
set -euo pipefail
set +x

# shellcheck source=qa-runner-env.sh
source "$(dirname "${BASH_SOURCE[0]}")/qa-runner-env.sh"
die() { echo "keychain-load: $*" >&2; exit 1; }
VAULT_ADDR="${VAULT_ADDR:-${QA_RUNNER_VAULT_ADDR:-}}"
[[ -n "$VAULT_ADDR" ]] || die "set VAULT_ADDR, or QA_RUNNER_VAULT_ADDR in qa-runner.env"
export VAULT_ADDR
unset VAULT_TOKEN

vault token lookup >/dev/null 2>&1 || die "no live Vault session; log in to Vault ($VAULT_ADDR) first"

if [[ "${1:-}" == "--check" ]]; then
  [[ $# -eq 5 ]] || die "usage: keychain-load.sh --check <label> <mount> <path> <PASSWORD_KEY>"
  label="$2"; mount="$3"; path="$4"; pkey="$5"
  v=$(vault kv get -mount="$mount" -field="$pkey" "$path" | shasum -a 256 | cut -d' ' -f1)
  # `security -w` appends one newline; drop exactly that one before hashing.
  k=$(security find-generic-password -s "tpb-uat:$label" -w 2>/dev/null | perl -pe 'chomp if eof' | shasum -a 256 | cut -d' ' -f1)
  if [[ "$v" == "$k" ]]; then echo "tpb-uat:$label match"; else echo "tpb-uat:$label MISMATCH"; exit 3; fi
  exit 0
fi

[[ $# -eq 5 ]] || die "usage: keychain-load.sh <label> <mount> <path> <EMAIL_KEY> <PASSWORD_KEY>"
label="$1"; mount="$2"; path="$3"; ekey="$4"; pkey="$5"
[[ "$label" =~ ^[a-z0-9-]+$ ]] || die "label must be lowercase letters, digits and dashes"

email=$(vault kv get -mount="$mount" -field="$ekey" "$path")
[[ "$email" == *@* && "$email" != *[[:space:]\"]* ]] || die "$ekey at $mount/$path is not an email"
hex=$(vault kv get -mount="$mount" -field="$pkey" "$path" | xxd -p | tr -d '\n')
[[ -n "$hex" ]] || die "$pkey at $mount/$path is empty"

svc="tpb-uat:$label"
printf 'add-generic-password -U -s %s -a %s -l %s -j "%s" -T /usr/bin/security -X %s\n' \
  "$svc" "$email" "$svc" "UAT runner login; source of record Vault $mount/$path" "$hex" \
  | security -i >/dev/null 2>&1 || die "security add-generic-password failed for $svc"
hex=""
security find-generic-password -s "$svc" >/dev/null 2>&1 || die "$svc not found after the write"
echo "$svc stored (account $email)"
