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


# --- mint-mcp-token.cjs in a real headless browser against a local stand-in IdP --------------------------
# The live consent page (tests/fixtures/okta_consent_pages.json) served from 127.0.0.1;
# "Allow Access" POSTs back, the IdP answers 302 -> /login/token/redirect -> 302 -> the
# redirect URI, which is how the integ IdP returned the code on 2026-12-30. A Playwright
# route never sees that last hop, so this pins that the code is still caught.

def _playwright():
    pw = os.environ.get("UAT_PLAYWRIGHT")
    return pw if pw and Path(pw).exists() and shutil.which("node") else None


def _stand_in_idp(consent_html):
    import base64
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import parse_qs, urlparse

    seen = {"state": None, "allow_posts": 0, "token_posts": 0, "token_form": None}

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body=b"", ctype="text/html", headers=()):
            self.send_response(code)
            self.send_header("content-type", ctype)
            for k, v in headers:
                self.send_header(k, v)
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            u = urlparse(self.path)
            if u.path == "/oauth2/v1/authorize":
                seen["state"] = parse_qs(u.query)["state"][0]
                return self._send(200, f"<!doctype html><title>Sign In</title><body>{consent_html}</body>".encode())
            if u.path == "/login/token/redirect":
                return self._send(302, headers=[("location", f"{seen['redirect']}?code=c0de&state={seen['state']}")])
            return self._send(404)

        def do_POST(self):
            n = int(self.headers.get("content-length") or 0)
            form = parse_qs(self.rfile.read(n).decode())
            if self.path.startswith("/oauth2/v1/authorize"):
                seen["allow_posts"] += 1
                return self._send(302, headers=[("location", "/login/token/redirect")])
            if self.path == "/oauth2/v1/token":
                seen["token_posts"] += 1
                seen["token_form"] = {k: v[0] for k, v in form.items()}
                claims = base64.urlsafe_b64encode(json.dumps({"aud": "mcp", "exp": 9999999999,
                                                              "scp": ["a", "b", "c", "d"]}).encode()).decode().rstrip("=")
                body = json.dumps({"access_token": f"h.{claims}.s"}).encode() if seen["token_form"].get("code") == "c0de" else b"{}"
                return self._send(200, body, "application/json")
            return self._send(404)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, seen


@pytest.mark.skipif(_playwright() is None, reason="needs node and a Playwright install in UAT_PLAYWRIGHT")
@pytest.mark.parametrize("scopes, want_rc", [
    ("digisign.envelopes.read digisign.envelopes digisign.envelopes.send", 0),
    ("digisign.envelopes.read digisign.envelopes", 5),
])
def test_cjs_allows_consent_only_for_listed_scopes_and_catches_the_redirected_code(tmp_path, scopes, want_rc):
    import socket

    cases = json.loads((ROOT / "tests/fixtures/okta_consent_pages.json").read_text())["cases"]
    srv, seen = _stand_in_idp(cases["consent_live"]["html"])
    with socket.socket() as s:          # a closed port: the callback must never need a listener
        s.bind(("127.0.0.1", 0))
        closed = s.getsockname()[1]
    seen["redirect"] = f"http://localhost:{closed}/cb"
    creds = tmp_path / "creds"
    creds.mkdir(mode=0o700)
    for k, v in {"login": "qa-login-VAL", "password": "pw-VAL", "totp": "JBSWY3DPEHPK3PXP"}.items():
        (creds / k).write_text(v)
        (creds / k).chmod(0o600)
    out = tmp_path / "tok"
    env = dict(os.environ, QA_RUNNER_MCP_AUTH_SERVER=f"http://127.0.0.1:{srv.server_port}/oauth2",
               QA_RUNNER_MCP_CLIENT_ID="client", QA_RUNNER_MCP_REDIRECT_URI=seen["redirect"],
               QA_RUNNER_MCP_RESOURCE="https://mcp.example.test/mcp", QA_RUNNER_MCP_SCOPES=scopes)
    try:
        r = subprocess.run(["node", str(ROOT / "agents/qa-runner/scripts/mint-mcp-token.cjs"), str(creds), str(out)],
                           capture_output=True, text=True, timeout=120, env=env)
    finally:
        srv.shutdown()
    res = json.loads(r.stdout.strip().splitlines()[-1])
    assert r.returncode == want_rc, res
    assert not list(creds.iterdir())
    if want_rc == 0:
        assert seen["allow_posts"] == 1 and seen["token_posts"] == 1
        assert seen["token_form"]["code_verifier"] and seen["token_form"]["code"] == "c0de"
        assert res == {"ok": True, "aud": "mcp", "exp_in": res["exp_in"], "scopes": 4}
        assert stat.S_IMODE(out.stat().st_mode) == 0o600
    else:
        assert seen["allow_posts"] == 0 and seen["token_posts"] == 0 and not out.exists()
        assert "outside the allowed list (digisign.envelopes.send)" in res["reason"]
