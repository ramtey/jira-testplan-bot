#!/usr/bin/env bash
# mint-mcp-token.sh: mint a short-lived MCP bearer for a QA identity (cred-a,
# cred-b) from its password + TOTP in Vault, without ever showing a secret.
#
# USAGE
#   mint-mcp-token.sh <identity> --out <file>   mint; the token goes to <file> (mode 600, must not exist)
#   mint-mcp-token.sh <identity> --check        are the creds in Vault? (Vault check + list only)
#   mint-mcp-token.sh -h | --help
#
# HOW
#   1. vault-safe.sh npe check: a person signs in to Vault; this never does
#      (stdin is /dev/null, so the wrapper cannot open a login).
#   2. vault-safe.sh npe ls <mount> <dir>: the identity's leaf must be listed.
#   3. vault-safe.sh npe exec ... -- a child shell that writes the three fields
#      to mode-600 files in a mode-700 temp dir (values travel Vault -> child
#      env -> file; never argv, never stdout). The dir is removed on exit.
#   4. mint-mcp-token.cjs reads and deletes those files, signs in (code + PKCE,
#      headless, password + authenticator app only) and writes the token.
#   Every mint attempt (not --check) records its outcome, with no secret, in
#   QA_RUNNER_MCP_MINT_STATE for `testplan qa-fixtures-check`.
#
# SETTINGS (qa-runner.env; the caller's environment wins)
#   QA_RUNNER_MCP_MINT_IDENTITIES  cred-a=<mount>/<dir>/<leaf>,cred-b=<mount>/<dir>/<leaf>
#   QA_RUNNER_MCP_MINT_FIELDS      Vault field names for login,password,totp (default email,password,totp)
#   QA_RUNNER_MCP_AUTH_SERVER, QA_RUNNER_MCP_CLIENT_ID, QA_RUNNER_MCP_REDIRECT_URI,
#   QA_RUNNER_MCP_RESOURCE, QA_RUNNER_MCP_SCOPES   the sign-in (see mint-mcp-token.cjs)
#   QA_RUNNER_VAULT_SAFE           default ~/.agents/skills/vault-secrets/vault-safe.sh
#   QA_RUNNER_MCP_MINT_STATE       default ~/.config/jira-testplan-bot/mcp-mint-last.json
#
# EXIT  0 ok (minted, or --check: creds listed) · 2 usage / not configured
#       3 unknown (Vault token expired or unreachable, no list permission)
#       4 missing creds (not listed, or a field absent) · 5 sign-in stopped
#       6 token exchange failed · 7 setup (Playwright, node, files)
# Tests: tests/test_mint_mcp_token.py
set -uo pipefail
set +x
umask 077

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
# shellcheck source=qa-runner-env.sh
. "$HERE/qa-runner-env.sh"

PROG=mint-mcp-token
VS="${QA_RUNNER_VAULT_SAFE:-$HOME/.agents/skills/vault-secrets/vault-safe.sh}"
STATE="${QA_RUNNER_MCP_MINT_STATE:-$HOME/.config/jira-testplan-bot/mcp-mint-last.json}"
NODE="${QA_RUNNER_NODE:-node}"

say() { echo "$PROG: $*"; }
die() { local code="$1"; shift; say "$*"; exit "$code"; }
usage() { sed -n '/^# USAGE/,/^# HOW/p' "${BASH_SOURCE[0]}" | sed '$d;s/^# \{0,1\}//' >&2; exit 2; }

identity="" out="" check=0
while (( $# )); do
  case "$1" in
    -h|--help) sed -n '2,/^# Tests:/p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
    --check) check=1; shift ;;
    --out) out="${2:-}"; shift 2 || usage ;;
    -*) echo "$PROG: unknown option $1" >&2; usage ;;
    *) [[ -z "$identity" ]] || usage; identity="$1"; shift ;;
  esac
done
[[ -n "$identity" ]] || usage
(( check )) || [[ -n "$out" ]] || usage

# --- the identity's Vault path ----------------------------------------------
vpath=""
IFS=',' read -r -a pairs <<< "${QA_RUNNER_MCP_MINT_IDENTITIES:-}"
for p in ${pairs[@]+"${pairs[@]}"}; do   # an empty array is "unbound" under set -u in bash 3.2
  p="${p//[[:space:]]/}"
  [[ "${p%%=*}" == "$identity" ]] && vpath="${p#*=}"
done
[[ -n "$vpath" ]] || die 2 "not configured: no Vault path for '$identity' in QA_RUNNER_MCP_MINT_IDENTITIES"
[[ "$vpath" =~ ^[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)+$ ]] || die 2 "not configured: '$vpath' is not <mount>/<path>"
mount="${vpath%%/*}"; rest="${vpath#*/}"
leaf="${rest##*/}"; dir=""; [[ "$rest" == */* ]] && dir="${rest%/*}"
IFS=',' read -r f_login f_pw f_totp <<< "${QA_RUNNER_MCP_MINT_FIELDS:-email,password,totp}"
[[ -n "$f_login" && -n "$f_pw" && -n "$f_totp" ]] || die 2 "not configured: QA_RUNNER_MCP_MINT_FIELDS needs login,password,totp names"
[[ -x "$VS" ]] || die 3 "unknown: the Vault wrapper $VS is missing or not executable"

record() {   # record <outcome> <reason>   (mint attempts only; no secret ever passes here)
  (( check )) && return 0
  mkdir -p "$(dirname "$STATE")" 2>/dev/null || return 0
  python3 -I - "$STATE" "$identity" "$1" "$2" <<'PY' 2>/dev/null || true
import json, os, sys, datetime
path, who, outcome, reason = sys.argv[1:5]
try:
    rows = json.load(open(path))
    rows = rows if isinstance(rows, list) else []
except Exception:
    rows = []
rows = [r for r in rows if isinstance(r, dict) and r.get("identity") != who]
rows.append({"identity": who, "outcome": outcome, "reason": reason[:300],
             "at": datetime.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M %Z")})
fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
os.write(fd, (json.dumps(rows, indent=2) + "\n").encode()); os.close(fd)
PY
}
fail() { record "$2" "$3"; die "$1" "$3"; }

# --- 1. Vault token ------------------------------------------------------------
"$VS" npe check </dev/null >/dev/null 2>&1; rc=$?
case "$rc" in
  0) ;;
  3|5) fail 3 vault_unknown "unknown: Vault token missing, expired or about to expire; a person signs in (this script never does)" ;;
  4) fail 3 vault_unknown "unknown: Vault unreachable (VPN?)" ;;
  *) fail 3 vault_unknown "unknown: Vault check exited $rc" ;;
esac

# --- 2. the creds are listed ---------------------------------------------------
errf="$(mktemp "${TMPDIR:-/tmp}/mint-ls.XXXXXX")" || die 7 "cannot create a temp file"
listing="$("$VS" npe ls "$mount" "$dir" </dev/null 2>"$errf")"; rc=$?
err="$(tr '\n' ' ' < "$errf")"; rm -f "$errf"
where="$mount${dir:+/$dir}"
if (( rc != 0 )); then
  case "$err" in
    *"No value found"*) fail 4 missing_creds "missing creds: nothing stored under $where" ;;
    *"permission denied"*|*403*) fail 3 vault_unknown "unknown: no list permission on $where (a policy grant, not proof the creds are absent)" ;;
    *) fail 3 vault_unknown "unknown: listing $where failed (exit $rc)" ;;
  esac
fi
if ! grep -qxF -e "$leaf" -e "$leaf/" <<< "$(sed 's/^[[:space:]]*//;s/[[:space:]]*$//' <<< "$listing")"; then
  fail 4 missing_creds "missing creds: $leaf is not listed under $where"
fi
if (( check )); then
  say "creds listed at $mount/$rest (field names not read: check uses list only)"
  exit 0
fi

# --- settings for the sign-in ------------------------------------------------------
for k in QA_RUNNER_MCP_AUTH_SERVER QA_RUNNER_MCP_CLIENT_ID QA_RUNNER_MCP_REDIRECT_URI QA_RUNNER_MCP_RESOURCE; do
  [[ -n "${!k:-}" ]] || fail 2 not_configured "not configured: $k is not set"
done
for k in QA_RUNNER_MCP_AUTH_SERVER QA_RUNNER_MCP_RESOURCE; do
  [[ "${!k}" == https://* ]] || fail 2 not_configured "not configured: $k must be https"
  host="${!k#https://}"; host="${host%%/*}"
  [[ "$host" != *prod* ]] || fail 2 not_configured "refused: $k host $host looks like production"
done
[[ ! -e "$out" ]] || fail 7 setup "refused: $out already exists (the token file is created new)"
command -v "$NODE" >/dev/null 2>&1 || fail 7 setup "node is not installed"

# --- 3. creds -> mode-600 files, removed on exit -------------------------------
tmp="$(mktemp -d "${TMPDIR:-/tmp}/mint-mcp.XXXXXX")" || fail 7 setup "cannot create a temp dir"
chmod 700 "$tmp"
trap 'rm -rf "$tmp"' EXIT
trap 'rm -rf "$tmp"; exit 130' INT TERM
errf="$tmp/vault.err"
# shellcheck disable=SC2016  # expanded by the child shell, from its own environment
"$VS" npe exec "$mount" "$rest" TPB_MINT_LOGIN="$f_login" TPB_MINT_PASSWORD="$f_pw" TPB_MINT_TOTP="$f_totp" -- \
  /bin/bash -c 'umask 077; printf %s "$TPB_MINT_LOGIN" > "$1/login" && printf %s "$TPB_MINT_PASSWORD" > "$1/password" && printf %s "$TPB_MINT_TOTP" > "$1/totp"' \
  mint-write "$tmp" </dev/null >/dev/null 2>"$errf"
rc=$?
err="$(tr '\n' ' ' < "$errf")"; rm -f "$errf"
if (( rc != 0 )); then
  rm -f "$tmp/login" "$tmp/password" "$tmp/totp"
  case "$err" in
    *"not present"*|*"No value found"*) fail 4 missing_creds "missing creds: a field ($f_login, $f_pw or $f_totp) is absent at $mount/$rest" ;;
    *) fail 3 vault_unknown "unknown: reading $mount/$rest failed (exit $rc)" ;;
  esac
fi

# --- 4. sign in, write the token ---------------------------------------------------
result="$(QA_RUNNER_MCP_SCOPES="${QA_RUNNER_MCP_SCOPES:-}" "$NODE" "$HERE/mint-mcp-token.cjs" "$tmp" "$out" </dev/null 2>/dev/null)"; rc=$?
rm -f "$tmp/login" "$tmp/password" "$tmp/totp"
# The driver's one JSON line carries no secret: a reason, or exp_in + scope count.
summary="$(python3 -I -c 'import json,sys
try: d=json.loads(sys.stdin.read().strip().splitlines()[-1])
except Exception: d={}
print(d.get("reason") or "exp_in=%ss scopes=%s" % (d.get("exp_in"), d.get("scopes")))' <<< "$result" 2>/dev/null)"
reason="$summary"
case "$rc" in
  0) record ok ""
     say "minted for $identity -> $out (mode 600; never printed) $summary"
     exit 0 ;;
  5) fail 5 signin_blocked "sign-in stopped: ${reason:-no reason given}" ;;
  6) fail 6 token_failed "token exchange failed: ${reason:-no reason given}" ;;
  *) fail 7 setup "setup: ${reason:-the browser step exited $rc}" ;;
esac
