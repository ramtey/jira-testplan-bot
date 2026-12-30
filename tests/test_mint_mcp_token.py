"""n75 mint-mcp-token.sh against a stub vault-safe.sh and a stub node.

Pinned: the exit codes qa-fixtures-check reads (0 / 2 / 3 / 4), that the
wrapper only ever gets check, ls and exec (never login, keys, hash or set),
that stdin is never a terminal, that secret values never reach stdout or
stderr, that the creds live only in mode-600 files in a temp dir removed on
exit, and that the token file is mode 600.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MINT = ROOT / "agents/qa-runner/scripts/mint-mcp-token.sh"
SECRETS = {"email": "qa-cred-b-login-VAL", "password": "S3CRET-pw-VAL", "totp": "JBSWY3DPEHPK3PXPVAL"}

pytestmark = pytest.mark.skipif(not shutil.which("bash") or not shutil.which("python3"),
                                reason="needs bash and python3")

VAULT_STUB = r"""#!/usr/bin/env bash
# Stub vault-safe.sh: answers from $STUB_DIR, logs each command (never values).
echo "$2 ${3:-} ${4:-} tty=$([[ -t 0 ]] && echo yes || echo no)" >> "$STUB_DIR/calls"
case "$2" in
  check) cat "$STUB_DIR/check.out" 2>/dev/null; exit "$(cat "$STUB_DIR/check.rc" 2>/dev/null || echo 0)" ;;
  ls) cat "$STUB_DIR/ls.out" 2>/dev/null; cat "$STUB_DIR/ls.err" >&2 2>/dev/null
      exit "$(cat "$STUB_DIR/ls.rc" 2>/dev/null || echo 0)" ;;
  exec)
    shift 4
    while [[ "$1" != "--" ]]; do
      var="${1%%=*}"; field="${1#*=}"
      [[ -f "$STUB_DIR/field.$field" ]] || { echo "Field \"$field\" not present in secret" >&2; echo "exec: could not read $field" >&2; exit 1; }
      export "$var=$(cat "$STUB_DIR/field.$field")"; shift
    done
    shift; exec "$@" ;;
  *) echo "stub: forbidden command $2" >&2; exit 99 ;;
esac
"""

NODE_STUB = r"""#!/usr/bin/env bash
# Stub node: $1 is the .cjs, $2 the creds dir, $3 the out file.
dir="$2"; out="$3"
for f in login password totp; do
  [[ -f "$dir/$f" ]] || { echo '{"ok":false,"stage":"setup","reason":"no '$f' file"}'; exit 7; }
  # Portable mode read: GNU `stat -f` succeeds with another meaning, so no stat here.
  [[ "$(python3 -I -c 'import os,sys; print(format(os.stat(sys.argv[1]).st_mode & 0o777, "o"))' "$dir/$f")" == 600 ]] || { echo '{"ok":false,"stage":"setup","reason":"mode"}'; exit 7; }
done
cmp -s "$dir/password" "$STUB_DIR/field.password" || { echo '{"ok":false,"stage":"setup","reason":"bad password copy"}'; exit 7; }
echo "$dir" > "$STUB_DIR/creds_dir"
rm -f "$dir/login" "$dir/password" "$dir/totp"
case "$(cat "$STUB_DIR/node.mode" 2>/dev/null || echo ok)" in
  ok) (umask 077; printf 'minted-token' > "$out"); echo '{"ok":true,"aud":"x","exp_in":300,"scopes":3}'; exit 0 ;;
  blocked) echo '{"ok":false,"stage":"signin","reason":"step '"'"'choose-authenticator'"'"' - no usable option (offered: Touch or FaceID)"}'; exit 5 ;;
esac
"""


@pytest.fixture
def env(tmp_path):
    stub = tmp_path / "stub"
    stub.mkdir()
    vs = tmp_path / "vault-safe.sh"
    vs.write_text(VAULT_STUB)
    vs.chmod(0o755)
    node = tmp_path / "node"
    node.write_text(NODE_STUB)
    node.chmod(0o755)
    for k, v in SECRETS.items():
        (stub / f"field.{k}").write_text(v)
    (stub / "ls.out").write_text("Keys\n----\nshared-login\ncred-a\ncred-b\n")
    (stub / "check.out").write_text("vault npe: ok, ttl 0h50m (3000s)\n")
    tmpdir = tmp_path / "tmp"
    tmpdir.mkdir()
    return {
        "PATH": os.environ["PATH"], "HOME": str(tmp_path), "TMPDIR": str(tmpdir), "STUB_DIR": str(stub),
        "QA_RUNNER_ENV_FILE": str(tmp_path / "none.env"), "QA_RUNNER_VAULT_SAFE": str(vs),
        "QA_RUNNER_NODE": str(node), "QA_RUNNER_MCP_MINT_STATE": str(tmp_path / "state.json"),
        "QA_RUNNER_MCP_MINT_IDENTITIES": "cred-a=kv/qa/cred-a,cred-b=kv/qa/cred-b",
        "QA_RUNNER_MCP_AUTH_SERVER": "https://id-integ.example.com/oauth2/abc",
        "QA_RUNNER_MCP_CLIENT_ID": "client", "QA_RUNNER_MCP_REDIRECT_URI": "http://localhost:6274/oauth/callback",
        "QA_RUNNER_MCP_RESOURCE": "https://mcp-integ.example.com/mcp", "QA_RUNNER_MCP_SCOPES": "a b",
    }


def _run(env, *args):
    r = subprocess.run(["bash", str(MINT), *args], capture_output=True, text=True, timeout=60, env=env)
    for v in SECRETS.values():
        assert v not in r.stdout and v not in r.stderr, "a secret value was printed"
    return r


def _calls(env):
    p = Path(env["STUB_DIR"]) / "calls"
    return p.read_text().splitlines() if p.exists() else []


def test_check_lists_only_and_never_gives_the_wrapper_a_terminal(env):
    r = _run(env, "cred-b", "--check")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "creds listed at kv/qa/cred-b" in r.stdout
    cmds = _calls(env)
    assert [c.split()[0] for c in cmds] == ["check", "ls"]
    assert all(c.endswith("tty=no") for c in cmds)
    assert not Path(env["QA_RUNNER_MCP_MINT_STATE"]).exists()   # --check records nothing


@pytest.mark.parametrize("rc,code", [("3", 3), ("5", 3), ("4", 3)])
def test_vault_token_problems_are_unknown(env, rc, code):
    (Path(env["STUB_DIR"]) / "check.rc").write_text(rc)
    r = _run(env, "cred-a", "--check")
    assert r.returncode == code and "unknown" in r.stdout
    assert [c.split()[0] for c in _calls(env)] == ["check"]


@pytest.mark.parametrize("out,err,rc,code", [
    ("Keys\n----\nshared-login\n", "", "0", 4),
    ("", "No value found at kv/metadata/qa\n", "2", 4),
    ("", "Code: 403. Errors: * permission denied\n", "2", 3),
    ("", "something else\n", "1", 3),
])
def test_listing_outcomes(env, out, err, rc, code):
    stub = Path(env["STUB_DIR"])
    (stub / "ls.out").write_text(out)
    (stub / "ls.err").write_text(err)
    (stub / "ls.rc").write_text(rc)
    r = _run(env, "cred-a", "--check")
    assert r.returncode == code, r.stdout
    assert ("missing creds" if code == 4 else "unknown") in r.stdout


def test_unconfigured_identity_is_exit_2(env):
    r = _run(env, "cred-z", "--check")
    assert r.returncode == 2 and "not configured" in r.stdout


@pytest.mark.parametrize("shell", ["bash", "/bin/bash"])
def test_unset_identities_is_exit_2_not_a_crash(env, shell):
    # Live on main (no qa-runner.env keys yet) this crashed with "pairs[@]: unbound variable".
    if not Path(shell).exists() and shell.startswith("/"):
        pytest.skip(f"{shell} not present")
    env.pop("QA_RUNNER_MCP_MINT_IDENTITIES")
    r = subprocess.run([shell, str(MINT), "cred-a", "--check"], capture_output=True, text=True, timeout=60, env=env)
    assert r.returncode == 2 and "not configured" in r.stdout, r.stdout + r.stderr
    assert "unbound" not in r.stderr


def test_mint_writes_a_600_token_and_leaves_no_creds_behind(env, tmp_path):
    out = tmp_path / "cred-b.token"
    r = _run(env, "cred-b", "--out", str(out))
    assert r.returncode == 0, r.stdout + r.stderr
    assert "minted for cred-b" in r.stdout and "exp_in=300s" in r.stdout and "minted-token" not in r.stdout
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    creds_dir = Path((Path(env["STUB_DIR"]) / "creds_dir").read_text().strip())
    assert not creds_dir.exists(), "the temp creds dir must be removed"
    assert list(Path(env["TMPDIR"]).iterdir()) == []
    assert [c.split()[0] for c in _calls(env)] == ["check", "ls", "exec"]
    state = json.loads(Path(env["QA_RUNNER_MCP_MINT_STATE"]).read_text())
    assert state[0]["identity"] == "cred-b" and state[0]["outcome"] == "ok"
    assert stat.S_IMODE(Path(env["QA_RUNNER_MCP_MINT_STATE"]).stat().st_mode) == 0o600


def test_signin_blocked_is_exit_5_and_recorded(env, tmp_path):
    (Path(env["STUB_DIR"]) / "node.mode").write_text("blocked")
    r = _run(env, "cred-a", "--out", str(tmp_path / "t"))
    assert r.returncode == 5 and "Touch or FaceID" in r.stdout
    assert not (tmp_path / "t").exists()
    state = json.loads(Path(env["QA_RUNNER_MCP_MINT_STATE"]).read_text())
    assert state[0]["outcome"] == "signin_blocked" and "Touch or FaceID" in state[0]["reason"]
    assert list(Path(env["TMPDIR"]).iterdir()) == []


def test_missing_field_is_missing_creds(env, tmp_path):
    (Path(env["STUB_DIR"]) / "field.totp").unlink()
    r = _run(env, "cred-a", "--out", str(tmp_path / "t"))
    assert r.returncode == 4 and "missing creds" in r.stdout
    assert list(Path(env["TMPDIR"]).iterdir()) == []


def test_existing_out_file_and_production_hosts_are_refused(env, tmp_path):
    out = tmp_path / "exists"
    out.write_text("old")
    assert _run(env, "cred-a", "--out", str(out)).returncode == 7
    env["QA_RUNNER_MCP_AUTH_SERVER"] = "https://id-prod.example.com/oauth2/abc"
    r = _run(env, "cred-a", "--out", str(tmp_path / "new"))
    assert r.returncode == 2 and "production" in r.stdout
    assert "exec" not in " ".join(_calls(env))


def test_shellcheck_clean():
    if not shutil.which("shellcheck"):
        pytest.skip("shellcheck not installed")
    r = subprocess.run(["shellcheck", "-x", "-P", "SCRIPTDIR", str(MINT)], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout
