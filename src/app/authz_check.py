"""Guardrails, plan, probe and report for ``testplan authz-check`` (n38 phase 1).

The "authz pair" check: for each configured read route it makes three calls,
once each, and judges them together:

1. **b_own** - account B reads its own object. The control: it must succeed,
   or a denial on the next two calls proves nothing.
2. **a_cross** - account A, a different account, reads B's object. Must be
   denied.
3. **anon** - the same request with no credentials. Must be denied.

A *finding* means A (or an anonymous caller) got B's data. It becomes a draft
private note for Ram (``[Product][Security] ...``) in the run's evidence
folder. Nothing here posts it anywhere.

Every guardrail is code, not convention:

* **Hosts.** A request goes only to a host on the targets file's explicit
  ``allowed_hosts`` *and* shaped like an integ host (a dash-separated part of
  the first label is ``integ``: ``integ-x``, ``x-integ``, ``id-integ``), over
  https, never to a host with ``prod`` anywhere in it, never to an IP literal.
  Staging and every other host are refused. Redirects are never followed; a
  3xx is recorded as the answer. Each send checks the host again. Local mode
  goes to loopback only (the mock server used to test this).
* **Read methods only.** GET and HEAD. Any other method, a request body, or a
  header that could override the method or carry a credential is refused at
  plan time, and again at send time.
* **Volume.** One request per route per role, no retries (a network error is
  recorded, not repeated), at most ``MAX_ROUTES`` routes and
  ``MAX_TOTAL_REQUESTS`` requests, at least ``MIN_INTERVAL_S`` between two
  requests.
* **Approval.** A live run needs ``--go`` with the token the dry run prints.
  It names a digest of the exact route set (ids, methods, URLs) and the PT
  date, so an approval covers that set for that day only. It also needs
  ``--heads-up-sent`` (Ram told the owners; nothing here sends that).
* **Tokens.** Dedicated account A and B tokens, from the Keychain only
  (``tpb-authz:account-a`` / ``tpb-authz:account-b`` by default). Each must be
  a JWT whose issuer is on the product's ``token_issuers`` list and has no
  ``prod`` in it, that has not expired, and whose identity is not a protected
  shared account (read from the n35 protected-accounts file, never written
  here; each must list its ``identities``: login emails or Okta subs). A and
  B must be different accounts. With no protected accounts configured, or one
  without identities, the guard cannot run, so the check refuses.
* **Kill switch.** A stop file (``~/.agents/AUTHZ_STOP`` by default) blocks a
  start and is read again before every request.
* **Secrets.** Tokens are never printed or written. Every report, log line,
  summary and draft goes through :func:`scrub`: tokens, cookies, emails and
  auth-shaped headers are masked, and no response body is ever kept (only the
  status, the field names and a short hash).

Team values (hosts, routes, object ids, issuers, repos) live in a local file
outside git: ``~/.config/jira-testplan-bot/authz_targets.yaml`` or
``AUTHZ_TARGETS_FILE``. ``securitytests/authz_targets.example.yaml`` shows the
shape with placeholders.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import subprocess
import time
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Optional
from zoneinfo import ZoneInfo

import yaml

try:
    from ..uat_mcp.redact import MASK, redact
except ImportError:  # loaded as top-level `app` (PYTHONPATH=src, e.g. pass_ticket.py)
    from uat_mcp.redact import MASK, redact  # type: ignore[no-redef]

# --- ceilings (a raise is a reviewed commit) ---------------------------------
ROLES = ("b_own", "a_cross", "anon")
MAX_ROUTES = 10
MAX_TOTAL_REQUESTS = MAX_ROUTES * len(ROLES)  # one per route per role, never more
READ_METHODS = ("GET", "HEAD")
MIN_INTERVAL_S = 1.0  # at most one request a second, overall
REQUEST_TIMEOUT_S = 20
MIN_TOKEN_LEFT_S = 5 * 60
DEFAULT_DENIED = (401, 403, 404)
DEFAULT_ANON_DENIED = (401, 403)

DEFAULT_TARGETS_FILE = "~/.config/jira-testplan-bot/authz_targets.yaml"
DEFAULT_STOP_FILE = "~/.agents/AUTHZ_STOP"
DEFAULT_EVIDENCE_DIR = "~/.local/share/jira-testplan-bot/authz-runs"
DEFAULT_KEYCHAIN = {"a": "tpb-authz:account-a", "b": "tpb-authz:account-b"}
TZ = "America/Los_Angeles"
LOCAL_ISSUER = "http://127.0.0.1/mock-issuer"
USER_AGENT = "testplan-authz-check/1 (n38)"

_ROUTE_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
# What a dry run or preflight puts in a URL whose object id is not filled in yet.
UNSET_OBJECT = "B-OBJECT-ID-UNSET"
_PLACEHOLDER = re.compile(r"(?i)todo|replace|<[^>]*>|xxx|example")
# Headers a route may never set itself: credentials come from the Keychain only,
# and a method override would turn a GET into a write.
_FORBIDDEN_HEADER = re.compile(r"(?i)auth|cookie|token|session|secret|api[-_]?key|password|method|override")
_IDENTITY_CLAIMS = ("sub", "uid", "email", "preferred_username", "upn", "username", "user_name", "login")


class Refused(Exception):
    """A guardrail said no. The message says which one and why."""


# --- redaction -----------------------------------------------------------------

_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
_COOKIE_TEXT = re.compile(r"(?i)\b((?:set-)?cookie\s*[:=]\s*)(?!REDACTED\b)[^\r\n]+")
_SECRET_KEY = re.compile(r"(?i)^(authorization|proxy-authorization|cookie|set-cookie|x-api-key)$|token|secret|"
                         r"password|session|api[-_]?key")


def scrub(value: Any, secrets: Iterable[str] = ()) -> Any:
    """A copy of ``value`` safe to print or write: the UAT redactor, then every
    known secret literal, emails, cookie text and secret-named keys masked."""
    secrets = [s for s in secrets if s and len(s) >= 6]

    def text(s: str) -> str:
        for secret in secrets:
            s = s.replace(secret, MASK)
        s = redact(s)
        s = _COOKIE_TEXT.sub(lambda m: m.group(1) + MASK, s)
        return _EMAIL.sub("<email>", s)

    def walk(v: Any) -> Any:
        if isinstance(v, str):
            return text(v)
        if isinstance(v, dict):
            return {(text(k) if isinstance(k, str) else k):
                    (MASK if isinstance(k, str) and _SECRET_KEY.search(k) and v2 not in (None, "", MASK)
                     else walk(v2)) for k, v2 in v.items()}
        if isinstance(v, (list, tuple)):
            return [walk(x) for x in v]
        return v

    return walk(value)


# --- targets file -----------------------------------------------------------------


def targets_path(explicit: Optional[str] = None) -> Path:
    return Path(os.path.expanduser(explicit or os.environ.get("AUTHZ_TARGETS_FILE") or DEFAULT_TARGETS_FILE))


def load_targets(path: Path) -> dict:
    if not path.exists():
        raise Refused(f"no targets file at {path} (copy securitytests/authz_targets.example.yaml and fill it in)")
    try:
        data = yaml.safe_load(path.read_text()) or {}
    except yaml.YAMLError as e:
        raise Refused(f"{path} is not valid YAML ({e.__class__.__name__})")
    if not isinstance(data, dict):
        raise Refused(f"{path} must be a mapping")
    if not isinstance(data.get("routes"), list) or not data["routes"]:
        raise Refused(f"{path} lists no routes")
    if not isinstance(data.get("products"), dict) or not data["products"]:
        raise Refused(f"{path} lists no products")
    return data


# --- hosts ------------------------------------------------------------------------


def host_of(url: str) -> str:
    try:
        return (urllib.parse.urlparse(url).hostname or "").lower()
    except ValueError:
        return ""


def is_loopback(host: str) -> bool:
    return host in ("127.0.0.1", "localhost", "::1")


def is_integ_host(host: str) -> bool:
    return "integ" in host.split(".")[0].split("-")


def allowed_hosts(config: dict) -> set[str]:
    """The explicit allow list from the targets file, narrowed to
    AUTHZ_ALLOWED_HOSTS when that is set. Every entry must itself be an integ
    host: a file that lists anything else is refused whole (fails closed)."""
    listed = config.get("allowed_hosts")
    if not isinstance(listed, list) or not listed:
        raise Refused("the targets file has no allowed_hosts list")
    hosts = set()
    for h in listed:
        h = str(h).strip().lower()
        if "prod" in h or not is_integ_host(h) or "*" in h or "/" in h:
            raise Refused(f"allowed_hosts entry {h!r} is not a named integ host; fix the targets file")
        hosts.add(h)
    pinned = {h.strip().lower() for h in os.environ.get("AUTHZ_ALLOWED_HOSTS", "").split(",") if h.strip()}
    return hosts & pinned if pinned else hosts


def check_host(url: str, *, allow_list: set[str], local: bool = False) -> str:
    """Return the host, or raise Refused. Fails closed."""
    try:
        parsed = urllib.parse.urlparse(url)
        host = (parsed.hostname or "").lower()
        port = parsed.port
    except ValueError:
        raise Refused(f"{url!r} is not a valid URL")
    if not host:
        raise Refused(f"no host in {url!r}")
    if parsed.username or parsed.password:
        raise Refused(f"{host}: credentials in a URL are refused")
    if local:
        if not is_loopback(host) or parsed.scheme not in ("http", "https"):
            raise Refused(f"local mode talks to loopback only, not {host}")
        return host
    if "prod" in host:
        raise Refused(f"{host} looks like production; authz checks never touch prod")
    if is_loopback(host) or re.fullmatch(r"[\d.]+|\[?[0-9a-f:]+\]?", host):
        raise Refused(f"{host}: a live run needs a named integ host")
    if parsed.scheme != "https":
        raise Refused(f"{url}: a live run must use https")
    if port not in (None, 443):
        raise Refused(f"{host}:{port}: only the default https port is allowed")
    if not is_integ_host(host):
        raise Refused(f"{host} is not an integ host (want integ-*, *-integ or *-integ-*); authz checks run on integ only")
    if host not in allow_list:
        raise Refused(f"{host} is not on the allow list (the targets file's allowed_hosts, or AUTHZ_ALLOWED_HOSTS)")
    return host


# --- routes and plan ----------------------------------------------------------------


@dataclass
class Route:
    id: str
    product: str
    title: str
    method: str
    url: str  # resolved: B's object id is in it
    url_template: str
    headers: dict[str, str]
    expect_denied: tuple[int, ...]
    expect_anon: tuple[int, ...]

    @property
    def host(self) -> str:
        return host_of(self.url)


@dataclass
class Plan:
    routes: list[Route]
    local: bool
    interval_s: float
    # Route ids whose object id is unset (preview plans only). Such a plan can be
    # shown, never approved or run.
    missing_objects: list[str] = field(default_factory=list)

    @property
    def total_requests(self) -> int:
        return len(self.routes) * len(ROLES)

    @property
    def hosts(self) -> list[str]:
        return sorted({r.host for r in self.routes})

    def digest(self) -> str:
        shape = [[r.id, r.method, r.url] for r in sorted(self.routes, key=lambda r: r.id)]
        return hashlib.sha256(json.dumps(shape, separators=(",", ":")).encode()).hexdigest()[:10]

    def go_token(self, today: str) -> str:
        if self.missing_objects:
            raise Refused(f"no go token while route(s) {', '.join(self.missing_objects)} have no object id")
        return f"go-authz-{self.digest()}-{len(self.routes)}r-{today}"


def _codes(value: Any, default: tuple[int, ...], what: str, rid: str) -> tuple[int, ...]:
    if value is None:
        return default
    if not isinstance(value, list) or not value or not all(isinstance(c, int) for c in value):
        raise Refused(f"route {rid}: {what} must be a list of status codes")
    if any(not 300 <= c <= 499 for c in value):
        raise Refused(f"route {rid}: {what} may list only 3xx/4xx codes (a 2xx is never a denial)")
    return tuple(value)


def object_missing(obj: Any) -> bool:
    obj = str(obj or "")
    return not obj or bool(_PLACEHOLDER.search(obj))


def _validate_route(raw: Any, products: dict, seen: set[str], *, preview: bool = False) -> dict:
    if not isinstance(raw, dict):
        raise Refused("every route must be a mapping")
    rid = str(raw.get("id") or "")
    if not _ROUTE_ID.match(rid):
        raise Refused(f"route id {rid!r} must be lowercase letters, digits and dashes")
    if rid in seen:
        raise Refused(f"route id {rid} appears twice")
    seen.add(rid)
    if raw.get("product") not in products:
        raise Refused(f"route {rid}: product {raw.get('product')!r} is not in the products list")
    method = str(raw.get("method") or "GET").upper()
    if method not in READ_METHODS:
        raise Refused(f"route {rid}: method {method} refused; only {'/'.join(READ_METHODS)} reads are allowed")
    for key in ("body", "data", "json", "form"):
        if raw.get(key) is not None:
            raise Refused(f"route {rid}: a request {key} is refused (reads only)")
    url = str(raw.get("url") or "")
    if "{b_object_id}" not in url:
        raise Refused(f"route {rid}: url must contain {{b_object_id}}, so the request names B's object")
    obj = str(raw.get("b_object_id") or "")
    if object_missing(obj):
        if not preview:
            raise Refused(f"route {rid}: b_object_id is unset or a placeholder; fill in an object account B owns "
                          f"(testplan authz-setup object {rid} <id>)")
        obj = ""
    headers = raw.get("headers") or {}
    if not isinstance(headers, dict):
        raise Refused(f"route {rid}: headers must be a mapping")
    for name in headers:
        if _FORBIDDEN_HEADER.search(str(name)):
            raise Refused(f"route {rid}: header {name!r} is refused (credentials come from the Keychain; "
                          "no method override)")
    return {"id": rid, "product": raw["product"], "title": str(raw.get("title") or rid), "method": method,
            "url_template": url, "object": obj, "headers": {str(k): str(v) for k, v in headers.items()},
            "expect_denied": _codes(raw.get("expect_denied"), DEFAULT_DENIED, "expect_denied", rid),
            "expect_anon": _codes(raw.get("expect_anon"), DEFAULT_ANON_DENIED, "expect_anon", rid)}


def _with_base(url: str, base: str) -> str:
    """``url`` with its scheme and host swapped for ``base`` (local mode)."""
    u, b = urllib.parse.urlparse(url), urllib.parse.urlparse(base)
    return urllib.parse.urlunparse((b.scheme, b.netloc, u.path, u.params, u.query, ""))


def build_plan(config: dict, *, only: Optional[list[str]] = None, product: Optional[str] = None,
               local_base_url: Optional[str] = None, preview: bool = False) -> Plan:
    """The checked request plan. ``preview`` (dry run, preflight) lets a route
    with no object id through with a marker in its URL; such a plan has no go
    token, so it can never run."""
    products = config["products"]
    seen: set[str] = set()
    raws = [_validate_route(r, products, seen, preview=preview) for r in config["routes"]]
    if only:
        unknown = sorted(set(only) - seen)
        if unknown:
            raise Refused(f"unknown route(s): {', '.join(unknown)}; known: {', '.join(sorted(seen))}")
        raws = [r for r in raws if r["id"] in only]
    if product:
        if product not in products:
            raise Refused(f"unknown product {product!r}; known: {', '.join(sorted(products))}")
        raws = [r for r in raws if r["product"] == product]
    if not raws:
        raise Refused("no routes selected")
    if len(raws) > MAX_ROUTES:
        raise Refused(f"{len(raws)} routes selected; at most {MAX_ROUTES} per run")
    local = bool(local_base_url)
    allow = set() if local else allowed_hosts(config)
    routes = []
    missing = [r["id"] for r in raws if not r["object"]]
    for r in raws:
        url = r["url_template"].replace("{b_object_id}", urllib.parse.quote(r["object"] or UNSET_OBJECT, safe=""))
        if local:
            check_host(local_base_url, allow_list=allow, local=True)
            url = _with_base(url, local_base_url)
        check_host(url, allow_list=allow, local=local)
        routes.append(Route(id=r["id"], product=r["product"], title=r["title"], method=r["method"], url=url,
                            url_template=r["url_template"], headers=r["headers"],
                            expect_denied=r["expect_denied"], expect_anon=r["expect_anon"]))
    interval = float(config.get("min_interval_s") or MIN_INTERVAL_S)
    interval = 0.0 if local else max(interval, MIN_INTERVAL_S)
    plan = Plan(routes=routes, local=local, interval_s=interval, missing_objects=missing)
    if plan.total_requests > MAX_TOTAL_REQUESTS:
        raise Refused(f"{plan.total_requests} requests planned; the cap is {MAX_TOTAL_REQUESTS}")
    return plan


def pt_today(now: Optional[datetime] = None) -> str:
    return (now or datetime.now(timezone.utc)).astimezone(ZoneInfo(TZ)).strftime("%Y%m%d")


# --- kill switch ------------------------------------------------------------------


def stop_file(config: dict) -> Path:
    return Path(os.path.expanduser(os.environ.get("AUTHZ_STOP_FILE") or config.get("stop_file") or DEFAULT_STOP_FILE))


# --- tokens (never printed) ----------------------------------------------------------

Runner = Callable[..., subprocess.CompletedProcess]


def jwt_claims(token: str) -> Optional[dict]:
    parts = token.split(".")
    if len(parts) != 3:
        return None
    try:
        pad = "=" * (-len(parts[1]) % 4)
        claims = json.loads(base64.urlsafe_b64decode(parts[1] + pad))
    except (ValueError, TypeError):
        return None
    return claims if isinstance(claims, dict) else None


def keychain_services(config: dict, product: str) -> dict[str, str]:
    accounts = config.get("accounts") or {}
    per_product = (config["products"].get(product) or {}).get("keychain") or {}
    return {k: str(per_product.get(k) or (accounts.get(k) or {}).get("keychain") or DEFAULT_KEYCHAIN[k])
            for k in ("a", "b")}


def read_keychain(service: str, run: Optional[Runner] = None) -> str:
    """The token stored under ``service``. Raises Refused; never echoes it."""
    run = run or subprocess.run
    try:
        r = run(["security", "find-generic-password", "-s", service, "-w"], capture_output=True, text=True,
                timeout=15)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise Refused(f"could not read the Keychain for {service} ({e.__class__.__name__})")
    if r.returncode != 0:
        raise Refused(f"no token in the Keychain under {service}")
    token = (r.stdout or "").strip()
    if not token:
        raise Refused(f"the Keychain item {service} is empty")
    return token


def identity_values(claims: dict) -> set[str]:
    out: set[str] = set()
    for k in _IDENTITY_CLAIMS:
        v = claims.get(k)
        if isinstance(v, str) and v.strip():
            v = v.strip().lower()
            out.add(v)
            if "@" in v:
                out.add(v.split("@", 1)[0])
    return out


def protected_names(account: dict) -> set[str]:
    names = {str(account.get("alias") or "").strip().lower()}
    for i in account.get("identities") or []:
        i = str(i).strip().lower()
        if i:
            names.add(i)
            if "@" in i:
                names.add(i.split("@", 1)[0])
    names.discard("")
    return names


def check_not_protected(claims: dict, accounts: list[dict], which: str, *, strict: bool = True) -> list[str]:
    """Refuse a token that belongs to a protected shared account (always), or
    when the protected-accounts file is missing (always).

    What cannot be confirmed (a protected account lists no identities, or the
    token carries no identity claim) is refused when ``strict`` (a run), and
    returned as warnings otherwise (storing a token: ``authz-check --go``
    re-checks strictly before any request)."""
    if not accounts:
        raise Refused("no protected accounts are configured (n35 protected-accounts file), so the shared-account "
                      "guard cannot run; refusing")
    ids = identity_values(claims)
    for a in accounts:
        if ids & protected_names(a):
            raise Refused(f"account {which}'s token belongs to protected shared account {a.get('alias')}; "
                          "use the dedicated security-pair accounts")
    unknown: list[str] = []
    unmatched = [str(a.get("alias")) for a in accounts if not [i for i in a.get("identities") or [] if str(i).strip()]]
    if unmatched:
        unknown.append(f"protected account(s) {', '.join(unmatched)} list no identities (login email or Okta sub) "
                       "in the protected-accounts file, so a token cannot be matched against them; add them")
    if not ids:
        unknown.append(f"account {which}'s token carries no identity claim, so it cannot be checked against the "
                       "protected accounts")
    if unknown and strict:
        raise Refused(unknown[0])
    return unknown


def identity_fingerprint(claims: dict) -> str:
    return hashlib.sha256("|".join(sorted(identity_values(claims))).encode()).hexdigest()[:10]


def check_token(token: str, *, which: str, issuers: list[str], protected: list[dict],
                now: Optional[float] = None, strict: bool = True) -> dict:
    """Refuse a token we cannot confirm is a live, non-prod, non-shared one.
    Returns safe facts (issuer host, minutes left, identity fingerprint, and
    ``warnings``: what could not be confirmed, only when not ``strict``)."""
    claims = jwt_claims(token)
    if claims is None:
        raise Refused(f"account {which}'s token is not a JWT, so its issuer and owner cannot be checked")
    iss = str(claims.get("iss") or "")
    if not iss:
        raise Refused(f"account {which}'s token has no issuer")
    if "prod" in iss.lower():
        raise Refused(f"account {which}'s token was issued by {host_of(iss) or iss}, which looks like production")
    if not issuers:
        raise Refused("the targets file lists no token_issuers for this product")
    for want in issuers:
        if "prod" in str(want).lower():
            raise Refused(f"token_issuers entry {want!r} looks like production; fix the targets file")
    if not any(iss == w or iss.startswith(str(w).rstrip("/") + "/") for w in issuers):
        raise Refused(f"account {which}'s token issuer {host_of(iss) or 'unknown'} is not a listed non-prod issuer")
    exp = claims.get("exp")
    if not isinstance(exp, (int, float)):
        raise Refused(f"account {which}'s token has no expiry")
    left = exp - (now if now is not None else time.time())
    if left < MIN_TOKEN_LEFT_S:
        raise Refused(f"account {which}'s token expires in {max(0, int(left // 60))} min; refresh it")
    warnings = check_not_protected(claims, protected, which, strict=strict)
    return {"issuer_host": host_of(iss), "minutes_left": int(left // 60), "identity": identity_fingerprint(claims),
            "warnings": warnings}


def local_token(which: str, now: Optional[float] = None) -> str:
    """An unsigned JWT for the loopback mock (local mode only)."""
    def b64(d: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")
    claims = {"iss": LOCAL_ISSUER, "sub": f"mock-account-{which}", "email": f"mock-{which}@authz.test",
              "exp": int((now or time.time()) + 3600)}
    return f"{b64({'alg': 'none', 'typ': 'JWT'})}.{b64(claims)}.mock-signature-{which}"


def resolve_tokens(config: dict, plan: Plan, protected: list[dict], *, run: Optional[Runner] = None,
                   now: Optional[float] = None) -> tuple[dict[str, dict[str, str]], list[str]]:
    """{product: {"a": token, "b": token}} and safe pre-flight lines."""
    tokens: dict[str, dict[str, str]] = {}
    lines: list[str] = []
    cache: dict[str, str] = {}
    for product in sorted({r.product for r in plan.routes}):
        if plan.local:
            pair = {k: local_token(k, now) for k in ("a", "b")}
            issuers = [LOCAL_ISSUER]
        else:
            services = keychain_services(config, product)
            pair = {}
            for k, svc in services.items():
                if svc not in cache:
                    cache[svc] = read_keychain(svc, run)
                pair[k] = cache[svc]
            issuers = list((config["products"][product] or {}).get("token_issuers") or [])
        # Every slot is checked strictly here, before any request: a token
        # stored with an identity warning (authz-setup token) stops the run.
        slots = ({k: f"{product} account {k.upper()} (local mock)" for k in ("a", "b")} if plan.local else
                 {k: f"slot {svc} ({product} account {k.upper()})" for k, svc in services.items()})
        facts = {}
        for k in ("a", "b"):
            try:
                facts[k] = check_token(pair[k], which=k.upper(), issuers=issuers, protected=protected, now=now)
            except Refused as e:
                raise Refused(f"{slots[k]}: {e}") from None
        if pair["a"] == pair["b"] or facts["a"]["identity"] == facts["b"]["identity"]:
            raise Refused(f"{slots['a']} and {slots['b']} hold the same account; the pair needs two accounts "
                          "(re-store one with testplan authz-setup token)")
        tokens[product] = pair
        for k in ("a", "b"):
            f = facts[k]
            lines.append(f"{product} account {k.upper()}: issuer {f['issuer_host']}, expires in "
                         f"{f['minutes_left']} min, identity #{f['identity']}, not a protected account")
    return tokens, lines


# --- the probe ----------------------------------------------------------------------


@dataclass
class Call:
    route: Route
    role: str

    @property
    def as_account(self) -> Optional[str]:
        return {"b_own": "b", "a_cross": "a", "anon": None}[self.role]


def calls_for(plan: Plan) -> list[Call]:
    return [Call(r, role) for r in plan.routes for role in ROLES]


def _fields(data: Any, depth: int = 0) -> list[str]:
    """The response's field names (never values), unwrapping result/data."""
    if isinstance(data, list):
        return _fields(data[0], depth) if data else []
    if not isinstance(data, dict):
        return []
    if depth < 3 and len(data) == 1:
        (k, v), = data.items()
        if k in ("result", "data", "json") and isinstance(v, (dict, list)):
            return [f"{k}."] + _fields(v, depth + 1)
    return sorted(str(k) for k in data)[:25]


def observe(response: Any) -> dict:
    """What we keep of a response: status, type, size, field names and a short
    hash. The body itself is never kept."""
    body = response.content or b""
    ctype = (response.headers.get("content-type") or "").split(";")[0].strip()
    fields: list[str] = []
    if "json" in ctype and body:
        try:
            fields = _fields(json.loads(body))
        except ValueError:
            fields = []
    out = {"status": response.status_code, "content_type": ctype, "bytes": len(body),
           "body_sha": hashlib.sha256(body).hexdigest()[:12] if body else "", "fields": fields}
    loc = response.headers.get("location")
    if loc and 300 <= response.status_code < 400:
        out["redirect_host"] = host_of(loc) or "(relative)"
    return out


def send(call: Call, token: Optional[str], *, client: Any, allow_list: set[str], local: bool) -> dict:
    """One request, no retry. Re-checks the method and host first."""
    route = call.route
    if route.method not in READ_METHODS:
        raise Refused(f"route {route.id}: {route.method} is not a read method")
    check_host(route.url, allow_list=allow_list, local=local)
    if call.as_account and not token:
        raise Refused(f"route {route.id}: no token for account {call.as_account.upper()}")
    headers = {"Accept": "application/json", "User-Agent": USER_AGENT, **route.headers}
    if call.as_account:
        headers["Authorization"] = f"Bearer {token}"
    started = time.monotonic()
    try:
        resp = client.request(route.method, route.url, headers=headers)
    except Exception as e:  # network error: recorded, never retried
        return {"status": None, "error": e.__class__.__name__, "ms": int((time.monotonic() - started) * 1000)}
    out = observe(resp)
    out["ms"] = int((time.monotonic() - started) * 1000)
    return out


def make_client() -> Any:
    import httpx

    # No redirects, no retries, no proxy or netrc from the environment.
    return httpx.Client(follow_redirects=False, timeout=REQUEST_TIMEOUT_S, trust_env=False,
                        transport=httpx.HTTPTransport(retries=0))


def probe(plan: Plan, tokens: dict[str, dict[str, str]], *, client: Any, allow_list: set[str], stop: Path,
          sleep: Callable[[float], None] = time.sleep, log: Callable[[str], None] = lambda s: None) -> dict:
    """{route_id: {role: observation}}; stops at the kill switch."""
    results: dict[str, dict[str, dict]] = {r.id: {} for r in plan.routes}
    calls = calls_for(plan)
    if len(calls) > MAX_TOTAL_REQUESTS:
        raise Refused(f"{len(calls)} requests planned; the cap is {MAX_TOTAL_REQUESTS}")
    sent = 0
    last = None
    for call in calls:
        if stop.exists():
            for c in calls[sent:]:
                results[c.route.id].setdefault(c.role, {"status": None, "error": "not sent: kill switch"})
            log(f"kill switch on ({stop}); stopped after {sent} request(s)")
            break
        if last is not None and plan.interval_s:
            wait = plan.interval_s - (time.monotonic() - last)
            if wait > 0:
                sleep(wait)
        token = tokens.get(call.route.product, {}).get(call.as_account) if call.as_account else None
        last = time.monotonic()
        results[call.route.id][call.role] = send(call, token, client=client, allow_list=allow_list, local=plan.local)
        sent += 1
        obs = results[call.route.id][call.role]
        log(f"{call.route.id} {call.role}: {obs.get('status') or obs.get('error')}")
    return results


# --- judging --------------------------------------------------------------------------


def _ok(obs: dict) -> bool:
    s = obs.get("status")
    return isinstance(s, int) and 200 <= s < 300


def judge(route: Route, obs: dict[str, dict]) -> dict:
    b, a, n = obs.get("b_own") or {}, obs.get("a_cross") or {}, obs.get("anon") or {}
    notes: list[str] = []
    a_leak, n_leak = _ok(a), _ok(n)
    a_denied = a.get("status") in route.expect_denied
    n_denied = n.get("status") in route.expect_anon
    if a_leak:
        same = bool(a.get("body_sha")) and a.get("body_sha") == b.get("body_sha")
        notes.append("account A got a 2xx for B's object" + (" with the same body hash as B's own read" if same else ""))
    if n_leak:
        notes.append("an anonymous call got a 2xx for B's object")
    if a_leak or n_leak:
        outcome = "finding"
    elif any((o.get("error") or "").startswith("not sent") for o in (b, a, n)):
        outcome = "stopped"
    elif not _ok(b):
        outcome = "inconclusive"
        notes.append(f"account B could not read its own object ({b.get('status') or b.get('error')}); "
                     "the denials prove nothing until the control passes")
    elif a_denied and n_denied:
        outcome = "pass"
    else:
        outcome = "review"
        if not a_denied:
            notes.append(f"account A got {a.get('status') or a.get('error')}, not one of {list(route.expect_denied)}")
        if not n_denied:
            notes.append(f"anonymous got {n.get('status') or n.get('error')}, not one of {list(route.expect_anon)}")
    return {"route": route.id, "product": route.product, "title": route.title, "method": route.method,
            "host": route.host, "path": urllib.parse.urlparse(route.url_template).path,
            "outcome": outcome, "notes": notes, "calls": {role: obs.get(role) or {} for role in ROLES}}


def overall(verdicts: list[dict]) -> str:
    outcomes = {v["outcome"] for v in verdicts}
    for o in ("finding", "stopped", "inconclusive", "review"):
        if o in outcomes:
            return o
    return "pass"


# --- reports and drafts -------------------------------------------------------------------


def evidence_dir(config: dict) -> Path:
    return Path(os.path.expanduser(os.environ.get("AUTHZ_EVIDENCE_DIR") or config.get("evidence_dir")
                                   or DEFAULT_EVIDENCE_DIR))


def product_name(config: dict, product: str) -> str:
    return str((config["products"].get(product) or {}).get("display") or product.title())


def summarize(plan: Plan, verdicts: list[dict], *, started: datetime, ended: datetime, approval: Optional[str],
              preflight: list[str], secrets: Iterable[str] = ()) -> dict:
    return scrub({
        "check": "authz-pair", "mode": "local" if plan.local else "integ",
        "started_at": started.isoformat(), "ended_at": ended.isoformat(),
        "outcome": overall(verdicts), "approval": approval, "preflight": preflight,
        "requests_planned": plan.total_requests,
        "requests_sent": sum(1 for v in verdicts for c in v["calls"].values()
                             if c and not (c.get("error") or "").startswith("not sent")),
        "routes": verdicts,
    }, secrets)


def _status(c: dict) -> str:
    return str(c.get("status") or c.get("error") or "n/a")


def report_md(summary: dict) -> str:
    lines = [f"# Authz pair check ({summary['mode']})", "",
             f"**Outcome:** {summary['outcome']}  ",
             f"**When:** {summary['started_at']} to {summary['ended_at']}  ",
             f"**Requests:** {summary['requests_sent']} sent of {summary['requests_planned']} planned  ",
             f"**Approval:** {summary['approval'] or 'none (local run)'}", "",
             "Evidence is redacted: status, field names and a short body hash only; no body, token or email is kept.",
             "", "| Route | Outcome | B reads own | A reads B's | Anonymous |", "|---|---|---|---|---|"]
    for v in summary["routes"]:
        c = v["calls"]
        lines.append(f"| {v['route']} ({v['method']} {v['host']}{v['path']}) | {v['outcome']} | "
                     f"{_status(c['b_own'])} | {_status(c['a_cross'])} | {_status(c['anon'])} |")
    detail = [v for v in summary["routes"] if v["notes"]]
    if detail:
        lines += ["", "## Notes", ""]
        lines += [f"- **{v['route']}**: {'; '.join(v['notes'])}" for v in detail]
    lines += ["", "## Pre-flight", ""] + [f"- {p}" for p in summary["preflight"]]
    return "\n".join(lines) + "\n"


def finding_draft(config: dict, verdict: dict, *, when: str) -> str:
    """A private draft for Ram. Never posted by this tool."""
    product = product_name(config, verdict["product"])
    who = "account A (a dedicated account in another brokerage)" if _ok(verdict["calls"]["a_cross"]) \
        else "an anonymous caller (no credentials)"
    rows = "\n".join(f"| {role} | {_status(c)} | {c.get('bytes', '')} | {', '.join(c.get('fields') or [])} | "
                     f"{c.get('body_sha', '')} |" for role, c in verdict["calls"].items())
    return "\n".join([
        f"# [{product}][Security] {verdict['title']}: {who.split(' (')[0]} can read another account's object",
        "",
        "> DRAFT for Ram. Private: not filed, not posted. Labels when filed: `security`. Severity: Ram to set.",
        "",
        "## What happened",
        "",
        f"On {when}, `testplan authz-check` read one object owned by account B through "
        f"`{verdict['method']} {verdict['host']}{verdict['path']}` three times: as B (control), as {who}, "
        "and with no credentials. The second or third read succeeded.",
        "",
        "## Evidence (redacted)",
        "",
        "| Caller | Status | Bytes | Fields returned | Body hash |",
        "|---|---|---|---|---|",
        rows,
        "",
        *(f"- {n}" for n in verdict["notes"]),
        "",
        "## Expected",
        "",
        "Only account B (and anyone B shared the object with) can read it; account A and an anonymous caller "
        "are refused (401/403/404).",
        "",
        "## Repro (no secrets)",
        "",
        "1. Sign in as account B and note the id of an object B owns.",
        "2. Request the route above with account A's session. It should be refused.",
        "3. Request it again with no session. It should be refused.",
        "",
    ]) + "\n"


def _write_private(path: Path, text: str, *, append: bool = False) -> None:
    """Create or update ``path`` as 0600 (owner only). A plain write_text uses
    the umask (usually 0644), which left report.md and summary.json world-readable;
    chmod after the write also tightens a file an older run left at 0644."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | (os.O_APPEND if append else os.O_TRUNC), 0o600)
    with os.fdopen(fd, "a" if append else "w") as f:
        f.write(text)
    os.chmod(path, 0o600)


def write_outputs(config: dict, summary: dict, run_dir: Path, secrets: Iterable[str] = ()) -> dict[str, Any]:
    """summary.json, report.md and one draft per finding, all scrubbed and 0600
    in a 0700 folder; plus a 0600 line in runs.jsonl beside the run folders."""
    run_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(run_dir, 0o700)
    paths: dict[str, Any] = {"dir": str(run_dir), "drafts": []}
    _write_private(run_dir / "summary.json", json.dumps(scrub(summary, secrets), indent=2) + "\n")
    _write_private(run_dir / "report.md", scrub(report_md(summary), secrets))
    paths["report"] = str(run_dir / "report.md")
    for v in summary["routes"]:
        if v["outcome"] != "finding":
            continue
        p = run_dir / f"finding-draft-{v['route']}.md"
        _write_private(p, scrub(finding_draft(config, v, when=summary["started_at"][:10]), secrets))
        paths["drafts"].append(str(p))
    line = {"at": summary["started_at"], "mode": summary["mode"], "outcome": summary["outcome"],
            "routes": {v["route"]: v["outcome"] for v in summary["routes"]}, "dir": str(run_dir)}
    _write_private(run_dir.parent / "runs.jsonl", json.dumps(scrub(line, secrets)) + "\n", append=True)
    return paths


def run_record(summary: dict, paths: dict) -> dict:
    """What goes on the UAT run: per-route pass/fail with redacted evidence.
    Never the draft text, so nothing downstream can post a finding."""
    return {"check": "authz-pair", "at": summary["started_at"], "mode": summary["mode"],
            "outcome": summary["outcome"], "report": paths.get("report"),
            "private_drafts": len(paths.get("drafts") or []),
            "routes": [{"route": v["route"], "product": v["product"], "outcome": v["outcome"],
                        "statuses": {role: c.get("status") or c.get("error") for role, c in v["calls"].items()},
                        "fields": {role: c.get("fields") or [] for role, c in v["calls"].items()},
                        "body_sha": {role: c.get("body_sha") or "" for role, c in v["calls"].items()}}
                       for v in summary["routes"]]}


async def record_on_run(db: Any, run_id: int, record: dict) -> bool:
    """Append ``record`` to the run's ``security_exploratory`` list. Outside
    the case results, so the progress key, the review and every poster ignore it."""
    from .db.base import utcnow

    res = await db["uat_runs"].update_one({"_id": run_id}, {"$push": {"security_exploratory": scrub(record)},
                                                            "$set": {"updated_at": utcnow()}})
    return bool(getattr(res, "matched_count", 0))


# --- dry run ------------------------------------------------------------------------------


def _template_path(r: Route) -> str:
    u = urllib.parse.urlparse(r.url_template)
    return u.path + (f"?{urllib.parse.unquote(u.query)}" if u.query else "")


def dry_run_lines(config: dict, plan: Plan, today: str, stop: Path) -> list[str]:
    """The whole request plan, one line per request: method, host, path (the
    object id shown as {b_object_id}), who sends it and what must come back."""
    lines = [f"authz-check plan ({'local mock' if plan.local else 'integ'}), nothing sent",
             f"  routes: {len(plan.routes)} of at most {MAX_ROUTES}; requests: {plan.total_requests} "
             f"(one per route per role; cap {MAX_TOTAL_REQUESTS}); no retries; no redirects followed",
             f"  pacing: at least {plan.interval_s:g}s between requests",
             f"  hosts: {', '.join(plan.hosts)}",
             f"  kill switch: {stop} ({'ON - a run would refuse' if stop.exists() else 'off'})"]
    n = 0
    for r in plan.routes:
        unset = " (object id NOT SET)" if r.id in plan.missing_objects else ""
        lines.append(f"  - {r.id} [{product_name(config, r.product)}] {r.title}{unset}")
        for role, who, expect in (("b_own", "account B", "2xx (control)"),
                                  ("a_cross", "account A", f"denied {list(r.expect_denied)}"),
                                  ("anon", "no credentials", f"denied {list(r.expect_anon)}")):
            n += 1
            lines.append(f"      {n:>2}. {r.method} https://{r.host}{_template_path(r)}  as {who}; expect {expect}")
    lines.append(f"  records: report.md + summary.json under {evidence_dir(config)}/<UTC time>/ (status, field "
                 "names, body hash; never a body or token); with --run-id, per-route results on that UAT run")
    if not plan.local:
        for product in sorted({r.product for r in plan.routes}):
            svc = keychain_services(config, product)
            issuers = ", ".join(host_of(i) or i for i in (config["products"][product] or {}).get("token_issuers") or [])
            lines.append(f"  tokens ({product}): Keychain {svc['a']} (A), {svc['b']} (B); issuers: {issuers or 'NONE'}")
        lines.append("  token identities: not read here (no Keychain read); --preflight --check-tokens warns on an "
                     "unknown identity or A = B, and --go refuses that slot before any request")
        if plan.missing_objects:
            lines.append(f"  approval: none yet; {len(plan.missing_objects)} route(s) need an object id first "
                         "(testplan authz-check --preflight lists the fixes)")
        else:
            lines.append(f"  approval: --go {plan.go_token(today)} --heads-up-sent")
    return lines


# --- sample report (no network) -------------------------------------------------------------


def sample_summary(config: dict, plan: Plan, *, now: Optional[datetime] = None) -> dict:
    """What a run of ``plan`` would record if every route passed, built from
    made-up observations: the report and UAT-run record formats, nothing sent."""
    now = now or datetime.now(timezone.utc)
    fake = {"b_own": {"status": 200, "content_type": "application/json", "bytes": 512,
                      "body_sha": "0123456789ab", "fields": ["id", "name", "updatedAt"], "ms": 120},
            "a_cross": {"status": 403, "content_type": "application/json", "bytes": 40,
                        "body_sha": "ba9876543210", "fields": ["message"], "ms": 80},
            "anon": {"status": 401, "content_type": "", "bytes": 0, "body_sha": "", "fields": [], "ms": 60}}
    verdicts = [judge(r, {role: dict(o) for role, o in fake.items()}) for r in plan.routes]
    return summarize(plan, verdicts, started=now, ended=now, approval=None if plan.local else "<go token>",
                     preflight=["(sample: made-up observations, nothing was sent)"])
