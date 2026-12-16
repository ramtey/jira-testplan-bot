"""Shared test-account guard (n35): runners must leave shared logins as found.

Integ QA logins are shared by people, runners and Swarm. A runner that saves a
setting on one (the SK-3261 Swarm pilot nearly changed an agent's license
number, which Send Disclosures reads) breaks the next person's test with
nothing to show why. Two layers:

* a prompt rule listing each protected account's fields (``prompt_lines``):
  never change them; a case that needs to is not_run permission_denied;
* where a read path exists, a snapshot before the leg and a check after it
  (``snapshot`` / ``verify``): a change is reported loudly with the value to
  put back. The dispatcher never writes to an account itself.

The accounts live in a local JSON file (``settings.uat_protected_accounts_file``,
default ``~/.config/jira-testplan-bot/protected-accounts.json``), never in the
repo, which is public. Shape (see agents/qa-runner/protected-accounts.example.json):

    {"accounts": [
      {"alias": "shared-agent", "who": "integ agent login",
       "fields": ["licenseNumber"],
       "never_touch": ["its unsent e-sign draft"],
       "read": {"login": "forms-integ", "base_url": "https://forms.example.com",
                "match": "/users/api/user-profiles/[^/]+$", "root": "result"}}]}

``read.login`` is a runner login label: its saved web session
(``uat_run_cmd.session_file``) is what account-read.cjs opens. An account with
no ``read`` is covered by the prompt rule only.

Values never go to the console, the backend or Mongo: those get a short
fingerprint per field. The values themselves go to a 0600 file in the run's
evidence folder, so a person can put a changed field back.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

from .config import settings

READ_TIMEOUT_S = 120
_ALIAS = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,40}$")
_FIELD = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]{0,80}$")


class GuardConfigError(ValueError):
    pass


def config_path() -> Path:
    return Path(os.path.expanduser(settings.uat_protected_accounts_file or ""))


def load_accounts(path: str | Path | None = None) -> list[dict]:
    """The protected accounts, or [] when none are configured. A file that
    exists but is malformed raises GuardConfigError: a typo must not quietly
    switch the guard off."""
    p = Path(os.path.expanduser(str(path))) if path else config_path()
    if not str(p) or str(p) == "." or not p.exists():
        return []
    try:
        data = json.loads(p.read_text())
    except (OSError, ValueError) as e:
        raise GuardConfigError(f"{p} could not be read: {type(e).__name__}")
    accounts = data.get("accounts") if isinstance(data, dict) else None
    if not isinstance(accounts, list):
        raise GuardConfigError(f"{p} must hold {{\"accounts\": [...]}}")
    for a in accounts:
        if not isinstance(a, dict) or not _ALIAS.match(str(a.get("alias") or "")):
            raise GuardConfigError(f"{p}: every account needs an alias (letters, digits, . _ - and spaces)")
        fields = a.get("fields") or []
        if not isinstance(fields, list) or not all(isinstance(f, str) and 0 < len(f) <= 80 for f in fields):
            raise GuardConfigError(f"{p}: account {a['alias']} fields must be a list of names")
        read = a.get("read")
        if read is not None:
            # Read fields are response keys; prompt-only ones may be plain words.
            if not all(_FIELD.match(f) for f in fields):
                raise GuardConfigError(f"{p}: account {a['alias']} has a read, so its fields must be response keys")
            if not isinstance(read, dict) or not all(read.get(k) for k in ("login", "base_url", "match")):
                raise GuardConfigError(f"{p}: account {a['alias']} read needs login, base_url and match")
            if not re.fullmatch(r"[a-z0-9-]+", str(read["login"])):
                raise GuardConfigError(f"{p}: account {a['alias']} read.login must be a runner login label")
            if not str(read["base_url"]).startswith("https://"):
                raise GuardConfigError(f"{p}: account {a['alias']} read.base_url must be https")
            try:
                re.compile(read["match"])
            except re.error:
                raise GuardConfigError(f"{p}: account {a['alias']} read.match is not a valid regex")
            if not fields:
                raise GuardConfigError(f"{p}: account {a['alias']} has a read but no fields to read")
    return accounts


def prompt_lines(accounts: list[dict]) -> list[str]:
    """The runner's rule, one line per account plus the rule itself."""
    if not accounts:
        return []
    lines = ["protected_accounts: shared test logins. Never change a listed field or item on them, "
             "in the app, over HTTP or through any tool. A case whose steps would change one is "
             "not_run permission_denied 'would change <account> <field>' unless the plan gives the exact "
             "value to restore and you restore it in the same case. If one changed anyway, put the old "
             "value back and say so in that case's evidence. Where it can read them, the dispatcher "
             "compares them before and after this leg."]
    for a in accounts:
        parts = []
        if a.get("fields"):
            parts.append("fields " + ", ".join(a["fields"]))
        if a.get("never_touch"):
            parts.append("never touch " + "; ".join(str(x) for x in a["never_touch"]))
        who = f" ({a['who']})" if a.get("who") else ""
        lines.append(f"  - {a['alias']}{who}: {'; '.join(parts) or 'no persistent settings'}")
    return lines


def fingerprint(value: Any) -> str:
    """A short stable fingerprint of a value; None and '' read as unset."""
    if value is None or value == "":
        return "unset"
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()[:10]


Reader = Callable[[dict, dict], dict]


def read_command(account: dict, scripts_dir: str, session_file: Callable[[str], Path]) -> list[str]:
    read = account["read"]
    return ["bash", f"{os.path.expanduser(scripts_dir)}/account-read.sh", read["base_url"],
            str(session_file(read["login"])), read["match"],
            ",".join(_path(read, f) for f in account["fields"])]


def _path(read: dict, field: str) -> str:
    """The field's path in the response: read.root (e.g. "result", for an API
    that wraps its body) then the field name."""
    root = str(read.get("root") or "").strip(".")
    return f"{root}.{field}" if root else field


def run_reader(cmd: list[str], env: dict | None = None) -> dict:
    """Run account-read.cjs; its one JSON line, or {"ok": False, "error"}."""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=READ_TIMEOUT_S,
                           stdin=subprocess.DEVNULL, env=env)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"timed out after {READ_TIMEOUT_S}s"}
    except OSError as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}
    line = (r.stdout.strip().splitlines() or [""])[-1]
    try:
        out = json.loads(line)
    except ValueError:
        return {"ok": False, "error": f"exit {r.returncode}: {(line or r.stderr.strip())[-200:]}"}
    return out if isinstance(out, dict) else {"ok": False, "error": "reader printed no object"}


def snapshot(accounts: list[dict], *, reader: Callable[[dict], dict]) -> dict:
    """{alias: {"values": {field: value}, "error": str|None}} for every
    account with a read path; the others are listed as prompt-only."""
    taken: dict[str, dict] = {}
    for a in accounts:
        if not a.get("read"):
            taken[a["alias"]] = {"values": None, "error": None, "prompt_only": True}
            continue
        got = reader(a)
        if got.get("ok") and isinstance(got.get("fields"), dict):
            taken[a["alias"]] = {"values": {f: got["fields"].get(_path(a["read"], f)) for f in a["fields"]},
                                 "error": None}
        else:
            taken[a["alias"]] = {"values": None, "error": str(got.get("error") or "unreadable")[:300]}
    return taken


def public(snap: dict) -> dict:
    """The snapshot with each value replaced by its fingerprint."""
    out = {}
    for alias, s in snap.items():
        row = {k: v for k, v in s.items() if k != "values"}
        if s.get("values") is not None:
            row["fingerprints"] = {f: fingerprint(v) for f, v in s["values"].items()}
        out[alias] = row
    return out


def verify(before: dict, after: dict) -> dict:
    """{"changed": [{alias, field, before, after}] (fingerprints only),
    "unverified": [{alias, why}], "checked": [alias]}."""
    changed, unverified, checked = [], [], []
    for alias, b in before.items():
        if b.get("prompt_only"):
            continue
        a = after.get(alias) or {}
        if b.get("values") is None or a.get("values") is None:
            why = b.get("error") and f"before: {b['error']}" or a.get("error") and f"after: {a['error']}" or "not read"
            unverified.append({"alias": alias, "why": why})
            continue
        checked.append(alias)
        for f, v in b["values"].items():
            if fingerprint(v) != fingerprint(a["values"].get(f)):
                changed.append({"alias": alias, "field": f, "before": fingerprint(v),
                                "after": fingerprint(a["values"].get(f))})
    return {"changed": changed, "unverified": unverified, "checked": checked}


def save_values(evidence_dir: str | Path, when: str, snap: dict) -> Path | None:
    """Write the raw values (for a person to restore from) to a 0600 file."""
    values = {alias: s["values"] for alias, s in snap.items() if s.get("values") is not None}
    if not values:
        return None
    p = Path(evidence_dir) / f"account-guard-{when}.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump({"taken_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "values": values}, fh, indent=1)
    return p


def summary_line(result: dict, before_file: Path | None) -> str | None:
    """The leg detail line when something changed, else None."""
    if not result["changed"]:
        return None
    what = ", ".join(f"{c['alias']}.{c['field']}" for c in result["changed"])
    where = f"; the before values are in {before_file}" if before_file else ""
    return f"ACCOUNT CHANGED during the leg: {what} (restore them{where})"
