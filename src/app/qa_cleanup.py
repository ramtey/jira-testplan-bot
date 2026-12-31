"""Throwaway test records a runner left on shared integ (n75): ``testplan qa-cleanup``.

Runners name what they create after the ticket, e.g. ``QA SK-3479 throwaway``
(a DigiSign draft), ``QA3318 Maple Ave packet 1``, or a Prime file
``3288 QA SK-3288 outbox 1206``. They pile up on the shared accounts.

**Dry-run by default**: read every source, match names, and list what would
go, with each record's age and how it would be deleted. Nothing is written
anywhere but the local state file (``QA_CLEANUP_STATE_FILE``, mode 600) that
``qa-fixtures-check`` reads.

Sources (records are ``{product, kind, id, name, created_at}``):

* ``--from FILE``: a JSON dump, either such records or a read tool's answer
  (``{"files": [...]}``, ``{"envelopes": [...]}``; ids, names and dates are
  found under the usual keys), optionally wrapped as
  ``{"product", "kind", "records"}``.
* ``QA_CLEANUP_MCP_URL`` + ``QA_CLEANUP_MCP_TOKEN_FILE`` +
  ``QA_CLEANUP_MCP_READS``: JSON-RPC ``tools/call`` on the MCP server, for
  read tools only (``search``/``list``/``find``/``get`` in the name; any other
  tool is refused before a call).

A record is **eligible** only if its name matches a pattern, it has a creation
time older than ``QA_CLEANUP_MIN_AGE_HOURS`` (no time: never eligible), and
its id is not protected (``QA_CLEANUP_PROTECTED_IDS`` plus the registered
fixture ids). An unreadable source, or an answer whose shape is not recognised
(an error object, a dict without a known list key), is reported as not read,
never as "nothing to clean"; only a known list key holding ``[]`` is empty.

``--apply --go <token>`` deletes the eligible records whose kind has a
``QA_CLEANUP_DELETE_ROUTES`` entry (HTTP DELETE, integ hosts only), and only
when the token equals the one that day's dry-run printed for exactly that set.
Kinds without a route are listed as manual.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import stat
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo

import httpx

from .config import settings

DEFAULT_PATTERNS = [
    # "QA SK-3479 throwaway", "3288 QA SK-3288 outbox 1206", "QA3318 Maple Ave packet 1"
    r"^(?:\d+\s+)?QA(?:\s[A-Z][A-Z0-9]*-\d{1,6}|\d{3,6})\b",
]
READ_TOOL = re.compile(r"(^|_)(search|list|find|get)(_|$)")
ID_KEYS = ("id", "fileId", "envelopeId", "transactionId", "calculationId", "templateId", "documentId")
NAME_KEYS = ("name", "title", "envelopeName", "fileName", "subject", "displayName")
DATE_KEYS = ("createdAt", "created_at", "created", "dateCreated", "createdDate", "createdOn")
LIST_KEYS = ("records", "items", "data", "results", "files", "envelopes", "transactions", "calculations",
             "templates", "value")
PT = ZoneInfo("America/Los_Angeles")
EXIT_OK, EXIT_USAGE, EXIT_PARTIAL, EXIT_REFUSED = 0, 2, 3, 5
HTTP_TIMEOUT = 20.0


@dataclass
class Record:
    product: str
    kind: str
    id: str
    name: str
    created_at: str | None = None
    source: str = ""


@dataclass
class Match:
    product: str
    kind: str
    id: str
    name: str
    created_at: str | None
    age_hours: float | None
    eligible: bool
    why: str
    delete_via: str
    source: str


def patterns() -> list[re.Pattern]:
    return [re.compile(p) for p in (settings.qa_cleanup_name_patterns or DEFAULT_PATTERNS)]


def protected_ids() -> set[str]:
    ids = {str(x) for x in settings.qa_cleanup_protected_ids}
    for v in (settings.qa_fixture_digisign_template_id, settings.qa_fixture_digisign_envelope_id,
              settings.qa_fixture_digisign_mint_template_id, settings.qa_fixture_digisign_mint_envelope_id):
        if v.strip():
            ids.add(v.strip())
    return ids


# ------------------------------------------------------------ normalise -----

def _first(d: dict, keys: tuple[str, ...]):
    for k in keys:
        if d.get(k) not in (None, ""):
            return d[k]
    return None


def shape_problem(body) -> str | None:
    """Why ``body`` is not a recognisable inventory, or None.

    Only a bare list of records, or a dict holding one of ``LIST_KEYS`` as a
    list, is an inventory; an empty such list is an empty inventory. Anything
    else (``{"error": "permission denied"}``, a dict without a list key, a
    list of strings) is an answer we did not understand, so the source was
    not read: never "nothing to clean".
    """
    if isinstance(body, list):
        items = body
    elif isinstance(body, dict):
        key = next((k for k in LIST_KEYS if isinstance(body.get(k), list)), None)
        if key is None:
            err = next((body[k] for k in ("error", "message", "detail", "errors") if body.get(k) not in (None, "")),
                       None)
            if err is not None:
                return f"answer is an error, not a list: {str(err)[:120]}"
            keys = ", ".join(sorted(str(k) for k in body)[:8]) or "none"
            return f"unrecognised answer shape: no list under {'/'.join(LIST_KEYS[:4])}/... (keys: {keys})"
        items = body[key]
    else:
        return f"unrecognised answer shape: {type(body).__name__}, not a list or an object"
    if items and not any(isinstance(it, dict) and _first(it, ID_KEYS) is not None and _first(it, NAME_KEYS) is not None
                         for it in items):
        return f"unrecognised answer shape: {len(items)} entr{'y' if len(items) == 1 else 'ies'}, none with an id and a name"
    return None


def normalise(body, *, product: str = "", kind: str = "", source: str = "") -> list[Record]:
    """Records from a dump or a read tool's answer. Entries without an id or name are dropped.

    An unrecognised shape yields ``[]`` here; callers must check ``shape_problem`` first so that
    it is reported as a source not read rather than an empty inventory.
    """
    if isinstance(body, dict) and isinstance(body.get("records"), list) and (body.get("product") or body.get("kind")):
        product, kind = str(body.get("product") or product), str(body.get("kind") or kind)
    items = body if isinstance(body, list) else None
    if isinstance(body, dict):
        for k in LIST_KEYS:
            if isinstance(body.get(k), list):
                items = body[k]
                if not kind and k not in ("records", "items", "data", "results", "value"):
                    kind = k.rstrip("s")
                break
    out = []
    for it in items or []:
        if not isinstance(it, dict):
            continue
        rid, name = _first(it, ID_KEYS), _first(it, NAME_KEYS)
        if rid is None or name is None:
            continue
        out.append(Record(product=str(it.get("product") or product or "?"), kind=str(it.get("kind") or kind or "?"),
                          id=str(rid), name=str(name),
                          created_at=(str(_first(it, DATE_KEYS)) if _first(it, DATE_KEYS) is not None else None),
                          source=source))
    return out


def _age_hours(created: str | None, now: float) -> float | None:
    if not created:
        return None
    s = created.strip()
    try:
        if re.fullmatch(r"\d{10,13}", s):
            t = int(s) / (1000 if len(s) == 13 else 1)
        else:
            d = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
            if d.tzinfo is None:
                d = d.replace(tzinfo=dt.timezone.utc)
            t = d.timestamp()
    except ValueError:
        return None
    return round((now - t) / 3600, 1)


def _route_key(r: Record | Match) -> str:
    return f"{r.product}:{r.kind}"


def classify(records: list[Record], *, now: float | None = None) -> list[Match]:
    now = now or time.time()
    pats, protected = patterns(), protected_ids()
    min_age = max(0, settings.qa_cleanup_min_age_hours)
    routes = settings.qa_cleanup_delete_routes or {}
    seen, out = set(), []
    for r in records:
        key = (r.product, r.kind, r.id)
        if key in seen or not any(p.search(r.name) for p in pats):
            continue
        seen.add(key)
        age = _age_hours(r.created_at, now)
        if r.id in protected:
            ok, why = False, "protected id (a registered fixture or QA_CLEANUP_PROTECTED_IDS)"
        elif age is None:
            ok, why = False, "no readable creation time: never deleted"
        elif age < min_age:
            ok, why = False, f"younger than {min_age} h (a run may still use it)"
        else:
            ok, why = True, f"matches and is {age} h old"
        via = "DELETE route" if _route_key(r) in routes else "manual (no delete route configured)"
        out.append(Match(r.product, r.kind, r.id, r.name, r.created_at, age, ok, why, via, r.source))
    return sorted(out, key=lambda m: (m.product, m.kind, -(m.age_hours or 0), m.id))


def go_token(matches: list[Match], *, today: str | None = None) -> str | None:
    """The token --apply must quote: the eligible, deletable set and today's PT date."""
    ids = sorted(f"{_route_key(m)}:{m.id}" for m in matches if m.eligible and m.delete_via == "DELETE route")
    if not ids:
        return None
    day = today or dt.datetime.now(PT).strftime("%Y%m%d")
    digest = hashlib.sha256("\n".join(ids).encode()).hexdigest()[:10]
    return f"go-cleanup-{digest}-{len(ids)}r-{day}"


# --------------------------------------------------------------- sources -----

def read_dump(path: str) -> tuple[list[Record], dict]:
    name = f"file {path}"
    try:
        body = json.loads(Path(path).expanduser().read_text())
    except OSError as e:
        return [], {"name": name, "ok": False, "reason": f"unreadable ({type(e).__name__})", "count": 0}
    except ValueError:
        return [], {"name": name, "ok": False, "reason": "not JSON", "count": 0}
    bad = shape_problem(body)
    if bad:
        return [], {"name": name, "ok": False, "reason": bad, "count": 0}
    recs = normalise(body, source=name)
    return recs, {"name": name, "ok": True, "reason": "", "count": len(recs)}


def _token_file(path: str) -> tuple[str | None, str]:
    if not path.strip():
        return None, "no token file configured"
    p = Path(path).expanduser()
    try:
        st = p.stat()
    except OSError:
        return None, f"token file {p} does not exist"
    if stat.S_IMODE(st.st_mode) & 0o077:
        return None, f"token file {p} is not mode 600; not read"
    tok = p.read_text().strip()
    return (tok or None), ("" if tok else f"token file {p} is empty")


def _host_problem(url: str) -> str | None:
    u = urlsplit(url)
    if u.scheme != "https" or not u.hostname:
        return "not an https URL"
    if "prod" in u.hostname.lower():
        return f"{u.hostname} looks like production"
    return None


def _rpc_body(r: httpx.Response) -> dict | None:
    """A JSON-RPC answer, as plain JSON or the last SSE ``data:`` event."""
    text = r.text or ""
    if "text/event-stream" in r.headers.get("content-type", ""):
        datas = [ln[5:].strip() for ln in text.splitlines() if ln.startswith("data:")]
        text = datas[-1] if datas else ""
    try:
        body = json.loads(text)
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


def read_mcp(*, transport: httpx.BaseTransport | None = None) -> tuple[list[Record], list[dict]]:
    url, reads = settings.qa_cleanup_mcp_url.strip(), settings.qa_cleanup_mcp_reads or []
    if not url:
        return [], []
    name = f"mcp {urlsplit(url).hostname}"
    bad = _host_problem(url)
    if bad:
        return [], [{"name": name, "ok": False, "reason": bad, "count": 0}]
    token, why = _token_file(settings.qa_cleanup_mcp_token_file)
    if not token:
        return [], [{"name": f"{name} {r.get('tool', '?')}", "ok": False, "reason": why, "count": 0} for r in reads] \
            or [{"name": name, "ok": False, "reason": why, "count": 0}]
    headers = {"authorization": f"Bearer {token}", "accept": "application/json, text/event-stream",
               "content-type": "application/json"}
    token = None
    records, sources = [], []
    with httpx.Client(timeout=HTTP_TIMEOUT, transport=transport, follow_redirects=False) as c:
        try:
            r = c.post(url, headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": "2025-06-18", "capabilities": {},
                "clientInfo": {"name": "testplan-qa-cleanup", "version": "1"}}})
        except httpx.HTTPError as e:
            return [], [{"name": name, "ok": False, "reason": f"unreachable ({type(e).__name__})", "count": 0}]
        if r.status_code != 200:
            return [], [{"name": name, "ok": False, "count": 0,
                         "reason": f"initialize answered HTTP {r.status_code}"
                                   + (" (token expired or not allowed; not proof of absence)"
                                      if r.status_code in (401, 403) else "")}]
        sid = r.headers.get("mcp-session-id")
        if sid:
            headers["mcp-session-id"] = sid
        try:
            c.post(url, headers=headers, json={"jsonrpc": "2.0", "method": "notifications/initialized"})
        except httpx.HTTPError:
            pass
        for i, spec in enumerate(reads, start=2):
            tool = str(spec.get("tool") or "")
            src = f"{name} {tool}"
            if not READ_TOOL.search(tool):
                sources.append({"name": src, "ok": False, "count": 0,
                                "reason": "refused: not a read tool (search/list/find/get)"})
                continue
            try:
                r = c.post(url, headers=headers, json={"jsonrpc": "2.0", "id": i, "method": "tools/call",
                                                       "params": {"name": tool, "arguments": spec.get("arguments") or {}}})
            except httpx.HTTPError as e:
                sources.append({"name": src, "ok": False, "reason": f"unreachable ({type(e).__name__})", "count": 0})
                continue
            body = _rpc_body(r) if r.status_code == 200 else None
            result = (body or {}).get("result") if body else None
            if not isinstance(result, dict) or result.get("isError"):
                reason = (f"HTTP {r.status_code}" if r.status_code != 200
                          else "tool error" if isinstance(result, dict) else "unparsed answer")
                sources.append({"name": src, "ok": False, "reason": reason, "count": 0})
                continue
            payload = result.get("structuredContent")
            if payload is None:
                for part in result.get("content") or []:
                    if isinstance(part, dict) and part.get("type") == "text":
                        try:
                            payload = json.loads(part["text"])
                            break
                        except (ValueError, KeyError, TypeError):
                            continue
            if payload is None:
                sources.append({"name": src, "ok": False, "reason": "no structured answer", "count": 0})
                continue
            bad = shape_problem(payload)
            if bad:
                sources.append({"name": src, "ok": False, "reason": bad, "count": 0})
                continue
            got = normalise(payload, product=str(spec.get("product") or ""), kind=str(spec.get("kind") or ""),
                            source=src)
            records += got
            sources.append({"name": src, "ok": True, "reason": "", "count": len(got)})
    return records, sources


# ------------------------------------------------------------------ run -----

def inventory(dumps: list[str], *, transport: httpx.BaseTransport | None = None,
              now: float | None = None) -> dict:
    records, sources = [], []
    for d in dumps:
        recs, src = read_dump(d)
        records += recs
        sources.append(src)
    recs, srcs = read_mcp(transport=transport)
    records += recs
    sources += srcs
    matches = classify(records, now=now)
    return {"at": dt.datetime.now(PT).strftime("%Y-%m-%d %H:%M %Z"), "at_epoch": now or time.time(),
            "sources": sources, "matches": [asdict(m) for m in matches],
            "go": go_token(matches), "min_age_hours": settings.qa_cleanup_min_age_hours}


def save_state(report: dict) -> Path:
    p = Path(settings.qa_cleanup_state_file).expanduser()
    p.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(report, f, indent=2)
    os.chmod(p, 0o600)
    return p


def apply(report: dict, go: str, *, transport: httpx.BaseTransport | None = None) -> dict:
    """Delete the eligible records with a route, if ``go`` matches the report. Never retries."""
    if not report.get("go"):
        return {"refused": "nothing deletable: no eligible record has a delete route", "deleted": [], "failed": []}
    if go != report["go"]:
        return {"refused": f"--go {go!r} does not match this listing's {report['go']!r} (the set or the day changed); "
                           "re-run the dry-run and get a new go", "deleted": [], "failed": []}
    if any(not s.get("ok") for s in report.get("sources", [])):
        return {"refused": "a source was not read; apply only after a complete listing", "deleted": [], "failed": []}
    routes = settings.qa_cleanup_delete_routes or {}
    deleted, failed = [], []
    with httpx.Client(timeout=HTTP_TIMEOUT, transport=transport, follow_redirects=False) as c:
        for m in report["matches"]:
            if not (m["eligible"] and m["delete_via"] == "DELETE route"):
                continue
            route = routes.get(f"{m['product']}:{m['kind']}") or {}
            url = str(route.get("url") or "").replace("{id}", quote(m["id"], safe=""))
            bad = _host_problem(url) if url else "no url"
            token, why = _token_file(str(route.get("token_file") or ""))
            if bad or not token:
                failed.append({"id": m["id"], "name": m["name"], "why": bad or why})
                continue
            try:
                r = c.delete(url, headers={"authorization": f"Bearer {token}"})
            except httpx.HTTPError as e:
                failed.append({"id": m["id"], "name": m["name"], "why": f"unreachable ({type(e).__name__}); "
                               "outcome unknown, check before re-running"})
                continue
            finally:
                token = None
            (deleted if r.status_code in (200, 202, 204) else failed).append(
                {"id": m["id"], "name": m["name"], **({} if r.status_code in (200, 202, 204)
                                                       else {"why": f"HTTP {r.status_code}"})})
    return {"refused": None, "deleted": deleted, "failed": failed}
