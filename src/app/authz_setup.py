"""Setup helpers for ``testplan authz-check`` (n38): what is missing, and safe ways to fill it.

Nothing here touches the network. It reads and writes local files and the
login Keychain only.

* :func:`preflight` lists every gap between the local config and a runnable
  check (targets file, object ids, Keychain items, issuers, protected-account
  identities, kill switch, go token) with the exact command that closes each.
  Keychain items are checked by name only, unless ``check_tokens`` asks for a
  local decode (issuer, expiry, identity), which never prints a value.
* :func:`store_token` puts a token in the Keychain through ``security -i`` on
  stdin, never argv, after the same local checks a run makes. ``security -i``
  splits input lines at 4 KiB and echoes the overflow as an "unknown command",
  so a longer token is refused before anything is sent to it, and its output
  is captured, never shown. What it knows is wrong (prod or unlisted issuer,
  expiring, a protected shared login) is refused; what it cannot confirm (an
  unknown identity, or the same account as the other letter's slot) is stored
  with warnings, and ``authz-check --go`` refuses that slot until it is fixed.
* :func:`read_token_file` / :func:`shred_file` take a token from a private
  file (``--from-file``, ``--delete``).
* :func:`set_object_id` writes one route's ``b_object_id`` into the targets
  file in place (comments and layout kept), with a backup and a re-check.
* :func:`add_identity` adds a login identity to one protected account in the
  n35 protected-accounts file, with a backup and a re-check by the n35 loader.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from . import authz_check as ac

Runner = Callable[..., subprocess.CompletedProcess]

KEYCHAIN_ACCOUNT = "tpb-authz"
# `security -i` reads 4 KiB lines; the command around the token is < 200 bytes.
MAX_TOKEN_CHARS = 3500
_JWT = re.compile(r"^[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*$")
_OBJECT_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_IDENTITY = re.compile(r"^[A-Za-z0-9._%+@-]{2,200}$")


# --- preflight -----------------------------------------------------------------------


@dataclass
class Item:
    status: str  # ok | gap | warn | info
    what: str
    fix: str = ""


def keychain_has(service: str, run: Optional[Runner] = None) -> bool:
    """True when a generic-password item named ``service`` exists. Reads
    attributes only (no ``-w``), and discards them."""
    run = run or subprocess.run
    try:
        r = run(["security", "find-generic-password", "-s", service], capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0


def token_services(config: dict) -> dict[str, dict[str, list[str]]]:
    """{service: {"which": "a"|"b", "products": [...]}} for every product in the file."""
    out: dict[str, dict] = {}
    for product in sorted(config.get("products") or {}):
        for which, svc in ac.keychain_services(config, product).items():
            entry = out.setdefault(svc, {"which": which, "products": []})
            entry["products"].append(product)
    return out


def _mode_ok(path: Path) -> bool:
    try:
        return not (path.stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO))
    except OSError:
        return False


def preflight(targets: Path, protected_path: Optional[str], *, run: Optional[Runner] = None,
              check_tokens: bool = False, now: Optional[datetime] = None,
              load_protected: Optional[Callable[[Optional[str]], list[dict]]] = None) -> list[Item]:
    items: list[Item] = []
    run = run or subprocess.run
    now = now or datetime.now(timezone.utc)
    example = "securitytests/authz_targets.example.yaml"

    # 1. targets file
    try:
        config = ac.load_targets(targets)
    except ac.Refused as e:
        return [Item("gap", f"targets file: {e}",
                     f"cp {example} {targets} && chmod 600 {targets}, then fill in hosts, issuers and routes")]
    items.append(Item("ok", f"targets file {targets}"))
    if not _mode_ok(targets):
        items.append(Item("gap", f"targets file {targets} is readable by other users", f"chmod 600 {targets}"))

    # 2. hosts
    try:
        hosts = ac.allowed_hosts(config)
        items.append(Item("ok", f"allowed hosts: {', '.join(sorted(hosts))}"))
    except ac.Refused as e:
        items.append(Item("gap", f"allowed hosts: {e}", f"edit allowed_hosts in {targets}"))

    # 3. routes and object ids
    plan = None
    try:
        plan = ac.build_plan(config, preview=True)
    except ac.Refused as e:
        items.append(Item("gap", f"routes: {e}", f"edit routes in {targets}"))
    if plan:
        have = len(plan.routes) - len(plan.missing_objects)
        items.append(Item("ok" if not plan.missing_objects else "info",
                          f"object ids: {have} of {len(plan.routes)} routes have one"
                          + ("" if not plan.missing_objects else "; each gap below needs an object account B owns")))
        # Routes of one product that share a placeholder read the same object:
        # one id, one command.
        by_id = {r["id"]: r for r in config["routes"] if isinstance(r, dict)}
        groups: dict[tuple[str, str], list[str]] = {}
        for rid in plan.missing_objects:
            raw = by_id.get(rid, {})
            hint = str(raw.get("b_object_id") or "")
            groups.setdefault((str(raw.get("product")), hint or f"unset:{rid}"), []).append(rid)
        for (product, hint), rids in groups.items():
            what = f"  [{ac.product_name(config, product)}] route{'s' if len(rids) > 1 else ''} " \
                f"{', '.join(rids)}: no object id" + ("" if hint.startswith("unset:") else f" (placeholder {hint})")
            items.append(Item("gap", what, f"testplan authz-setup object {','.join(rids)} <id>"))

    # 4. issuers and Keychain items, per product
    products = sorted({r.product for r in plan.routes}) if plan else sorted(config.get("products") or {})
    for product in products:
        issuers = list((config["products"].get(product) or {}).get("token_issuers") or [])
        bad = [i for i in issuers if "prod" in str(i).lower()]
        if not issuers or bad:
            items.append(Item("gap", f"{product}: token_issuers {'missing' if not issuers else 'look like prod'}",
                              f"edit products.{product}.token_issuers in {targets} (non-prod issuers only)"))
    services = {svc: v for svc, v in token_services(config).items() if set(v["products"]) & set(products)}
    present: dict[str, bool] = {}
    for svc, v in sorted(services.items()):
        present[svc] = keychain_has(svc, run)
        which = v["which"].upper()
        flag = "" if _shared_service(config, svc) else f" --product {v['products'][0]}"
        items.append(Item("ok" if present[svc] else "gap",
                          f"Keychain {svc} (account {which}; {', '.join(v['products'])}): "
                          f"{'present' if present[svc] else 'missing'}",
                          "" if present[svc] else
                          f"testplan authz-setup token --account {v['which']}{flag} --from-clipboard"))

    # 5. protected accounts
    protected: list[dict] = []
    try:
        protected = (load_protected or _load_protected)(protected_path)
    except ac.Refused as e:
        items.append(Item("gap", f"protected accounts: {e}", "fix the protected-accounts JSON"))
    else:
        if not protected:
            items.append(Item("gap", "protected accounts: none configured, so the shared-account guard cannot run",
                              "list the shared QA logins in the n35 protected-accounts file"))
        else:
            empty = [str(a.get("alias")) for a in protected
                     if not [i for i in a.get("identities") or [] if str(i).strip()]]
            items.append(Item("ok" if not empty else "info",
                              f"protected accounts: {len(protected) - len(empty)} of {len(protected)} list "
                              "login identities"))
            # A warning, not a gap: tokens can still be stored and planned,
            # but no token's identity is confirmed until these are listed,
            # so --go refuses.
            for alias in empty:
                items.append(Item("warn", f"  {alias}: no identities (login email or Okta sub); --go refuses "
                                          "until listed",
                                  f"testplan authz-setup identity {alias} <login email>"))

    # 6. tokens, decoded locally (opt-in)
    if check_tokens and plan and not plan.local:
        items += _check_tokens(config, plan, protected, present, run, now)

    # 7. kill switch, evidence, approval, heads-up
    stop = ac.stop_file(config)
    items.append(Item("gap" if stop.exists() else "ok",
                      f"kill switch {stop}: {'ON (a run would refuse)' if stop.exists() else 'off'}",
                      f"rm {stop}" if stop.exists() else ""))
    items.append(Item("info", f"evidence folder: {ac.evidence_dir(config)} (made on the first run, mode 700)"))
    if plan:
        today = ac.pt_today(now)
        if plan.missing_objects:
            items.append(Item("info", "go token: none until every route has an object id"))
        else:
            items.append(Item("info", f"go token for today (PT {today}) and this route set: {plan.go_token(today)}"))
    items.append(Item("info", "heads-up: not checkable here; pass --heads-up-sent only after Ram has told the owners"))
    return items


def _shared_service(config: dict, svc: str) -> bool:
    """True when ``svc`` is the account-wide default (no --product needed)."""
    accounts = config.get("accounts") or {}
    defaults = {str((accounts.get(k) or {}).get("keychain") or ac.DEFAULT_KEYCHAIN[k]) for k in ("a", "b")}
    return svc in defaults


def _load_protected(path: Optional[str]) -> list[dict]:
    from . import account_guard

    try:
        return account_guard.load_accounts(path)
    except account_guard.GuardConfigError as e:
        raise ac.Refused(f"the protected-accounts file is unreadable ({e})")


def _check_tokens(config: dict, plan: ac.Plan, protected: list[dict], present: dict[str, bool], run: Runner,
                  now: datetime) -> list[Item]:
    items: list[Item] = []
    for product in sorted({r.product for r in plan.routes}):
        services = ac.keychain_services(config, product)
        if not all(present.get(s) for s in services.values()):
            continue
        issuers = list((config["products"][product] or {}).get("token_issuers") or [])
        facts = {}
        for k, svc in services.items():
            fix = (f"testplan authz-setup token --account {k} --from-clipboard"
                   + ("" if _shared_service(config, svc) else f" --product {product}"))
            try:
                tok = ac.read_keychain(svc, run)
                facts[k] = ac.check_token(tok, which=k.upper(), issuers=issuers, protected=protected,
                                          now=now.timestamp(), strict=False)
            except ac.Refused as e:
                items.append(Item("gap", f"{product} token {k.upper()}: {e}", fix))
                continue
            for w in facts[k]["warnings"]:
                items.append(Item("warn", f"slot {svc} ({product} account {k.upper()}): identity unconfirmed: {w}; "
                                          "--go refuses this slot", ""))
        if len(facts) == 2:
            if facts["a"]["identity"] == facts["b"]["identity"]:
                items.append(Item("warn", f"{product}: tokens A and B are the same account "
                                          f"({services['a']}, {services['b']}); --go refuses",
                                  "store account A's token under A and account B's under B"))
            elif not (facts["a"]["warnings"] or facts["b"]["warnings"]):  # warned above otherwise
                left = min(f["minutes_left"] for f in facts.values())
                items.append(Item("ok", f"{product} tokens A #{facts['a']['identity']} and B "
                                        f"#{facts['b']['identity']}: issuer ok, not protected, {left} min left"))
    return items


def render(items: list[Item]) -> list[str]:
    mark = {"ok": "ok ", "gap": "GAP", "warn": "WRN", "info": " - "}
    out = []
    for it in items:
        out.append(f"[{mark[it.status]}] {it.what}")
        if it.fix:
            out.append(f"        fix: {it.fix}")
    gaps = sum(1 for it in items if it.status == "gap")
    warns = sum(1 for it in items if it.status == "warn")
    if gaps:
        tail = "nothing can run until 0"
    elif warns:
        tail = (f"{warns} identity warning(s): --dry-run works, but --go refuses until they are fixed")
    else:
        tail = "ready for --dry-run and Ram's go"
    out.append(f"{gaps} gap(s); {tail}")
    return out


# --- token store -------------------------------------------------------------------------


def _security_line(service: str, token: str) -> str:
    return f"add-generic-password -U -s {service} -a {KEYCHAIN_ACCOUNT} -w {token}\n"


def store_token(config: dict, *, which: str, product: Optional[str], token: str, protected: list[dict],
                run: Optional[Runner] = None, now: Optional[float] = None) -> dict:
    """Check ``token`` locally, store it, read it back by hash. Returns safe
    facts (service, products, issuer host, minutes left, identity fingerprint).
    Raises Refused; never includes the token in a message."""
    run = run or subprocess.run
    which = which.lower()
    if which not in ("a", "b"):
        raise ac.Refused("--account must be a or b")
    token = token.strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    if not token:
        raise ac.Refused("no token given")
    if not _JWT.match(token):
        raise ac.Refused("that is not a JWT (three base64url parts); paste the access token itself")
    if len(token) > MAX_TOKEN_CHARS:
        raise ac.Refused(f"token is {len(token)} chars; the Keychain helper takes at most {MAX_TOKEN_CHARS}")

    services = token_services(config)
    if product:
        if product not in (config.get("products") or {}):
            raise ac.Refused(f"unknown product {product!r}; known: {', '.join(sorted(config.get('products') or {}))}")
        service = ac.keychain_services(config, product)[which]
    else:
        service = str(((config.get("accounts") or {}).get(which) or {}).get("keychain") or ac.DEFAULT_KEYCHAIN[which])
    users = (services.get(service) or {}).get("products") or []
    if not users:
        per = sorted(p for p, v in (config.get("products") or {}).items() if (v or {}).get("keychain"))
        raise ac.Refused(f"no product reads {service}; pass --product ({', '.join(per) or 'see the targets file'})")
    issuers = sorted({str(i) for p in users for i in (config["products"][p] or {}).get("token_issuers") or []})
    # Refuses what is known to be wrong (prod or unlisted issuer, expiring,
    # a protected shared login); what cannot be confirmed comes back as
    # warnings and is stored: authz-check --go re-checks strictly.
    facts = ac.check_token(token, which=which.upper(), issuers=issuers, protected=protected, now=now,
                           strict=False)
    warnings = list(facts.pop("warnings", []))

    other = "b" if which == "a" else "a"
    other_svc = (ac.keychain_services(config, users[0]) or {}).get(other)
    if other_svc and keychain_has(other_svc, run):
        try:
            other_claims = ac.jwt_claims(ac.read_keychain(other_svc, run)) or {}
        except ac.Refused:
            other_claims = {}
        if other_claims and ac.identity_fingerprint(other_claims) == facts["identity"]:
            warnings.append(f"this token is the same account as the one stored for {other.upper()} "
                            f"({other_svc}); A and B must be different accounts")

    try:
        r = run(["security", "-i"], input=_security_line(service, token), capture_output=True, text=True,
                timeout=20)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise ac.Refused(f"could not write the Keychain item {service} ({e.__class__.__name__})")
    if r.returncode != 0:
        raise ac.Refused(f"the Keychain refused to store {service} (exit {r.returncode}); is it locked?")
    stored = ac.read_keychain(service, run)
    if hashlib.sha256(stored.encode()).digest() != hashlib.sha256(token.encode()).digest():
        raise ac.Refused(f"{service} was written but reads back different; run it again")
    return {"service": service, "products": users, **facts, "warnings": warnings}


# A token file is a JWT on one line; anything far bigger is not one.
MAX_TOKEN_FILE_BYTES = 16 * 1024


def read_token_file(path: Path) -> str:
    """The token in ``path``, whitespace stripped. Refuses a file that is not
    a regular file you own and only you can read (mode 600 or 400), a link,
    or one too big to hold a token. Never includes the contents in a message."""
    path = Path(path).expanduser()
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        raise ac.Refused(f"no token file at {path}")
    except OSError as e:
        raise ac.Refused(f"cannot read the token file {path} ({e.__class__.__name__})")
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise ac.Refused(f"{path} is not a regular file (links are refused)")
    if st.st_uid != os.getuid():
        raise ac.Refused(f"{path} is not owned by you; refusing to read a token from it")
    mode = stat.S_IMODE(st.st_mode)
    if mode & 0o077:
        raise ac.Refused(f"{path} is mode {mode:o}; a token file must be readable by you only "
                         f"(chmod 600 {path})")
    if st.st_size > MAX_TOKEN_FILE_BYTES:
        raise ac.Refused(f"{path} is {st.st_size} bytes; a token file holds one token")
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "rb") as f:
            data = f.read(MAX_TOKEN_FILE_BYTES + 1)
    except OSError as e:
        raise ac.Refused(f"cannot read the token file {path} ({e.__class__.__name__})")
    try:
        return data.decode("utf-8").strip()
    except UnicodeDecodeError:
        raise ac.Refused(f"{path} is not text; a token file holds one token")


def shred_file(path: Path) -> None:
    """Overwrite ``path`` with zeros, flush it to disk, then unlink it (what
    ``rm -P`` did). Raises Refused when it cannot."""
    path = Path(path).expanduser()
    try:
        size = os.lstat(path).st_size
        fd = os.open(path, os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0))
        try:
            os.write(fd, b"\0" * size)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.unlink(path)
    except OSError as e:
        raise ac.Refused(f"stored, but could not delete {path} ({e.__class__.__name__}); remove it: rm -P {path}")


def read_clipboard(run: Optional[Runner] = None, clear: bool = True) -> str:
    """The clipboard text (macOS pbpaste), then the clipboard emptied."""
    run = run or subprocess.run
    try:
        r = run(["pbpaste"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise ac.Refused(f"could not read the clipboard ({e.__class__.__name__})")
    text = r.stdout or ""
    if clear:
        try:
            run(["pbcopy"], input="", capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            pass
    return text


# --- object ids ----------------------------------------------------------------------


_ROUTE_START = re.compile(r"^\s*-\s*\{?\s*id:\s*[\"']?(?P<id>[a-z0-9-]+)[\"']?\s*[,}\s#]")
_OBJECT_LINE = re.compile(r"(?P<key>\bb_object_id:\s*)(?P<val>\"[^\"\n]*\"|'[^'\n]*'|[^,}\n#]*[^,}\n#\s])")


def _backup(path: Path) -> Path:
    bak = path.with_name(f"{path.name}.bak-{time.strftime('%Y%m%dT%H%M%S')}")
    shutil.copy2(path, bak)
    os.chmod(bak, 0o600)
    return bak


def _write_atomic(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def set_object_id(targets: Path, route_id: str, object_id: str) -> dict:
    """Write ``object_id`` as route ``route_id``'s b_object_id, editing only that
    value. Returns {"route", "was_placeholder", "backup"}."""
    object_id = object_id.strip()
    if not _OBJECT_ID.match(object_id) or ac.object_missing(object_id):
        raise ac.Refused("object id must be 1-128 letters, digits, '.', '_', ':' or '-', and not a placeholder")
    config = ac.load_targets(targets)
    raw = next((r for r in config["routes"] if isinstance(r, dict) and r.get("id") == route_id), None)
    if raw is None:
        known = ", ".join(str(r.get("id")) for r in config["routes"] if isinstance(r, dict))
        raise ac.Refused(f"no route {route_id!r} in {targets}; known: {known}")
    pattern = raw.get("object_id_pattern")
    if pattern and not re.fullmatch(str(pattern), object_id):
        raise ac.Refused(f"route {route_id}: {object_id!r} does not match its object_id_pattern")

    lines = targets.read_text().splitlines(keepends=True)
    start = next((i for i, ln in enumerate(lines)
                  if (m := _ROUTE_START.match(ln)) and m.group("id") == route_id), None)
    if start is None:
        raise ac.Refused(f"could not find route {route_id}'s line in {targets}; set b_object_id by hand")
    hit = None
    for i in range(start, len(lines)):
        if i > start and _ROUTE_START.match(lines[i]):
            break
        if _OBJECT_LINE.search(lines[i]):
            hit = i
            break
    if hit is None:
        raise ac.Refused(f"route {route_id} has no b_object_id line in {targets}; add one by hand")
    was = ac.object_missing(raw.get("b_object_id"))
    lines[hit] = _OBJECT_LINE.sub(lambda m: m.group("key") + json.dumps(object_id), lines[hit], count=1)
    new_text = "".join(lines)

    # Re-check before writing: the edit must change exactly this route's id.
    import yaml

    after = yaml.safe_load(new_text) or {}
    got = {r.get("id"): r for r in after.get("routes") or [] if isinstance(r, dict)}
    if str(got.get(route_id, {}).get("b_object_id")) != object_id or \
            any(str(got.get(k, {}).get("b_object_id")) != str(v.get("b_object_id"))
                for k, v in ((r.get("id"), r) for r in config["routes"] if isinstance(r, dict)) if k != route_id):
        raise ac.Refused(f"editing {targets} would not set exactly route {route_id}; set it by hand")
    bak = _backup(targets)
    _write_atomic(targets, new_text)
    return {"route": route_id, "was_placeholder": was, "backup": str(bak)}


# --- protected-account identities --------------------------------------------------------


def add_identity(path: Path, alias: str, identity: str) -> dict:
    """Add ``identity`` (login email or Okta sub) to protected account
    ``alias``. Returns {"alias", "identities", "added", "backup"}."""
    from . import account_guard

    identity = identity.strip()
    if not _IDENTITY.match(identity):
        raise ac.Refused("an identity is a login email or an Okta sub (letters, digits, . _ % + @ -)")
    if not path.exists():
        raise ac.Refused(f"no protected-accounts file at {path}")
    try:
        data = json.loads(path.read_text())
    except ValueError:
        raise ac.Refused(f"{path} is not valid JSON; fix it first")
    accounts = data.get("accounts") if isinstance(data, dict) else None
    acct = next((a for a in accounts or [] if isinstance(a, dict) and a.get("alias") == alias), None)
    if acct is None:
        known = ", ".join(str(a.get("alias")) for a in accounts or [] if isinstance(a, dict))
        raise ac.Refused(f"no protected account {alias!r} in {path}; known: {known}")
    ids = [str(i) for i in acct.get("identities") or []]
    added = identity.lower() not in {i.lower() for i in ids}
    if added:
        acct["identities"] = ids + [identity]
        text = json.dumps(data, indent=2) + "\n"
        check = path.with_name(path.name + ".check")
        try:
            check.write_text(text)
            os.chmod(check, 0o600)
            account_guard.load_accounts(check)
        except account_guard.GuardConfigError as e:
            raise ac.Refused(f"the edited file would not load ({e}); nothing written")
        finally:
            check.unlink(missing_ok=True)
        bak = _backup(path)
        _write_atomic(path, text)
    else:
        bak = None
    return {"alias": alias, "identities": len(acct.get("identities") or []), "added": added,
            "backup": str(bak) if bak else None}

