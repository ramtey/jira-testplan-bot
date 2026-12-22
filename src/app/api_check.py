"""Guardrails, plan and report for ``testplan api-check`` (n39 phase 1).

Read-only and "must be refused" checks against a partner-facing HTTP API,
sent **from inside a signed-in browser page** so no token ever leaves it:
the executor (``agents/qa-runner/scripts/api-check.cjs``) signs each account
in with the API's own browser sign-in (OAuth authorization code + PKCE; the
public client comes from the published spec, else the Scalar config on the
docs page, else ``signin.oauth`` in the targets file), keeps the token in that page's memory, runs
``fetch`` there, and hands back only the status, the API's error code and a
short body hash. Nothing writes a token to disk, a log or this process.

The checks are data, in a local file (``~/.config/jira-testplan-bot/
api_checks/<product>.yaml`` or ``--targets-file``;
``securitytests/api_checks.example.yaml`` shows the shape). Each one names who
sends it (``role``), the request and what must come back:

* ``b`` / ``a``: account B / account A, full token. ``b`` reading B's object is
  the control; ``a`` reading it must be refused (404 hides that it exists).
* ``b_narrow``: account B with a token holding only ``narrow_scopes``, so a
  call needing another scope must be refused (403).
* ``anon``: no ``Authorization`` header. ``garbage``: a made-up bearer token.
  ``anon`` is the only role that may use a write method, never with a body
  and only on routes that notify no one, so an anonymous write proves the
  401 without touching data even if the API failed open.

Every guardrail is code, run again at send time by the executor:

* **Send guard** (``send_guard.py``): any request that could email or text a
  real person is refused before it leaves, whatever the role. An anonymous
  POST to a send route is refused too: if the API failed open, it would send.
  A check list that contains one is refused whole.
* **Hosts**: the file's ``allowed_hosts``, integ-shaped, https, no ``prod``
  (``authz_check.check_host``). Redirects are not followed.
* **Methods**: credentialed roles GET/HEAD only; no request bodies at all.
* **Volume**: at most ``max_requests`` (never above ``MAX_REQUESTS``), at
  least ``MIN_INTERVAL_S`` between two requests, no retries.
* **Accounts**: A and B are different logins, and neither is a protected
  shared account (the n35 protected-accounts file). Passwords come from the
  Keychain and go to the executor over stdin, never argv, env or a file.
* **Approval**: a live run needs ``--go`` with the token the dry run prints,
  naming a digest of the exact request set and the PT date.
* **Kill switch**: the n38 stop file blocks a start and is read again before
  every request.

The route list the checks are checked against is a snapshot taken from the
API's OpenAPI spec (or, before the service is reachable, from its source):
``testplan api-check --refresh-routes``. Re-run it when the API changes; the
spec check (``kind: spec``) also reports drift between the snapshot and the
spec the live service serves.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

import yaml

from . import authz_check as ac
from .authz_check import Refused, scrub
from .send_guard import refusal as send_refusal

# --- ceilings (a raise is a reviewed commit) ---------------------------------
MAX_REQUESTS = 30
MIN_INTERVAL_S = 1.0
READ_METHODS = ("GET", "HEAD")
WRITE_METHODS = ("POST", "PUT", "PATCH", "DELETE")
CREDENTIALED_ROLES = ("a", "b", "a_narrow", "b_narrow")
UNCREDENTIALED_ROLES = ("anon", "garbage")
ROLES = CREDENTIALED_ROLES + UNCREDENTIALED_ROLES
KINDS = ("status", "spec")
# Placeholders the executor fills in inside the page (an account's own user
# id, read from its token's claims there; never the token).
RUNTIME_VARS = ("a_uid", "b_uid")

DEFAULT_DIR = "~/.config/jira-testplan-bot/api_checks"
DEFAULT_EVIDENCE_DIR = "~/.local/share/jira-testplan-bot/api-checks"
EXECUTOR = Path(__file__).resolve().parents[2] / "agents" / "qa-runner" / "scripts" / "api-check.cjs"
UNSET = "UNSET"
_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,47}$")
_VAR = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
_FORBIDDEN_HEADER = re.compile(r"(?i)auth|cookie|token|session|secret|api[-_]?key|password|method|override")
_PLACEHOLDER = re.compile(r"(?i)todo|replace|<[^>]*>|xxx|example|^unset$")


# --- targets file -----------------------------------------------------------------


def targets_path(product: Optional[str], explicit: Optional[str] = None) -> Path:
    if explicit:
        return Path(os.path.expanduser(explicit))
    if os.environ.get("API_CHECK_TARGETS_FILE"):
        return Path(os.path.expanduser(os.environ["API_CHECK_TARGETS_FILE"]))
    if not product:
        raise Refused("name the API with --product (a file under ~/.config/jira-testplan-bot/api_checks/) "
                      "or pass --targets-file")
    return Path(os.path.expanduser(DEFAULT_DIR)) / f"{product}.yaml"


def load_targets(path: Path) -> dict:
    if not path.exists():
        raise Refused(f"no targets file at {path} (copy securitytests/api_checks.example.yaml and fill it in)")
    try:
        data = yaml.safe_load(path.read_text()) or {}
    except yaml.YAMLError as e:
        raise Refused(f"{path} is not valid YAML ({e.__class__.__name__})")
    if not isinstance(data, dict):
        raise Refused(f"{path} must be a mapping")
    for key in ("product", "page_url", "base_url"):
        if not isinstance(data.get(key), str) or not data[key].strip():
            raise Refused(f"{path} has no {key}")
    if not isinstance(data.get("checks"), list) or not data["checks"]:
        raise Refused(f"{path} lists no checks")
    data["_path"] = str(path)
    return data


def _expand(p: str | None, base: Path) -> Optional[Path]:
    if not p:
        return None
    q = Path(os.path.expanduser(p))
    return q if q.is_absolute() else base.parent / q


def origin_of(url: str) -> str:
    u = urllib.parse.urlsplit(url)
    return f"{u.scheme}://{u.netloc}"


# --- route snapshot --------------------------------------------------------------------


def _norm_path(path: str) -> str:
    """``/envelopes/:envelopeId`` and ``/envelopes/{envelopeId}`` alike, as a
    shape: every parameter becomes ``{}``."""
    path = re.sub(r":([A-Za-z_][A-Za-z0-9_]*)", r"{\1}", path or "")
    return re.sub(r"\{[^}]*\}", "{}", path.rstrip("/") or "/")


def routes_from_openapi(spec: dict, prefix: str = "") -> list[dict]:
    """Operations from an OpenAPI document: method, path, operationId, the
    scope sets it declares (``x-scopes``, else ``security``)."""
    ops = []
    for path, item in sorted((spec.get("paths") or {}).items()):
        if not isinstance(item, dict):
            continue
        for method, op in sorted(item.items()):
            if method.upper() not in READ_METHODS + WRITE_METHODS or not isinstance(op, dict):
                continue
            scopes = op.get("x-scopes")
            if scopes is None:
                scopes = [sorted({s for req in op.get("security") or [] for v in req.values() for s in v})]
            full = path if not prefix or path.startswith(prefix) else prefix.rstrip("/") + path
            ops.append({"operationId": op.get("operationId") or "", "method": method.upper(), "path": full,
                        "scopes": scopes, "source_file": None})
    return ops


_OP_ID = re.compile(r"operationId:\s*['\"](\w+)['\"]")


def routes_from_source(src_dir: Path, prefix: str = "") -> list[dict]:
    """Operations read statically from a Fastify service's route files: each
    ``operationId: '...'`` with the nearest ``method:``, ``url:`` and
    ``scopes:`` before it. For when the spec cannot be fetched yet; prefer
    ``routes_from_openapi`` once it can."""
    ops = []
    for p in sorted(src_dir.rglob("*.ts")):
        if ".test." in p.name or "test-support" in p.parts:
            continue
        text = p.read_text(errors="replace")
        for m in _OP_ID.finditer(text):
            back = text[max(0, m.start() - 4000):m.start()]

            def last(pattern: str) -> Optional[str]:
                found = list(re.finditer(pattern, back))
                return found[-1].group(1) if found else None

            method = last(r"\bmethod:\s*['\"]([A-Z]+)['\"]")
            url = last(r"\burl:\s*['\"]([^'\"]+)['\"]")
            if not method or not url:
                continue
            scopes = last(r"\bscopes:\s*(\w+)")
            delegation = bool(re.search(r"delegation:\s*true", back[back.rfind("method:"):]))
            ops.append({"operationId": m.group(1), "method": method,
                        "path": prefix.rstrip("/") + re.sub(r":([A-Za-z_][A-Za-z0-9_]*)", r"{\1}", url),
                        "scopes": scopes, "delegation": delegation,
                        "source_file": str(p.relative_to(src_dir.parent))})
    return sorted(ops, key=lambda o: (o["path"], o["method"]))


def snapshot(ops: list[dict], *, source: str, now: Optional[datetime] = None) -> dict:
    ids = [o["operationId"] for o in ops]
    dupes = sorted({i for i in ids if i and ids.count(i) > 1})
    if not ops:
        raise Refused(f"no operations found in {source}")
    if dupes:
        raise Refused(f"operationId(s) {', '.join(dupes)} appear twice in {source}")
    return {"generated_at": (now or datetime.now(timezone.utc)).isoformat(timespec="seconds"),
            "source": source, "count": len(ops), "operations": ops}


def load_routes(config: dict) -> Optional[dict]:
    p = _expand(config.get("routes_file"), Path(config["_path"]))
    if not p or not p.exists():
        return None
    try:
        data = json.loads(p.read_text())
    except (OSError, ValueError):
        raise Refused(f"the route snapshot {p} could not be read; refresh it (--refresh-routes)")
    if not isinstance(data, dict) or not isinstance(data.get("operations"), list):
        raise Refused(f"the route snapshot {p} has no operations; refresh it (--refresh-routes)")
    return data


def match_operation(routes: Optional[dict], method: str, path: str) -> Optional[dict]:
    if not routes:
        return None
    want = _norm_path(path)
    for op in routes["operations"]:
        if op["method"] == method and _norm_path(op["path"]) == want:
            return op
    return None


def operations_for_files(routes: Optional[dict], changed: Iterable[str]) -> list[str]:
    """The operationIds whose route file a PR changed (snapshot from source)."""
    if not routes:
        return []
    changed = [c for c in changed if c]
    out = []
    for op in routes["operations"]:
        src = op.get("source_file")
        if src and any(c == src or c.endswith("/" + src) for c in changed):
            out.append(op["operationId"])
    return sorted(set(out))


# --- checks and plan ---------------------------------------------------------------------


@dataclass
class Request:
    id: str
    title: str
    area: str
    role: str
    method: str
    url: str           # objects filled in; runtime vars ({a_uid}) left for the executor
    url_template: str
    headers: dict[str, str]
    expect: tuple[int, ...]
    expect_code: tuple[str, ...]
    kind: str = "status"
    requires: Optional[str] = None
    finding_if_ok: bool = False
    operation: Optional[str] = None   # operationId from the route snapshot, when known
    operations: list[str] = field(default_factory=list)  # kind spec: what the spec must declare

    @property
    def host(self) -> str:
        return ac.host_of(self.url)

    def shape(self) -> list:
        return [self.id, self.role, self.method, self.url, sorted(self.headers.items()), list(self.expect)]


@dataclass
class Plan:
    product: str
    title: str
    page_url: str
    requests: list[Request]
    interval_s: float
    missing: list[str] = field(default_factory=list)   # placeholders still unset (preview only)
    unknown_routes: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)   # not selected for this change

    @property
    def hosts(self) -> list[str]:
        return sorted({r.host for r in self.requests} | {ac.host_of(self.page_url)})

    @property
    def roles(self) -> list[str]:
        return sorted({r.role for r in self.requests})

    @property
    def accounts(self) -> list[str]:
        """The accounts to sign in: every credentialed role, plus any account
        whose user id a request names (``{a_uid}``)."""
        used = {r.role[0] for r in self.requests if r.role in CREDENTIALED_ROLES}
        used |= {v[0] for r in self.requests for v in RUNTIME_VARS if "{" + v + "}" in r.url}
        return sorted(used)

    def digest(self) -> str:
        shape = [r.shape() for r in sorted(self.requests, key=lambda r: r.id)] + [self.page_url]
        return hashlib.sha256(json.dumps(shape, separators=(",", ":")).encode()).hexdigest()[:10]

    def go_token(self, today: str) -> str:
        if self.missing:
            raise Refused(f"no go token while {', '.join(sorted(set(self.missing)))} is unset")
        return f"go-api-{self.digest()}-{len(self.requests)}q-{today}"


def _codes(value: Any, what: str, cid: str) -> tuple[int, ...]:
    if not isinstance(value, list) or not value or not all(isinstance(c, int) and 100 <= c <= 599 for c in value):
        raise Refused(f"check {cid}: {what} must be a list of HTTP status codes")
    return tuple(value)


def _fill(template: str, values: dict[str, str], missing: list[str], cid: str) -> str:
    def sub(m: re.Match) -> str:
        name = m.group(1)
        if name in RUNTIME_VARS:
            return m.group(0)
        if name not in values:
            raise Refused(f"check {cid}: {{{name}}} is neither an object, base, origin nor a runtime value")
        v = values[name]
        if name not in ("base", "origin") and (not v or _PLACEHOLDER.search(v)):
            missing.append(name)
            return f"{name.upper()}-{UNSET}"
        return v if name in ("base", "origin") else urllib.parse.quote(v, safe="")
    return _VAR.sub(sub, template)


def selected_areas(config: dict, changed: Optional[list[str]]) -> Optional[set[str]]:
    """The check areas a change touches, or None for every area (no change
    given). ``baseline`` is always in."""
    if changed is None:
        return None
    areas = {"baseline"}
    for sel in config.get("selectors") or []:
        if not isinstance(sel, dict):
            raise Refused("every selector must be a mapping of paths (regexes) to areas")
        try:
            pats = [re.compile(p) for p in sel.get("paths") or []]
        except re.error as e:
            raise Refused(f"selector path is not a valid regex ({e})")
        if any(p.search(f) for p in pats for f in changed):
            areas |= {str(a) for a in sel.get("areas") or []}
    return areas


def build_plan(config: dict, *, changed: Optional[list[str]] = None, only: Optional[list[str]] = None,
               preview: bool = False, routes: Optional[dict] = None) -> Plan:
    """The checked request plan. ``preview`` (dry run) lets an unset object
    through with a marker; such a plan has no go token, so it can never run."""
    base_url = config["base_url"].rstrip("/")
    page_url = config["page_url"]
    allow = ac.allowed_hosts(config)
    ac.check_host(page_url, allow_list=allow)
    ac.check_host(base_url, allow_list=allow)
    extra = [str(p) for p in config.get("send_guard_extra") or []]
    objects = {str(k): str(v or "") for k, v in (config.get("objects") or {}).items()}
    values = {**objects, "base": base_url, "origin": origin_of(page_url)}
    areas = selected_areas(config, changed)
    touched = operations_for_files(routes, changed or []) if changed is not None else []

    seen: set[str] = set()
    requests: list[Request] = []
    missing: list[str] = []
    unknown: list[str] = []
    skipped: list[str] = []
    for raw in config["checks"]:
        if not isinstance(raw, dict):
            raise Refused("every check must be a mapping")
        cid = str(raw.get("id") or "")
        if not _ID.match(cid):
            raise Refused(f"check id {cid!r} must be lowercase letters, digits and dashes")
        if cid in seen:
            raise Refused(f"check id {cid} appears twice")
        seen.add(cid)
        if raw.get("enabled") is False:
            skipped.append(f"{cid} (disabled: {raw.get('why_disabled') or 'no reason given'})")
            continue
        area = str(raw.get("area") or "baseline")
        if only and cid not in only:
            continue
        if not only and areas is not None and area not in areas:
            skipped.append(f"{cid} (area {area} not touched by this change)")
            continue
        role = str(raw.get("role") or "")
        if role not in ROLES:
            raise Refused(f"check {cid}: role {role!r} must be one of {', '.join(ROLES)}")
        kind = str(raw.get("kind") or "status")
        if kind not in KINDS:
            raise Refused(f"check {cid}: kind {kind!r} must be one of {', '.join(KINDS)}")
        method = str(raw.get("method") or "GET").upper()
        if method not in READ_METHODS + WRITE_METHODS:
            raise Refused(f"check {cid}: method {method} is not allowed")
        if method not in READ_METHODS and role != "anon":
            raise Refused(f"check {cid}: {method} as {role} refused; only an anonymous request (no token at all) "
                          "may use a write method, to prove it is refused")
        if kind == "spec" and (method != "GET" or role != "anon"):
            raise Refused(f"check {cid}: a spec check is an anonymous GET of the published spec")
        for key in ("body", "data", "json", "form"):
            if raw.get(key) is not None:
                raise Refused(f"check {cid}: a request {key} is refused (no request ever carries a body)")
        headers = raw.get("headers") or {}
        if not isinstance(headers, dict):
            raise Refused(f"check {cid}: headers must be a mapping")
        for name in headers:
            if _FORBIDDEN_HEADER.search(str(name)):
                raise Refused(f"check {cid}: header {name!r} is refused (credentials come from the page's own "
                              "sign-in; no method override)")
        template = str(raw.get("url") or "")
        if not template:
            raise Refused(f"check {cid}: no url")
        url = _fill(template, values, missing, cid)
        if role in CREDENTIALED_ROLES and origin_of(url) != origin_of(page_url):
            raise Refused(f"check {cid}: a credentialed request must stay on the signed-in page's origin "
                          f"({origin_of(page_url)}); the token never goes anywhere else")
        ac.check_host(url, allow_list=allow)
        why = send_refusal(method, url, extra)
        if why:
            raise Refused(f"check {cid}: {why}. Remove it: nothing that could email or text someone is ever sent")
        expect = _codes(raw.get("expect"), "expect", cid)
        if role not in ("a", "b") and kind == "status" and any(200 <= c < 300 for c in expect) \
                and urllib.parse.urlsplit(url).path.startswith(urllib.parse.urlsplit(base_url).path):
            # A 2xx is only ever the control (an account reading its own object).
            raise Refused(f"check {cid}: an API route as {role} may not expect a 2xx; only a or b read their own")
        codes = raw.get("expect_code") or []
        if not isinstance(codes, list) or not all(isinstance(c, str) and c for c in codes):
            raise Refused(f"check {cid}: expect_code must be a list of error codes")
        op = None
        path = urllib.parse.urlsplit(url).path
        # Match on the template ({envelopeId}), not the filled-in id.
        tpath = urllib.parse.urlsplit(template.replace("{base}", base_url)
                                      .replace("{origin}", values["origin"])).path
        if path.startswith(urllib.parse.urlsplit(base_url).path) and kind == "status":
            found = match_operation(routes, method, tpath)
            if found:
                op = found["operationId"]
            elif routes is not None and method in READ_METHODS:
                unknown.append(cid)
        ops: list[str] = []
        if kind == "spec":
            ops = [str(o) for o in raw.get("operations") or []] or touched or \
                [o["operationId"] for o in (routes or {}).get("operations") or []]
        requests.append(Request(
            id=cid, title=str(raw.get("title") or cid), area=area, role=role, method=method, url=url,
            url_template=template, headers={str(k): str(v) for k, v in headers.items()}, expect=expect,
            expect_code=tuple(codes), kind=kind, requires=raw.get("requires"),
            finding_if_ok=bool(raw.get("finding_if_ok", role in ("a", "anon", "garbage", "a_narrow", "b_narrow"))),
            operation=op, operations=ops))
    if only:
        unknown_ids = sorted(set(only) - seen)
        if unknown_ids:
            raise Refused(f"unknown check(s): {', '.join(unknown_ids)}")
    if not requests:
        raise Refused("no checks selected")
    ids = {r.id for r in requests}
    for r in requests:
        if r.requires and r.requires not in seen:
            raise Refused(f"check {r.id}: requires {r.requires}, which is not a check")
        if r.requires and r.requires not in ids:
            raise Refused(f"check {r.id}: its control {r.requires} is not selected; select both")
    cap = min(int(config.get("max_requests") or MAX_REQUESTS), MAX_REQUESTS)
    if len(requests) > cap:
        raise Refused(f"{len(requests)} requests planned; the cap is {cap}")
    if ("b_narrow" in {r.role for r in requests} or "a_narrow" in {r.role for r in requests}) \
            and not (config.get("signin") or {}).get("narrow_scopes"):
        raise Refused("a narrow-token check needs signin.narrow_scopes")
    accounts_used = {r.role[0] for r in requests if r.role in CREDENTIALED_ROLES}
    accounts_used |= {v[0] for r in requests for v in RUNTIME_VARS if "{" + v + "}" in r.url}
    for acct in sorted(accounts_used):
        a = (config.get("accounts") or {}).get(acct) or {}
        if not a.get("keychain"):
            raise Refused(f"account {acct} names no Keychain service for its sign-in")
        login = str(a.get("login") or "")
        if login and _PLACEHOLDER.search(login):
            # Unset means "read it from the Keychain"; a placeholder is a mistake.
            if not preview:
                raise Refused(f"account {acct}: login is a placeholder; set it or remove it to read the Keychain")
            missing.append(f"accounts.{acct}.login")
    if missing and not preview:
        raise Refused(f"{', '.join(sorted(set(missing)))} unset; fill it in the targets file")
    interval = max(float(config.get("min_interval_s") or MIN_INTERVAL_S), MIN_INTERVAL_S)
    return Plan(product=str(config["product"]), title=str(config.get("title") or config["product"]),
                page_url=page_url, requests=requests, interval_s=interval, missing=missing,
                unknown_routes=unknown, skipped=skipped)


# --- accounts ---------------------------------------------------------------------------


# The Keychain items an account's sign-in is read from: one service per
# account, one item per value, told apart by the item's account field.
ACCOUNT_ITEMS = {"login": "email", "password": "password", "totp": "totp"}


def account_items(config: dict, acct: str) -> tuple[str, dict[str, str]]:
    a = (config.get("accounts") or {}).get(acct) or {}
    return str(a.get("keychain") or ""), {**ACCOUNT_ITEMS, **{str(k): str(v) for k, v in (a.get("items") or {}).items()}}


def keychain_read(service: str, account: str, run: Optional[Callable[..., subprocess.CompletedProcess]] = None,
                  required: bool = True) -> str:
    """One Keychain value. Raises Refused (or returns "" when not required);
    never echoes it."""
    run = run or subprocess.run
    try:
        r = run(["security", "find-generic-password", "-s", service, "-a", account, "-w"],
                capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise Refused(f"could not read the Keychain for {service}/{account} ({e.__class__.__name__})")
    value = (r.stdout or "").strip() if r.returncode == 0 else ""
    if not value and required:
        raise Refused(f"no value in the Keychain under {service} (account {account})")
    return value


def resolve_logins(config: dict, plan: Plan, run: Optional[Callable[..., subprocess.CompletedProcess]] = None
                   ) -> dict[str, dict[str, str]]:
    """``{acct: {login, password, totp}}`` from the targets file and the Keychain."""
    out: dict[str, dict[str, str]] = {}
    for acct in plan.accounts:
        service, items = account_items(config, acct)
        login = str(((config.get("accounts") or {}).get(acct) or {}).get("login") or "") or \
            keychain_read(service, items["login"], run)
        out[acct] = {"login": login, "password": keychain_read(service, items["password"], run),
                     "totp": keychain_read(service, items["totp"], run, required=False)}
    return out


def check_accounts(config: dict, plan: Plan, protected: list[dict],
                   logins: Optional[dict[str, dict[str, str]]] = None) -> list[str]:
    """Refuse shared or identical logins. Returns safe preflight lines."""
    accounts = config.get("accounts") or {}
    if logins is None:
        logins_text = {k: str((accounts.get(k) or {}).get("login") or "").strip().lower() for k in plan.accounts}
    else:
        logins_text = {k: str((logins.get(k) or {}).get("login") or "").strip().lower() for k in plan.accounts}
    if any(not v for v in logins_text.values()):
        unknown = ", ".join(k for k, v in logins_text.items() if not v)
        raise Refused(f"account(s) {unknown}: login not known yet, so the shared-account guard cannot check it")
    if len(plan.accounts) == 2 and logins_text.get("a") == logins_text.get("b"):
        raise Refused("accounts a and b are the same login; the cross-account check needs two accounts")
    if plan.accounts and not protected:
        raise Refused("no protected accounts are configured (n35 protected-accounts file), so the shared-account "
                      "guard cannot run; refusing")
    lines = []
    for k, login in logins_text.items():
        names = {login, login.split("@", 1)[0]}
        for p in protected:
            if names & ac.protected_names(p):
                raise Refused(f"account {k} is protected shared account {p.get('alias')}; use the dedicated pair")
        lines.append(f"account {k}: dedicated login (not a protected shared account)")
    return lines


def keychain_has(service: str, account: Optional[str] = None,
                 run: Optional[Callable[..., subprocess.CompletedProcess]] = None) -> bool:
    """Whether the Keychain holds ``service`` (and ``account``). Reads metadata
    only, never the secret."""
    run = run or subprocess.run
    try:
        r = run(["security", "find-generic-password", "-s", service] + (["-a", account] if account else []),
                capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0


# --- dry run, executor payload ----------------------------------------------------------------


_ROLE_TEXT = {"a": "account A", "b": "account B", "a_narrow": "account A (narrow token)",
              "b_narrow": "account B (narrow token)", "anon": "no credentials", "garbage": "a made-up token"}


def evidence_dir(config: dict) -> Path:
    return Path(os.path.expanduser(config.get("evidence_dir") or DEFAULT_EVIDENCE_DIR)) / str(config["product"])


def stop_file(config: dict) -> Path:
    return ac.stop_file(config)


_OAUTH_KEYS = ("client_id", "authorization_url", "token_url", "redirect_uri")


def local_oauth(config: dict) -> Optional[dict]:
    """``signin.oauth``: the last-resort public sign-in client (no secret), used
    only when neither the spec nor the docs page's Scalar config names one."""
    raw = (config.get("signin") or {}).get("oauth")
    if raw in (None, {}):
        return None
    if not isinstance(raw, dict):
        raise Refused("signin.oauth must be a mapping")
    missing = [k for k in _OAUTH_KEYS if not str(raw.get(k) or "").strip()]
    if missing:
        raise Refused(f"signin.oauth is missing {', '.join(missing)}")
    if "client_secret" in raw:
        raise Refused("signin.oauth must not hold a client secret (public PKCE clients only)")
    for k in ("authorization_url", "token_url", "redirect_uri"):
        u = urllib.parse.urlsplit(str(raw[k]))
        if u.scheme != "https" or not u.hostname or "prod" in u.hostname.lower():
            raise Refused(f"signin.oauth.{k} must be an https URL on a non-production host")
    out = {k: str(raw[k]).strip() for k in _OAUTH_KEYS}
    out["scopes"] = [str(x) for x in raw.get("scopes") or []]
    return out


def signin_sources_text(config: dict) -> str:
    signin = config.get("signin") or {}
    local = local_oauth(config)
    return (f"client from the spec's oauth2 flow ({signin.get('spec_url') or '/docs/openapi.json'}), else the Scalar "
            f"config on {signin.get('docs_url') or '/docs'}, else signin.oauth "
            + (f"(set: client {local['client_id']} at {urllib.parse.urlsplit(local['authorization_url']).hostname})"
               if local else "(not set)"))


def dry_run_lines(config: dict, plan: Plan, today: str, stop: Path, routes: Optional[dict]) -> list[str]:
    signin = config.get("signin") or {}
    lines = [f"api-check plan for {plan.title}: {len(plan.requests)} requests, NOTHING SENT",
             f"  signed-in page: {plan.page_url} (accounts: {', '.join(plan.accounts) or 'none'}; "
             f"tokens stay in that page's memory)",
             f"  sign-in: OAuth code + PKCE; {signin_sources_text(config)}; looked up at run time; scopes "
             f"{' '.join(signin.get('scopes') or []) or '(spec defaults)'}"
             + (f"; narrow token: {' '.join(signin['narrow_scopes'])}" if signin.get("narrow_scopes") else ""),
             f"  hosts: {', '.join(plan.hosts)}; no redirects followed; no retries; no request bodies",
             f"  pacing: at least {plan.interval_s:g}s between requests; cap {min(int(config.get('max_requests') or MAX_REQUESTS), MAX_REQUESTS)}",
             f"  send guard: on (src/app/send_guard.py floor"
             + (f" + {len(config.get('send_guard_extra') or [])} team pattern(s)" if config.get("send_guard_extra") else "")
             + "); checked here and again in the page before each request",
             f"  kill switch: {stop} ({'ON - a run would refuse' if stop.exists() else 'off'})"]
    if routes:
        lines.append(f"  route snapshot: {routes.get('count')} operations from {routes.get('source')} "
                     f"({routes.get('generated_at')})")
    else:
        lines.append("  route snapshot: none (testplan api-check --refresh-routes); routes are not cross-checked")
    for n, r in enumerate(plan.requests, 1):
        u = urllib.parse.urlsplit(r.url)
        shown = u.path + (f"?{urllib.parse.unquote(u.query)}" if u.query else "")
        hdr = "".join(f" [{k}: {v}]" for k, v in r.headers.items())
        code = f" {'/'.join(r.expect_code)}" if r.expect_code else ""
        extra = ""
        if r.kind == "spec":
            extra = f"; must declare {len(r.operations)} operation(s) with scopes"
        if r.requires:
            extra += f"; inconclusive unless {r.requires} passes"
        op = f" ({r.operation})" if r.operation else (" (NOT IN ROUTE SNAPSHOT)" if r.id in plan.unknown_routes else "")
        lines.append(f"  {n:>2}. {r.method} https://{u.netloc}{shown}{hdr}  as {_ROLE_TEXT[r.role]}; "
                     f"expect {'/'.join(map(str, r.expect))}{code}{extra}{op}  [{r.id}]")
    for s in plan.skipped:
        lines.append(f"  skipped: {s}")
    lines.append(f"  records: report.md + summary.json under {evidence_dir(config)}/<UTC time>/ (status, error code, "
                 "body hash; never a body or token); with --run-id, per-check results on that UAT run")
    if plan.missing:
        lines.append(f"  approval: none yet; unset: {', '.join(sorted(set(plan.missing)))}")
    else:
        lines.append(f"  approval: --go {plan.go_token(today)}")
    return lines


def asset_prefixes(config: dict) -> list[str]:
    """signin.asset_prefixes: exact https URL prefixes a sign-in page may read
    static assets from (GET/HEAD only, enforced again in the executor). A prefix
    must name a path under a host (never a bare host), end in "/", carry no
    query, and not look like production."""
    out = []
    for raw in (config.get("signin") or {}).get("asset_prefixes") or []:
        p = str(raw)
        u = urllib.parse.urlparse(p)
        if (u.scheme != "https" or not u.netloc or not p.endswith("/") or len(u.path) < 2
                or u.query or u.fragment or "@" in u.netloc or re.search("prod", p, re.I)):
            raise Refused(f"signin.asset_prefixes: {p} must be an https path prefix ending in '/', not production")
        out.append(p)
    return out


def executor_payload(config: dict, plan: Plan, stop: Path) -> dict:
    """What the in-page executor gets (before the logins are added at run time)."""
    signin = config.get("signin") or {}
    return {
        "product": plan.product, "page_url": plan.page_url, "origin": origin_of(plan.page_url),
        "allowed_hosts": sorted(ac.allowed_hosts(config)), "idp_hosts": [str(h) for h in signin.get("idp_hosts") or []],
        "asset_prefixes": asset_prefixes(config),
        "spec_url": signin.get("spec_url") or "/docs/openapi.json",
        "docs_url": signin.get("docs_url") or "/docs",
        "oauth_fallback": local_oauth(config),
        "scopes": [str(s) for s in signin.get("scopes") or []],
        "narrow_scopes": [str(s) for s in signin.get("narrow_scopes") or []],
        "send_guard_extra": [str(p) for p in config.get("send_guard_extra") or []],
        "interval_ms": int(plan.interval_s * 1000), "stop_file": str(stop),
        "requests": [{"id": r.id, "role": r.role, "method": r.method, "url": r.url, "headers": r.headers,
                      "kind": r.kind, "operations": r.operations} for r in plan.requests],
    }


Runner = Callable[..., subprocess.CompletedProcess]


def runner_env(env: Optional[dict] = None, file: Optional[str] = None) -> dict[str, str]:
    """The environment the executor runs with: the caller's, plus the UAT_*
    and QA_RUNNER_* values of qa-runner.env it does not already set (the same
    rule as scripts/qa-runner-env.sh; the file is parsed, never executed)."""
    out = dict(os.environ if env is None else env)
    path = Path(os.path.expanduser(file or out.get("QA_RUNNER_ENV_FILE")
                                   or "~/.config/jira-testplan-bot/qa-runner.env"))
    if not path.exists():
        return out
    for line in path.read_text(errors="replace").splitlines():
        line = line.strip()
        if line.startswith("export "):
            line = line[7:]
        m = re.match(r"^((?:QA_RUNNER|UAT)_[A-Z0-9_]+)=(.*)$", line)
        if not m or m.group(1) in out:
            continue
        val = m.group(2)
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        out[m.group(1)] = os.path.expanduser(val) if val.startswith("~/") else val
    return out


def playwright_found(env: dict, run: Optional[Runner] = None, node: str = "node") -> bool:
    """Whether node can load Playwright the way the executor will."""
    run = run or subprocess.run
    target = env.get("UAT_PLAYWRIGHT") or "playwright-core"
    try:
        r = run([node, "-e", "require(process.argv[1])", target], capture_output=True, text=True, timeout=30,
                env=env)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0


class ExecutorStopped(Refused):
    """The executor stopped part-way (or before the first check). ``results``
    holds what it reported before it stopped, for the refused-run record."""

    def __init__(self, message: str, results: Optional[list[dict]] = None):
        super().__init__(message)
        self.results = list(results or [])


def run_executor(payload: dict, logins: dict[str, dict[str, str]], *, run: Optional[Runner] = None,
                 node: str = "node", executor: Path = EXECUTOR, timeout_s: int = 900,
                 blocked: Optional[list[str]] = None, notes: Optional[list[str]] = None) -> list[dict]:
    """Run the in-page executor. Passwords go over stdin only; its stdout is
    one JSON line per request plus a final summary line. Raises ExecutorStopped
    (a Refused) when it could not run or stopped. ``blocked`` collects what its
    network guard aborted; ``notes`` where the sign-in client came from."""
    run = run or subprocess.run
    stdin = json.dumps({**payload, "logins": logins})
    # Never echoed: passwords, TOTP secrets and the login names themselves.
    secrets = [v.get(k, "") for v in logins.values() for k in ("password", "totp", "login")]
    try:
        r = run([node, str(executor)], input=stdin, capture_output=True, text=True, timeout=timeout_s,
                env=runner_env())
    except (OSError, subprocess.TimeoutExpired) as e:
        raise ExecutorStopped(f"the in-page executor could not run ({e.__class__.__name__})")
    results: list[dict] = []
    for line in (r.stdout or "").splitlines():
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict) and item.get("id"):
            results.append(scrub(item, secrets))
        elif isinstance(item, dict) and item.get("blocked") and blocked is not None:
            blocked.append(scrub(str(item["blocked"]), secrets))
        elif isinstance(item, dict) and item.get("signin_source") and notes is not None:
            notes.append(f"sign-in client from {scrub(str(item['signin_source']), secrets)}"
                         f" (identity provider {scrub(str(item.get('idp_host') or '?'), secrets)})")
        elif isinstance(item, dict) and item.get("fatal"):
            raise ExecutorStopped(f"the in-page executor stopped: {scrub(item['fatal'], secrets)}", results)
    if r.returncode not in (0, 3) and not results:
        tail = scrub((r.stderr or "").strip().splitlines()[-1:] or [""], secrets)[0]
        raise ExecutorStopped(f"the in-page executor failed (exit {r.returncode}): {tail[:300]}")
    return results


# --- judging, report ---------------------------------------------------------------------------


def judge(plan: Plan, results: list[dict]) -> list[dict]:
    by_id = {r["id"]: r for r in results}
    verdicts: dict[str, dict] = {}
    for req in plan.requests:
        obs = by_id.get(req.id) or {"error": "not sent"}
        v = {"check": req.id, "title": req.title, "role": req.role, "method": req.method,
             "path": urllib.parse.urlsplit(req.url).path, "expect": list(req.expect),
             "expect_code": list(req.expect_code), "status": obs.get("status"), "code": obs.get("code"),
             "body_sha": obs.get("body_sha") or "", "ms": obs.get("ms"), "error": obs.get("error"),
             "refused": obs.get("refused")}
        if obs.get("refused"):
            v["outcome"], v["why"] = "refused_by_guard", obs["refused"]
        elif obs.get("stopped"):
            v["outcome"], v["why"] = "stopped", "kill switch"
        elif obs.get("status") is None:
            v["outcome"], v["why"] = "inconclusive", obs.get("error") or "no response"
        else:
            ok = obs["status"] in req.expect and (not req.expect_code or obs.get("code") in req.expect_code)
            if req.kind == "spec" and ok:
                spec = obs.get("spec") or {}
                v["spec"] = spec
                if spec.get("missing") or spec.get("no_scope"):
                    ok = False
            if ok:
                v["outcome"] = "pass"
            elif req.kind == "status" and req.finding_if_ok and 200 <= obs["status"] < 300:
                v["outcome"], v["why"] = "finding", f"{_ROLE_TEXT[req.role]} got {obs['status']}"
            else:
                v["outcome"] = "fail"
                v["why"] = f"got {obs['status']}{' ' + obs['code'] if obs.get('code') else ''}"
        verdicts[req.id] = v
    for req in plan.requests:
        v = verdicts[req.id]
        ctl = verdicts.get(req.requires or "")
        if ctl and ctl["outcome"] != "pass" and v["outcome"] in ("pass", "fail"):
            # A denial proves nothing when the account could not read its own object.
            v["outcome"], v["why"] = "inconclusive", f"control {req.requires} did not pass"
    return [verdicts[r.id] for r in plan.requests]


def overall(verdicts: list[dict]) -> str:
    outs = {v["outcome"] for v in verdicts}
    for o in ("finding", "stopped", "refused_by_guard", "fail", "inconclusive"):
        if o in outs:
            return o
    return "pass"


def summarize(plan: Plan, verdicts: list[dict], *, started: datetime, ended: datetime, approval: Optional[str],
              preflight: list[str]) -> dict:
    return {"check": "api-check", "product": plan.product, "title": plan.title, "page_url": plan.page_url,
            "started_at": started.isoformat(timespec="seconds"), "ended_at": ended.isoformat(timespec="seconds"),
            "approval": approval, "digest": plan.digest(), "outcome": overall(verdicts),
            "preflight": preflight, "checks": verdicts}


_SENT_KEYS = ("id", "status", "code", "body_sha", "ms", "error", "refused", "stopped")


def refused_summary(plan: Optional[Plan], reason: str, *, config: Optional[dict], started: datetime, ended: datetime,
                    approval: Optional[str], preflight: list[str], results: Optional[list[dict]] = None) -> dict:
    """The record of a live run that a guardrail or the executor stopped before
    or during the checks: why, what was sent so far (status, error code, body
    hash only) and the go token it ran with."""
    sent = [{k: r[k] for k in _SENT_KEYS if r.get(k) is not None} for r in results or []]
    checks = judge(plan, results or []) if plan else []
    return {"check": "api-check", "product": plan.product if plan else str((config or {}).get("product") or "?"),
            "title": plan.title if plan else str((config or {}).get("title") or (config or {}).get("product") or "api-check"),
            "page_url": plan.page_url if plan else None,
            "started_at": started.isoformat(timespec="seconds"), "ended_at": ended.isoformat(timespec="seconds"),
            "approval": approval, "digest": plan.digest() if plan else None, "outcome": "refused", "reason": reason,
            "requests_sent": sum(1 for r in sent if r.get("status") is not None), "sent": sent,
            "preflight": preflight, "checks": checks}


def report_md(summary: dict) -> str:
    lines = [f"# {summary['title']}: api-check {summary['outcome'].upper()}", "",
             f"{summary['started_at']} to {summary['ended_at']} · plan {summary.get('digest') or '-'} · "
             f"approval {summary.get('approval') or '-'}", ""]
    if summary["outcome"] == "refused":
        lines += [f"**Refused:** {summary.get('reason') or '-'}", "",
                  f"Requests sent before it stopped: {summary.get('requests_sent', 0)}.", ""]
    lines += ["| # | Check | As | Request | Expect | Got | Outcome |", "|---|---|---|---|---|---|---|"]
    for n, v in enumerate(summary["checks"], 1):
        got = f"{v.get('status') or v.get('error') or '-'}{' ' + v['code'] if v.get('code') else ''}"
        exp = "/".join(map(str, v["expect"])) + (f" {'/'.join(v['expect_code'])}" if v["expect_code"] else "")
        lines.append(f"| {n} | {v['check']} | {_ROLE_TEXT[v['role']]} | {v['method']} {v['path']} | {exp} | {got} | "
                     f"{v['outcome']}{' (' + v['why'] + ')' if v.get('why') else ''} |")
    lines += ["", "Kept: status, error code, a 12-character body hash. Never a body, token, cookie or email.", ""]
    lines += [f"- {p}" for p in summary.get("preflight") or []]
    return "\n".join(lines) + "\n"


def finding_draft(summary: dict, v: dict) -> str:
    return (f"[{summary['title']}][Security] {_ROLE_TEXT[v['role']]} got {v['status']} on {v['method']} {v['path']}\n\n"
            f"PRIVATE DRAFT for Ram. Not filed, not posted.\n\n"
            f"Check {v['check']} ({v['title']}) expected {'/'.join(map(str, v['expect']))}; the API answered "
            f"{v['status']}{' ' + v['code'] if v.get('code') else ''} (body hash {v['body_sha'] or '-'}).\n"
            f"Run {summary['started_at']}, plan {summary['digest']}.\n")


def _write_private(path: Path, text: str) -> None:
    """Create (or truncate) ``path`` readable by its owner only: 0600 from the
    first byte, not chmod-ed after the fact."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, text.encode())
    finally:
        os.close(fd)


def write_outputs(summary: dict, run_dir: Path, secrets: Iterable[str] = ()) -> dict[str, Any]:
    run_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(run_dir, 0o700)
    clean = scrub(summary, secrets)
    paths: dict[str, Any] = {"report": str(run_dir / "report.md"), "summary": str(run_dir / "summary.json"),
                             "drafts": []}
    _write_private(Path(paths["summary"]), json.dumps(clean, indent=1))
    _write_private(Path(paths["report"]), scrub(report_md(clean), secrets))
    for v in clean["checks"]:
        if v["outcome"] == "finding":
            p = run_dir / f"finding-{v['check']}.md"
            _write_private(p, scrub(finding_draft(clean, v), secrets))
            paths["drafts"].append(str(p))
    return paths


def run_record(summary: dict, paths: dict) -> dict:
    """What goes on the UAT run (``security_exploratory``, beside the case
    results): per-check outcome with redacted evidence, never a draft's text."""
    return {"check": "api-check", "product": summary["product"], "at": summary["started_at"],
            "outcome": summary["outcome"], "report": paths.get("report"),
            "private_drafts": len(paths.get("drafts") or []),
            "checks": [{k: v.get(k) for k in ("check", "role", "method", "path", "expect", "status", "code",
                                               "body_sha", "outcome")} for v in summary["checks"]]}
