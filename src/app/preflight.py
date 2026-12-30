"""Pre-flight for a gap worker (n73): ``testplan uat-gap KEY --preflight``.

One line before a worker starts, so it knows what it can do:

    preflight: vault npe token ok (TTL 5h12m) · caps on fnf/app/integ-west: read · sim: needed (6)

* **Vault token**: ``<script> npe check`` (``UAT_PREFLIGHT_VAULT_SCRIPT``).
  The wrapper prints one line with the TTL only and never logs in; exit 0 ok,
  3 no valid token, 4 Vault unreachable, 5 TTL too low. Preflight never runs
  a login and never prints the wrapper's raw output, only the TTL it parsed.
* **Vault caps**: ``<script> npe caps <mount> <path>`` for each KV path the
  open cases name (``runner_capabilities.vault_paths``) or ``--vault-path``,
  only once the token checked out. A prod path is named, not checked.
* **sim / card host / sentry**: counted from the gap's capability labels.
  With needs-sentry cases, ``sentry_check.probe`` reads the Sentry token from
  Vault and makes one GET (n77): "read ok", "unknown, not checked: <why>", or
  "needs-sentry (<owner>): no Sentry token in Vault ..." when a person has to
  add one.

Unknown is never failure (the repo's recurring bug class: a transient failure
stated as a fact). Vault unreachable, a timeout, an unparsed answer: the line
says the state is unknown, and caps are "not checked", never "denied".
"""

from __future__ import annotations

import os
import re
import subprocess
from typing import Callable

from .config import settings
from . import runner_capabilities as caps_mod

VAULT_ENV = "npe"
MAX_CAPS_PATHS = 3
KNOWN_CAPS = frozenset({"create", "read", "update", "patch", "delete", "list", "sudo", "deny",
                        "root", "subscribe", "recover"})
_TTL_RE = re.compile(r"\bttl (\d+h\d{2}m)\b")
_PATH_OK = re.compile(r"^[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+$")

# (argv) -> (exit code or None on timeout/launch failure, stdout, why)
Runner = Callable[[list[str], int], tuple["int | None", str, str]]


def script_path() -> str:
    return os.path.expanduser(settings.uat_preflight_vault_script.strip())


def _run(argv: list[str], timeout: int) -> tuple[int | None, str, str]:
    """Run the wrapper with no terminal (so it can never open a login). Never raises."""
    env = {**os.environ, "VAULT_CHECK_TIMEOUT": str(max(3, min(10, timeout - 5)))}
    try:
        p = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                           timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        return None, "", f"timed out after {timeout}s"
    except OSError as e:
        return None, "", f"could not start ({type(e).__name__})"
    return p.returncode, p.stdout or "", ""


def check_token(*, runner: Runner | None = None) -> dict:
    """``{"state", "ttl", "text"}``; state ok / ttl_low / no_token / unknown / not_configured."""
    script = script_path()
    if not script:
        return {"state": "not_configured", "ttl": None,
                "text": "vault: not checked (UAT_PREFLIGHT_VAULT_SCRIPT unset)"}
    if not os.path.isfile(script):
        return {"state": "not_configured", "ttl": None,
                "text": "vault: not checked (UAT_PREFLIGHT_VAULT_SCRIPT names no file)"}
    timeout = max(5, settings.uat_preflight_vault_timeout_seconds)
    rc, out, why = (runner or _run)([script, VAULT_ENV, "check"], timeout)
    ttl_m = _TTL_RE.search(out)
    ttl = ttl_m.group(1) if ttl_m else None
    if rc == 0:
        if ttl:
            return {"state": "ok", "ttl": ttl, "text": f"vault {VAULT_ENV} token ok (TTL {ttl})"}
        if "no expiry" in out:
            return {"state": "ok", "ttl": None, "text": f"vault {VAULT_ENV} token ok (no expiry)"}
        return {"state": "ok", "ttl": None, "text": f"vault {VAULT_ENV} token ok (TTL not shown)"}
    if rc == 3:
        return {"state": "no_token", "ttl": None,
                "text": f"vault {VAULT_ENV}: no valid token (missing or expired; a person signs in, "
                        "preflight never does)"}
    if rc == 5:
        return {"state": "ttl_low", "ttl": ttl,
                "text": f"vault {VAULT_ENV} token TTL {ttl or 'low'}: too low for a run, a person signs in again"}
    if rc == 4:
        why = "Vault unreachable (VPN?)"
    elif rc is not None:
        why = f"check exited {rc}"
    return {"state": "unknown", "ttl": None,
            "text": f"vault {VAULT_ENV} token: unknown ({why}); not a failure, re-run preflight"}


def check_caps(path: str, *, token_state: str, runner: Runner | None = None) -> dict:
    """``{"path", "state", "caps", "text"}``; state ok / not_checked / unknown."""
    mount, _, rest = path.partition("/")
    if token_state != "ok":
        reason = {"no_token": "no valid token", "ttl_low": "token TTL too low",
                  "not_configured": "Vault not checked"}.get(token_state, "token state unknown")
        return {"path": path, "state": "not_checked", "caps": None,
                "text": f"caps on {path}: not checked ({reason})"}
    timeout = max(5, settings.uat_preflight_vault_timeout_seconds)
    rc, out, why = (runner or _run)([script_path(), VAULT_ENV, "caps", mount, rest], timeout)
    lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
    words = [w.strip() for w in (lines[-1] if lines else "").split(",") if w.strip()]
    if rc == 0 and words and all(w in KNOWN_CAPS for w in words):
        shown = ", ".join(words)
        if words == ["deny"]:
            shown = "deny (no access)"
        return {"path": path, "state": "ok", "caps": words, "text": f"caps on {path}: {shown}"}
    if rc == 3:
        why = "the token lapsed between check and caps"
    elif rc is not None:
        why = f"caps exited {rc}" if rc else "unparsed answer"
    return {"path": path, "state": "unknown", "caps": None,
            "text": f"caps on {path}: unknown ({why})"}


def _paths(gap: dict, explicit: list[str]) -> list[dict]:
    out, seen = [], set()
    for p in explicit:
        if p not in seen:
            seen.add(p)
            out.append({"path": p, "env": VAULT_ENV, "source": "--vault-path"})
    open_ids = set(gap.get("worker_case_ids") or [])
    ordered = sorted(gap.get("gap") or [], key=lambda g: g["id"] not in open_ids)
    for g in ordered:
        for vp in g.get("vault_paths") or []:
            if vp["path"] not in seen:
                seen.add(vp["path"])
                out.append({**vp, "source": g["id"]})
    return out


def valid_vault_path(path: str) -> bool:
    return bool(_PATH_OK.match(path or "")) and ".." not in path


def run(gap: dict, *, vault_paths: list[str] | None = None, runner: Runner | None = None,
        sentry_probe: Callable[[], dict] | None = None) -> dict:
    """The preflight for one gap payload: token, caps, capability counts, and ``line``.

    When open cases need Sentry, ``sentry_check.probe`` (or ``sentry_probe``)
    says whether a read is possible right now; ``sentry`` holds its answer."""
    token = check_token(runner=runner)
    checks = []
    for vp in _paths(gap, vault_paths or [])[:MAX_CAPS_PATHS]:
        if vp["env"] != VAULT_ENV:
            checks.append({"path": vp["path"], "state": "not_checked", "caps": None,
                           "text": f"caps on {vp['path']}: not checked ({vp['env']} Vault; preflight "
                                   f"reads {VAULT_ENV} only)", "source": vp["source"]})
            continue
        checks.append({**check_caps(vp["path"], token_state=token["state"], runner=runner),
                       "source": vp["source"]})
    buckets = gap.get("capability_buckets") or {}
    needs_vault = len(buckets.get(caps_mod.NEEDS_VAULT_CAPS) or [])
    parts = [token["text"]]
    parts += [c["text"] for c in checks]
    if needs_vault and not checks:
        parts.append(f"vault path: none named in {needs_vault} case(s) that need Vault "
                     "(pass --vault-path <mount>/<path>)")
    n_sim = len(buckets.get(caps_mod.NEEDS_SIM) or [])
    parts.append(f"sim: needed ({n_sim})" if n_sim else "sim: not needed")
    n_card = len(buckets.get(caps_mod.NEEDS_CARD_HOST) or [])
    if n_card:
        parts.append(f"card host: needed ({n_card})")
    n_manual = len(buckets.get(caps_mod.MANUAL_ONLY) or [])
    if n_manual:
        parts.append(f"manual-only: {n_manual} (a person runs them)")
    sentry = None
    n_sentry = len(buckets.get(caps_mod.NEEDS_SENTRY) or [])
    if n_sentry:
        if sentry_probe is None:
            from . import sentry_check

            sentry = sentry_check.probe()
        else:
            sentry = sentry_probe()
        parts.append(f"sentry: needed ({n_sentry}), {sentry['text']}")
    return {"vault_token": token, "vault_caps": checks, "sentry": sentry,
            "needs": {k: len(v) for k, v in buckets.items()},
            "line": "preflight: " + " · ".join(parts)}
