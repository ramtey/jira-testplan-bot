"""The shared QA fixture pack (n75): ``testplan qa-fixtures-check``.

UAT cases end Not Run when a shared integ fixture or credential is missing
(n70 RFC, Option A). This verifier says, for each fixture, whether it is
**present**, **missing** or **unknown**, with the reason, and never changes
anything:

1. ``digisign-fixtures``: a template with two signer roles in two signing
   orders, and a sent envelope with two signing orders, on the fixture owner's
   account. GETs on the DigiSign API with the owner's bearer; when that bearer
   is absent or expired and QA_FIXTURE_DIGISIGN_MINT_IDENTITY is set, a
   5-minute token is minted for that identity (mint-mcp-token.sh, temp file
   deleted at once) and its own template/envelope are read through the MCP
   server's read tools. A failed mint is unknown, never missing.
2. ``mcp-auth-creds``: each MCP-auth identity (cred-A / cred-B) has its
   password + TOTP in Vault, through ``mint-mcp-token.sh --check`` (which holds
   the Vault paths). The last mint attempt is shown when there is one.
3. ``sso-vault-binding``: the Vault path a JumpCloud group binding opens is
   readable with the signed-in token (``caps``).
4. ``coach-qa-account``: the Coach QA account is stored in Vault (``ls``).
5. ``throwaway-cleanup``: the last ``testplan qa-cleanup`` dry-run read every
   source and found nothing waiting.

Vault goes through the same wrapper as ``uat-gap --preflight``
(``UAT_PREFLIGHT_VAULT_SCRIPT``: ``check``, ``caps`` and ``ls`` only, never a
login, never a value). Unreachable, expired, refused or unparsed is
**unknown**, never missing: the repo's recurring bug class is a transient
failure stated as a fact. "Missing" needs a positive answer (an empty listing,
a 404 after the list call worked, ``caps`` deny, an unregistered id).

Exit codes: 0 every fixture present; 4 at least one missing; 3 none missing
but at least one unknown; 2 usage (an unknown fixture id).
"""

from __future__ import annotations

import json
import os
import re
import stat
import shutil
import subprocess
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable
from urllib.parse import quote, urlsplit

import httpx

from . import preflight
from .config import settings
from .qa_cleanup import _rpc_body

PRESENT, MISSING, UNKNOWN = "present", "missing", "unknown"
EXIT_OK, EXIT_USAGE, EXIT_UNKNOWN, EXIT_MISSING = 0, 2, 3, 4
REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_MINT = REPO_ROOT / "agents/qa-runner/scripts/mint-mcp-token.sh"
MINT_STATE = "~/.config/jira-testplan-bot/mcp-mint-last.json"
HTTP_TIMEOUT = 15.0

# (argv, timeout) -> (exit code or None on timeout/launch failure, stdout, stderr)
Runner = Callable[[list[str], int], tuple["int | None", str, str]]


@dataclass
class Fixture:
    id: str
    title: str
    state: str = UNKNOWN
    reason: str = ""
    details: list[str] = field(default_factory=list)


FIXTURES = {
    "digisign-fixtures": "DigiSign 2-role template + sent 2-order envelope",
    "mcp-auth-creds": "cred-A / cred-B password + TOTP for MCP auth",
    "sso-vault-binding": "JumpCloud group binding opens its Vault path",
    "coach-qa-account": "Coach integ QA account in Vault",
    "throwaway-cleanup": "Throwaway test records cleaned up",
}


def run(argv: list[str], timeout: int) -> tuple[int | None, str, str]:
    """Run with no terminal (the Vault wrapper then never opens a login). Never raises."""
    env = {**os.environ, "VAULT_CHECK_TIMEOUT": str(max(3, min(10, timeout - 5)))}
    try:
        p = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                           timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        return None, "", f"timed out after {timeout}s"
    except OSError as e:
        return None, "", f"could not start ({type(e).__name__})"
    return p.returncode, p.stdout or "", p.stderr or ""


def _timeout() -> int:
    return max(5, settings.uat_preflight_vault_timeout_seconds)


# --------------------------------------------------------------- Vault -----

def _split_path(path: str) -> tuple[str, str, str] | None:
    """``mount/dir/.../leaf`` -> (mount, dir, leaf); dir may be empty."""
    parts = [p for p in path.strip().strip("/").split("/") if p]
    if len(parts) < 2 or not all(re.fullmatch(r"[A-Za-z0-9_.-]+", p) for p in parts):
        return None
    return parts[0], "/".join(parts[1:-1]), parts[-1]


def vault_listed(path: str, *, token_state: str, runner: Runner) -> tuple[str, str]:
    """Is the leaf of ``mount/dir/leaf`` listed under ``mount/dir``? (state, reason)."""
    split = _split_path(path)
    if not split:
        return UNKNOWN, f"{path!r} is not a <mount>/<path> Vault path"
    if token_state != "ok":
        return UNKNOWN, f"Vault not checked ({_token_reason(token_state)})"
    mount, folder, leaf = split
    rc, out, err = runner([preflight.script_path(), preflight.VAULT_ENV, "ls", mount, folder], _timeout())
    where = f"{mount}/{folder}" if folder else mount
    if rc == 0:
        keys = _listing(out)
        if leaf in keys or f"{leaf}/" in keys:
            return PRESENT, f"{mount}/{folder + '/' if folder else ''}{leaf} is listed"
        return MISSING, f"not listed under {where} ({len(keys)} other entr{'y' if len(keys) == 1 else 'ies'})"
    if rc is not None and "no value found" in (err + out).lower():
        return MISSING, f"{where} holds nothing (empty or absent folder)"
    if rc == 3:
        return UNKNOWN, "the Vault token lapsed during the check"
    low = (err + out).lower()
    if "permission denied" in low or "403" in low:
        return UNKNOWN, f"no list permission on {where} (a policy grant, not a missing secret)"
    return UNKNOWN, f"listing {where} failed ({err.strip().splitlines()[-1][:120] if err.strip() else f'exit {rc}'})"


def _listing(out: str) -> list[str]:
    lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
    if "----" in lines:
        lines = lines[lines.index("----") + 1:]
    return [ln for ln in lines if ln.lower() != "keys"]


def _token_reason(state: str) -> str:
    return {"no_token": "Vault token missing or expired; a person signs in",
            "ttl_low": "Vault token TTL too low; a person signs in again",
            "not_configured": "UAT_PREFLIGHT_VAULT_SCRIPT is not set"}.get(state, "Vault token state unknown")


def _vault_token(runner: Runner | None) -> dict:
    # preflight's runner returns (rc, stdout, why); ours puts stderr third,
    # which preflight only shows when the call never ran.
    return preflight.check_token(runner=runner or run)


def _caps(path: str, token_state: str, runner: Runner | None) -> dict:
    return preflight.check_caps(path, token_state=token_state, runner=runner or run)


# ---------------------------------------------------------------- HTTP -----

def _host_problem(url: str) -> str | None:
    try:
        u = urlsplit(url)
    except ValueError:
        return "not a URL"
    if u.scheme != "https" or not u.hostname:
        return "not an https URL"
    if "prod" in u.hostname.lower():
        return f"{u.hostname} looks like production; fixtures are integ-only"
    return None


def _read_token(file: str, keychain: str, runner: Runner) -> tuple[str | None, str]:
    """The bearer, never printed. (token or None, where it came from / why not)."""
    if file.strip():
        p = Path(file).expanduser()
        try:
            st = p.stat()
        except OSError:
            return None, f"token file {p} does not exist"
        if stat.S_IMODE(st.st_mode) & 0o077:
            return None, f"token file {p} is not mode 600; not read"
        tok = p.read_text().strip()
        return (tok or None), ("token file" if tok else f"token file {p} is empty")
    if keychain.strip():
        rc, out, _ = runner(["security", "find-generic-password", "-s", keychain.strip(), "-w"], 10)
        tok = (out or "").strip()
        if rc == 0 and tok:
            return tok, "Keychain"
        return None, f"no Keychain item {keychain.strip()!r}"
    return None, "no bearer configured (QA_FIXTURE_DIGISIGN_TOKEN_FILE / _TOKEN_KEYCHAIN)"


def _items(body) -> list | None:
    """The list in a JSON answer, whatever it is called. None if there is none."""
    if isinstance(body, list):
        return body
    if isinstance(body, dict):
        for k in ("items", "data", "results", "value", "recipients", "roles", "templates", "envelopes"):
            v = body.get(k)
            if isinstance(v, list):
                return v
            if isinstance(v, dict):
                inner = _items(v)
                if inner is not None:
                    return inner
    return None


_ORDER_KEYS = ("signingOrder", "routingOrder", "signOrder", "order", "signing_order", "routing_order")


def _orders(items: list) -> list | None:
    """Signing orders of signer-like entries; None when no entry carries one."""
    found = []
    for it in items:
        if not isinstance(it, dict):
            continue
        kind = str(it.get("type") or it.get("recipientType") or it.get("role") or "").lower()
        if kind and any(w in kind for w in ("cc", "carbon", "viewer", "copy")):
            continue
        # DigiSign's v2 envelope recipients nest the order in the signing group: {"group": {"order": 0}}.
        for src in (it, it.get("group") if isinstance(it.get("group"), dict) else {}):
            k = next((k for k in _ORDER_KEYS if isinstance(src.get(k), (int, float))
                      and not isinstance(src.get(k), bool)), None)
            if k:
                found.append(int(src[k]))
                break
    return found or None


_SIGNER_ROLES = {"signer", "signers"}
_NON_SIGNER_ROLES = {"cc", "carboncopy", "viewer", "viewers", "copy", "inpersonviewer"}


def _signer_roles(items: list) -> int | None:
    """Signer count from a role field ({"role": "Signer"}); None when any entry's role is unrecognised."""
    n = 0
    for it in items:
        role = re.sub(r"[\s_-]", "", str(it.get("role") or "").lower()) if isinstance(it, dict) else ""
        if role in _SIGNER_ROLES:
            n += 1
        elif role not in _NON_SIGNER_ROLES:
            return None
    return n


_IN_PROGRESS = {"sent", "inprogress", "delivered", "partiallysigned", "outforsignature", "pending", "waiting"}
_NOT_IN_PROGRESS = {"draft", "completed", "complete", "voided", "declined", "deleted", "expired",
                    "cancelled", "canceled", "signed"}


class _Http:
    def __init__(self, base: str, token: str, transport: httpx.BaseTransport | None):
        self.base = base.rstrip("/")
        self.client = httpx.Client(timeout=HTTP_TIMEOUT, transport=transport, follow_redirects=False,
                                   headers={"authorization": f"Bearer {token}", "accept": "application/json"})

    def get(self, path: str, params: dict | None = None) -> tuple[int | None, object, str]:
        """(status or None, JSON body or None, why). GET only; never raises."""
        try:
            r = self.client.get(self.base + path, params=params)
        except httpx.HTTPError as e:
            return None, None, f"{type(e).__name__}"
        try:
            body = r.json()
        except ValueError:
            body = None
        return r.status_code, body, ""

    def close(self) -> None:
        self.client.close()


def _status_reason(what: str, status: int | None, why: str) -> str:
    if status is None:
        return f"{what}: unreachable ({why or 'no answer'})"
    if status in (401, 403):
        return f"{what}: HTTP {status} (bearer expired or no access; not proof of absence)"
    return f"{what}: HTTP {status}"


def check_digisign(*, runner: Runner | None = None, transport: httpx.BaseTransport | None = None) -> Fixture:
    """The owner's live bearer on the DigiSign API first; when there is none (or it answers 401/403) and
    QA_FIXTURE_DIGISIGN_MINT_IDENTITY is set, a self-minted MCP token for that identity; else unknown."""
    fx = Fixture("digisign-fixtures", FIXTURES["digisign-fixtures"])
    runner = runner or run
    no_bearer = _check_direct(fx, runner, transport)
    who = settings.qa_fixture_digisign_mint_identity.strip()
    if no_bearer is None or not who:
        return fx
    minted = Fixture(fx.id, fx.title, details=[f"live bearer: {no_bearer}; self-minting a token for {who}"])
    return _check_minted(minted, who, runner, transport)


def _check_direct(fx: Fixture, runner: Runner, transport: httpx.BaseTransport | None) -> str | None:
    """Fill ``fx`` from the DigiSign API with the stored bearer. Returns why no live bearer was usable
    (none configured or found, or the list answered 401/403), so a minted token may take over; else None."""
    s = settings
    owner = s.qa_fixture_digisign_owner.strip() or "the fixture owner"
    tid, eid = s.qa_fixture_digisign_template_id.strip(), s.qa_fixture_digisign_envelope_id.strip()
    base = s.qa_fixture_digisign_api_base.strip()
    if not base:
        fx.state, fx.reason = (MISSING if not (tid or eid) else UNKNOWN), (
            "not registered: no template or envelope id and no DigiSign API base configured"
            if not (tid or eid) else "QA_FIXTURE_DIGISIGN_API_BASE is not set, so the registered ids were not read")
        return "QA_FIXTURE_DIGISIGN_API_BASE is not set"
    bad = _host_problem(base)
    if bad:
        fx.state, fx.reason = UNKNOWN, f"not read: API base {bad}"
        return None
    token, source = _read_token(s.qa_fixture_digisign_token_file, s.qa_fixture_digisign_token_keychain, runner)
    if not token:
        fx.state = MISSING if not (tid or eid) else UNKNOWN
        fx.reason = (f"not registered (no template/envelope id) and not read: {source}" if not (tid or eid)
                     else f"not read: {source}")
        return source
    http = _Http(base, token, transport)
    token = None
    try:
        # The list call proves the base and the bearer work, so a later 404 means absence.
        st, body, why = http.get("/templates")
        listed = _items(body) if st == 200 else None
        if st != 200 or listed is None:
            fx.state = UNKNOWN
            fx.reason = (_status_reason("template list", st, why) if st != 200
                         else "template list: unparsed answer")
            return f"{source} bearer answered HTTP {st}" if st in (401, 403) else None
        fx.details.append(f"{owner} has {len(listed)} template(s) ({source})")
        t_state, t_reason = _template_state(http, tid, len(listed))
        e_state, e_reason = _envelope_state(http, eid)
        _combine(fx, t_state, t_reason, e_state, e_reason)
        return None
    finally:
        http.close()


def _combine(fx: Fixture, t_state: str, t_reason: str, e_state: str, e_reason: str) -> None:
    fx.details += [f"template: {t_reason}", f"envelope: {e_reason}"]
    states = {t_state, e_state}
    fx.state = MISSING if MISSING in states else UNKNOWN if UNKNOWN in states else PRESENT
    fx.reason = "; ".join(r for st_, r in ((t_state, f"template {t_reason}"), (e_state, f"envelope {e_reason}"))
                          if st_ == fx.state) if fx.state != PRESENT else "template and envelope checked"


def _template_state(http: _Http, tid: str, count: int) -> tuple[str, str]:
    if not tid:
        return MISSING, (f"not registered (QA_FIXTURE_DIGISIGN_TEMPLATE_ID unset); the account has {count} "
                         "template(s)" + ("" if count else ", so none can be registered yet"))
    st, body, why = http.get(f"/templates/{quote(tid, safe='')}/recipients")
    if st == 404:
        return MISSING, f"{tid} not found on the account"
    if st != 200:
        return UNKNOWN, _status_reason(f"roles of {tid}", st, why)
    items = _items(body)
    if items is None:
        return UNKNOWN, f"roles of {tid}: unparsed answer"
    orders = _orders(items)
    if orders is None:
        # DigiSign's template recipients carry {"role": "Signer"} and no order at all: the order is
        # set per envelope (signing groups), which the envelope check reads.
        signers = _signer_roles(items)
        if signers is None:
            return UNKNOWN, f"{tid} has {len(items)} role(s) with no signing order and no recognised role type"
        if signers >= 2:
            return PRESENT, (f"{tid}: {signers} signer roles (the template API returns no signing order; "
                             "orders are checked on the envelope)")
        return MISSING, f"{tid}: {signers} signer role(s); needs 2 signer roles"
    if len(orders) >= 2 and len(set(orders)) >= 2:
        return PRESENT, f"{tid}: {len(orders)} signer roles in orders {sorted(set(orders))}"
    return MISSING, f"{tid}: {len(orders)} signer role(s) in orders {sorted(set(orders))}; needs 2 roles in 2 orders"


def _envelope_state(http: _Http, eid: str) -> tuple[str, str]:
    if not eid:
        return MISSING, "not registered (QA_FIXTURE_DIGISIGN_ENVELOPE_ID unset)"
    st, body, why = http.get(f"/envelopes/{quote(eid, safe='')}")
    if st == 404:
        return MISSING, f"{eid} not found on the account"
    if st != 200 or not isinstance(body, dict):
        return UNKNOWN, (_status_reason(f"envelope {eid}", st, why) if st != 200 else f"envelope {eid}: unparsed answer")
    if isinstance(body.get("result"), dict):  # DigiSign wraps it: {"result": {...}, "success": true}
        body = body["result"]
    raw = str(body.get("status") or body.get("envelopeStatus") or body.get("state") or "")
    norm = re.sub(r"[\s_-]", "", raw.lower())
    if norm in _NOT_IN_PROGRESS:
        return MISSING, f"{eid} is {raw}; a progress case needs one that is sent and not finished"
    if norm not in _IN_PROGRESS:
        return UNKNOWN, f"{eid} status {raw or 'absent'} not recognised"
    # The v1 default answers 400 UnsupportedApiVersion on this route; v2 lists recipients with group.order.
    rst, rbody, rwhy = http.get(f"/envelopes/{quote(eid, safe='')}/recipients", params={"api-version": "2.0"})
    if rst != 200:
        return UNKNOWN, _status_reason(f"recipients of {eid}", rst, rwhy)
    orders = _orders(_items(rbody) or [])
    if orders is None:
        return UNKNOWN, f"recipients of {eid}: no signing order field found"
    if len(set(orders)) >= 2:
        return PRESENT, f"{eid}: {raw}, signing orders {sorted(set(orders))}"
    return MISSING, f"{eid}: {raw}, signing orders {sorted(set(orders))}; needs 2"


# ------------------------------------------------- self-minted (MCP) -----
# A minted token's audience is the MCP resource, so the DigiSign API answers it 401 (probed 2026-12-30);
# the same read tools the MCP server offers are used instead: digisign_find_templates (list, then one
# template by id) and digisign_get_envelope. Only read tools are ever called.

MINT_TIMEOUT = 120
MINT_STAGE = {2: "not configured", 3: "Vault (token expired or unreachable)", 4: "creds missing from Vault",
              5: "sign-in", 6: "token exchange", 7: "setup"}


class _Mcp:
    """JSON-RPC over streamable HTTP: initialize once, then tools/call. Never raises."""

    def __init__(self, url: str, token: str, transport: httpx.BaseTransport | None):
        self.url, self.n = url, 0
        self.headers = {"authorization": f"Bearer {token}", "accept": "application/json, text/event-stream",
                        "content-type": "application/json"}
        self.client = httpx.Client(timeout=HTTP_TIMEOUT, transport=transport, follow_redirects=False)

    def _post(self, method: str, params: dict | None = None, notify: bool = False):
        msg: dict = {"jsonrpc": "2.0", "method": method}
        if not notify:
            self.n += 1
            msg["id"] = self.n
        if params is not None:
            msg["params"] = params
        try:
            return self.client.post(self.url, headers=self.headers, json=msg), ""
        except httpx.HTTPError as e:
            return None, type(e).__name__

    def initialize(self) -> tuple[int | None, str]:
        r, why = self._post("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                           "clientInfo": {"name": "testplan-qa-fixtures", "version": "1"}})
        if r is None or r.status_code != 200:
            return (r.status_code if r is not None else None), why
        if r.headers.get("mcp-session-id"):
            self.headers["mcp-session-id"] = r.headers["mcp-session-id"]
        self._post("notifications/initialized", notify=True)
        return 200, ""

    def call(self, tool: str, args: dict) -> tuple[object, str, bool]:
        """(payload or None, why not, the tool itself answered an error)."""
        r, why = self._post("tools/call", {"name": tool, "arguments": args})
        if r is None or r.status_code != 200:
            return None, _status_reason(tool, r.status_code if r is not None else None, why), False
        body = _rpc_body(r)
        result = (body or {}).get("result")
        if not isinstance(result, dict):
            return None, f"{tool}: unparsed answer", False
        texts = [p.get("text", "") for p in result.get("content") or []
                 if isinstance(p, dict) and p.get("type") == "text"]
        if result.get("isError"):
            return None, f"{tool} refused: {(texts[0] if texts else '').strip()[:140]}", True
        payload = result.get("structuredContent")
        for t in texts if payload is None else []:
            try:
                payload = json.loads(t)
                break
            except ValueError:
                continue
        return (payload, "", False) if isinstance(payload, dict) else (None, f"{tool}: no structured answer", False)

    def close(self) -> None:
        self.client.close()


def _mint(who: str, runner: Runner) -> tuple[str | None, str]:
    """(token or None, why). The token lives in a mode-600 file in a mode-700 temp dir, read once and
    removed before this returns; only its path is ever passed on a command line."""
    script = os.path.expanduser(settings.qa_fixture_mint_script.strip()) or str(DEFAULT_MINT)
    if not os.path.isfile(script):
        return None, f"setup (mint script not found at {script})"
    d = tempfile.mkdtemp(prefix="tpb-fixture-mint-")
    try:
        out = Path(d) / "token"
        rc, o, e = runner([script, who, "--out", str(out)], MINT_TIMEOUT)
        if rc != 0:
            stage = MINT_STAGE.get(rc, f"exit {rc}") if rc is not None else "timed out or did not start"
            last = (o.strip().splitlines() or e.strip().splitlines() or [""])[-1][:160]
            return None, stage + (f" — {last}" if last else "")
        try:
            tok = out.read_text().strip()
        except OSError:
            return None, "no token written"
        return (tok or None), ("" if tok else "empty token written")
    finally:
        shutil.rmtree(d, ignore_errors=True)


def _check_minted(fx: Fixture, who: str, runner: Runner, transport: httpx.BaseTransport | None) -> Fixture:
    s = settings
    url = s.qa_fixture_digisign_mcp_url.strip() or s.qa_cleanup_mcp_url.strip()
    if not url:
        fx.state, fx.reason = UNKNOWN, "not read: QA_FIXTURE_DIGISIGN_MCP_URL is not set for the minted token"
        return fx
    bad = _host_problem(url)
    if bad:
        fx.state, fx.reason = UNKNOWN, f"not read: MCP URL {bad}"
        return fx
    token, why = _mint(who, runner)
    if not token:
        fx.state, fx.reason = UNKNOWN, f"mint failed: {why}"
        return fx
    mcp = _Mcp(url, token, transport)
    token = None
    try:
        st, why = mcp.initialize()
        if st != 200:
            fx.state, fx.reason = UNKNOWN, _status_reason("MCP initialize", st, why)
            return fx
        listing, why, _ = mcp.call("digisign_find_templates", {"limit": 25})
        templates = listing.get("templates") if isinstance(listing, dict) else None
        if not isinstance(templates, list):
            fx.state, fx.reason = UNKNOWN, f"template list: {why or 'unparsed answer'}"
            return fx
        full = not listing.get("truncated")
        fx.details.append(f"{who} has {len(templates)}{'' if full else '+'} template(s) "
                          "(self-minted MCP token, deleted after use)")
        t_state, t_reason = _mcp_template_state(mcp, who, s.qa_fixture_digisign_mint_template_id.strip(),
                                                templates, full)
        e_state, e_reason = _mcp_envelope_state(mcp, who, s.qa_fixture_digisign_mint_envelope_id.strip())
        _combine(fx, t_state, t_reason, e_state, e_reason)
        return fx
    finally:
        mcp.close()


def _mcp_template_state(mcp: _Mcp, who: str, tid: str, templates: list, full: bool) -> tuple[str, str]:
    if not tid:
        return MISSING, f"not registered for {who} (QA_FIXTURE_DIGISIGN_MINT_TEMPLATE_ID unset)"
    row = next((t for t in templates if isinstance(t, dict) and t.get("templateId") == tid), None)
    n = row.get("signerRoleCount") if row else None
    if not isinstance(n, int) or isinstance(n, bool):
        detail, why, refused = mcp.call("digisign_find_templates", {"templateId": tid})
        roles = detail.get("roles") if isinstance(detail, dict) else None
        if not isinstance(roles, list):
            if refused and full and row is None:
                return MISSING, f"{tid} is not on {who}'s account (absent from its full template list)"
            return UNKNOWN, why or f"{tid}: no role list in the answer"
        n = _signer_roles(roles)   # the detail lists copy roles too
        if n is None:
            return UNKNOWN, f"{tid}: a role in the detail answer is not recognised as signer or copy"
    if n >= 2:
        return PRESENT, f"{tid}: {n} signer roles (orders are set per envelope and checked there)"
    return MISSING, f"{tid}: {n} signer role(s); needs 2 signer roles"


def _mcp_envelope_state(mcp: _Mcp, who: str, eid: str) -> tuple[str, str]:
    if not eid:
        out, _, _ = mcp.call("digisign_list_envelopes", {"status": "out", "limit": 25})
        envs = out.get("envelopes") if isinstance(out, dict) else None
        seen = (f"; {who} has {len(envs)}{'+' if out.get('nextCursor') else ''} sent/in-progress envelope(s)"
                if isinstance(envs, list) else "")
        return UNKNOWN, f"no {who} envelope configured (QA_FIXTURE_DIGISIGN_MINT_ENVELOPE_ID unset){seen}"
    body, why, _ = mcp.call("digisign_get_envelope", {"envelopeId": eid})
    if not isinstance(body, dict):
        return UNKNOWN, f"envelope {eid}: {why} (not proof of absence)"
    for k in ("envelope", "result"):
        if isinstance(body.get(k), dict):
            body = body[k]
    raw = str(body.get("status") or body.get("envelopeStatus") or "")
    norm = re.sub(r"[\s_-]", "", raw.lower())
    if norm in _NOT_IN_PROGRESS:
        return MISSING, f"{eid} is {raw}; a progress case needs one that is sent and not finished"
    if norm not in _IN_PROGRESS:
        return UNKNOWN, f"{eid} status {raw or 'absent'} not recognised"
    orders = _orders(_items(body) or [])
    if orders is None:
        return UNKNOWN, f"{eid}: {raw}, but no signing order field in the MCP answer"
    if len(set(orders)) >= 2:
        return PRESENT, f"{eid}: {raw}, signing orders {sorted(set(orders))}"
    return MISSING, f"{eid}: {raw}, signing orders {sorted(set(orders))}; needs 2"


# ------------------------------------------------------------ MCP creds -----

def _pairs(raw: str) -> dict[str, str]:
    out = {}
    for part in raw.split(","):
        if "=" in part:
            k, v = part.split("=", 1)
            if k.strip() and v.strip():
                out[k.strip()] = v.strip()
    return out


MINT_EXIT = {0: PRESENT, 4: MISSING, 3: UNKNOWN}


def check_mcp_creds(*, runner: Runner | None = None, token_state: str = "unknown") -> Fixture:
    fx = Fixture("mcp-auth-creds", FIXTURES["mcp-auth-creds"])
    script = os.path.expanduser(settings.qa_fixture_mint_script.strip()) or str(DEFAULT_MINT)
    ids = [x.strip() for x in settings.qa_fixture_mcp_identities.split(",") if x.strip()]
    if not ids:
        fx.state, fx.reason = MISSING, "no MCP-auth identities configured (QA_FIXTURE_MCP_IDENTITIES)"
        return fx
    if not os.path.isfile(script):
        fx.state, fx.reason = UNKNOWN, f"mint script not found at {script}"
        return fx
    keychain = _pairs(settings.qa_fixture_mcp_cred_keychain)
    states = []
    for who in ids:
        rc, out, err = (runner or run)([script, who, "--check"], _timeout() + 5)
        line = (out.strip().splitlines() or err.strip().splitlines() or [f"exit {rc}"])[-1][:200]
        state = MINT_EXIT.get(rc, UNKNOWN) if rc is not None else UNKNOWN
        if rc == 2:
            line = f"mint not configured: {line}"
        states.append(state)
        where = ""
        if who in keychain:
            krc, _, _ = (runner or run)(["security", "find-generic-password", "-s", keychain[who], "-a", "email"], 10)
            where = " · in Keychain" if krc == 0 else " · not in Keychain"
        fx.details.append(f"{who}: {state} — {line}{where}")
    last = _last_mint()
    if last:
        fx.details.append(last)
    fx.state = MISSING if MISSING in states else UNKNOWN if UNKNOWN in states else PRESENT
    fx.reason = {PRESENT: "every identity's creds are in Vault",
                 MISSING: "creds missing from Vault for " + ", ".join(i for i, s in zip(ids, states) if s == MISSING),
                 UNKNOWN: "could not check " + ", ".join(i for i, s in zip(ids, states) if s == UNKNOWN)}[fx.state]
    return fx


def _last_mint() -> str | None:
    p = Path(MINT_STATE).expanduser()
    try:
        rows = json.loads(p.read_text())
    except (OSError, ValueError):
        return None
    if isinstance(rows, dict):
        rows = [rows]
    parts = []
    for r in rows if isinstance(rows, list) else []:
        if isinstance(r, dict) and r.get("identity"):
            parts.append(f"{r['identity']} {r.get('outcome', '?')} at {r.get('at', '?')}"
                         + (f" ({str(r['reason'])[:140]})" if r.get("reason") else ""))
    return ("last mint: " + "; ".join(parts)) if parts else None


# --------------------------------------------------------- SSO binding -----

def check_sso_binding(*, runner: Runner | None = None, token_state: str = "unknown") -> Fixture:
    fx = Fixture("sso-vault-binding", FIXTURES["sso-vault-binding"])
    path = settings.qa_fixture_sso_binding_path.strip().strip("/")
    group = settings.qa_fixture_sso_binding_group.strip() or "the group"
    if not path:
        fx.state, fx.reason = MISSING, "not registered: QA_FIXTURE_SSO_BINDING_PATH is not set"
        return fx
    caps = _caps(path, token_state, runner)
    fx.details.append(caps["text"])
    if caps["state"] != "ok":
        fx.state, fx.reason = UNKNOWN, (f"caps not read ({_token_reason(token_state)})"
                                        if caps["state"] == "not_checked" else caps["text"])
        return fx
    words = caps["caps"] or []
    if "read" in words or "root" in words:
        fx.state, fx.reason = PRESENT, f"{path} is readable, so {group}'s binding is in effect for this token"
    elif words == ["deny"]:
        fx.state, fx.reason = MISSING, (f"caps deny on {path}: {group} is not bound to the Vault app, or its "
                                        "policy does not grant this path, for the signed-in identity")
    else:
        fx.state, fx.reason = MISSING, f"caps on {path} are {', '.join(words)}, without read"
    return fx


# -------------------------------------------------------- Coach account -----

def check_coach_account(*, runner: Runner | None = None, token_state: str = "unknown",
                        transport: httpx.BaseTransport | None = None) -> Fixture:
    fx = Fixture("coach-qa-account", FIXTURES["coach-qa-account"])
    path = settings.qa_fixture_coach_vault_path.strip().strip("/")
    if not path:
        fx.state, fx.reason = MISSING, "not registered: QA_FIXTURE_COACH_VAULT_PATH is not set"
    else:
        fx.state, fx.reason = vault_listed(path, token_state=token_state, runner=runner or run)
        if fx.state == PRESENT:
            caps = _caps(path, token_state, runner)
            fx.details.append(caps["text"])
    url = settings.qa_fixture_coach_health_url.strip()
    if url:
        bad = _host_problem(url)
        if bad:
            fx.details.append(f"Coach API: not read ({bad})")
        else:
            try:
                with httpx.Client(timeout=HTTP_TIMEOUT, transport=transport, follow_redirects=False) as c:
                    code = c.get(url).status_code
                fx.details.append(f"Coach API answered HTTP {code} (reachability only; it says nothing of the account)")
            except httpx.HTTPError as e:
                fx.details.append(f"Coach API unreachable ({type(e).__name__})")
    return fx


# ------------------------------------------------------------- Cleanup -----

def check_cleanup(*, now: float | None = None) -> Fixture:
    fx = Fixture("throwaway-cleanup", FIXTURES["throwaway-cleanup"])
    p = Path(settings.qa_cleanup_state_file).expanduser()
    try:
        last = json.loads(p.read_text())
    except OSError:
        fx.state, fx.reason = UNKNOWN, "no qa-cleanup dry-run recorded yet (run `testplan qa-cleanup`)"
        return fx
    except ValueError:
        fx.state, fx.reason = UNKNOWN, f"{p} is not valid JSON"
        return fx
    at = float(last.get("at_epoch") or 0)
    age_h = ((now or time.time()) - at) / 3600 if at else None
    sources = last.get("sources") or []
    unread = [s.get("name", "?") for s in sources if not s.get("ok")]
    matches = last.get("matches") or []
    stale = [m for m in matches if m.get("eligible")]
    fx.details.append(f"last dry-run {last.get('at', '?')}: {len(sources)} source(s), {len(matches)} match(es), "
                      f"{len(stale)} old enough to delete")
    fx.details.append("deletion: " + ("never run unattended; each --apply needs Ram's go"))
    if not sources:
        fx.state, fx.reason = UNKNOWN, "the last dry-run had no source to read (QA_CLEANUP_MCP_* or --from)"
    elif age_h is None or age_h > 24 * 7:
        fx.state, fx.reason = UNKNOWN, "the last dry-run is more than 7 days old"
    elif stale:
        fx.state, fx.reason = MISSING, f"{len(stale)} throwaway record(s) wait for an approved --apply"
    elif unread:
        fx.state, fx.reason = UNKNOWN, f"source(s) not read in the last dry-run: {', '.join(unread)}"
    else:
        fx.state, fx.reason = PRESENT, "the last dry-run read every source and found nothing waiting"
    return fx


# ---------------------------------------------------------------- run ------

def check_all(only: list[str] | None = None, *, runner: Runner | None = None,
              transport: httpx.BaseTransport | None = None) -> dict:
    """Every fixture (or ``only``). Raises ValueError on an unknown fixture id."""
    wanted = only or list(FIXTURES)
    bad = [w for w in wanted if w not in FIXTURES]
    if bad:
        raise ValueError(f"unknown fixture(s): {', '.join(bad)} (have: {', '.join(FIXTURES)})")
    needs_vault = {"mcp-auth-creds", "sso-vault-binding", "coach-qa-account"} & set(wanted)
    token = _vault_token(runner) if needs_vault else {"state": "unknown", "text": "not needed"}
    out: list[Fixture] = []
    for fid in wanted:
        if fid == "digisign-fixtures":
            out.append(check_digisign(runner=runner, transport=transport))
        elif fid == "mcp-auth-creds":
            out.append(check_mcp_creds(runner=runner, token_state=token["state"]))
        elif fid == "sso-vault-binding":
            out.append(check_sso_binding(runner=runner, token_state=token["state"]))
        elif fid == "coach-qa-account":
            out.append(check_coach_account(runner=runner, token_state=token["state"], transport=transport))
        else:
            out.append(check_cleanup())
    counts = {s: sum(1 for f in out if f.state == s) for s in (PRESENT, MISSING, UNKNOWN)}
    code = EXIT_MISSING if counts[MISSING] else EXIT_UNKNOWN if counts[UNKNOWN] else EXIT_OK
    return {"checked_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "vault": token.get("text", ""),
            "fixtures": [asdict(f) for f in out], "summary": counts, "exit_code": code}
