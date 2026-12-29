"""The handoff Swarm gets for a ticket the router sends its way (goal N1).

Built automatically, sent only by a person. ``qa_router`` stores a route;
for a Swarm or both route this module builds, next to it:

* the handoff JSON, in the shape of Swarm pilot #1 (SK-2435): the ticket, the
  plan and its progress key, the build to test with its gate, the base URL,
  the shared preconditions, up to SWARM_MAX_CASES cases (id, title,
  preconditions, steps, expected, test data, account label), what is out of
  scope and why, and what to send back;
* the DM text to post with it (one top-level DM per ticket, JSON attached).

Case text comes from the plan with the bot's internal annotations removed.
Parenthesised account mentions (anything with a username before an
@) become "(use the '<label>' login)": Swarm gets account labels, never
usernames or passwords. A PII scan (emails, bare usernames, passwords,
tokens, phone numbers) and an internal annotation scan block the handoff
on any hit.

The build gate comes from a live ``deploy_check`` (step uat): confirmed when
every repo the cases exercise has its fix on the test environment, "check it
yourself first" when no source could say, and blocked when a read shows the
fix missing (``state: blocked``) until a recheck finds it.

The handoff waits as ``pending_approval``. It is posted when Ram presses Send
to Swarm and confirms (``send``), when he posts it by hand and marks it sent
(``mark_sent``), or, with ``SWARM_AUTOSEND_ENABLED``, when the watcher's
auto-send finds every gate passing (n16). Every sender claims the handoff
under one send lock (``claim_send``), so no two ever post it, nor two handoffs
at once. ``results_received`` frees Swarm's one slot; the watcher's follow-up
(``swarm_followup``) records it from Swarm's results.json.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime
from typing import Any, Protocol

from fastapi import HTTPException

from ..build_targets import short_name
from ..config import settings
from ..db.base import utcnow
from . import qa_router
from .swarm_notes import ANNOTATION_MARKERS, strip_notes, strip_regression_notes

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Text cleaning
# ---------------------------------------------------------------------------

_ACCOUNT_PAREN = re.compile(r"\([^()]*?[\w.+-]+@[^()]*\)")


def scrub_accounts(text: Any, label: str) -> Any:
    if not isinstance(text, str):
        return text
    return _ACCOUNT_PAREN.sub(f"(use the '{label}' login)", text)


def _clean(text: Any, label: str) -> Any:
    return scrub_accounts(strip_notes(text), label)


# ---------------------------------------------------------------------------
# PII scan
# ---------------------------------------------------------------------------

_OCTET = r"25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d"

PII_PATTERNS = [
    ("email", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")),
    ("username", re.compile(r"(?<![\w/@.])[A-Za-z0-9._%+-]{3,}@(?=[\s)'\",;:]|$)")),
    ("password", re.compile(r"(?i)\b(?:pass(?:word|wd)?|pwd)\b\s*(?:is\s*)?[:=]\s*\S+")),
    ("token", re.compile(r"\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|xox[abprs]-[A-Za-z0-9-]{10,}"
                         r"|AKIA[0-9A-Z]{16}|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]+)")),
    ("token", re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/-]{16,}")),
    ("token", re.compile(r"(?i)\b(?:api[_-]?key|secret|token|client[_-]?secret)\b\s*[:=]\s*['\"]?[A-Za-z0-9._~+/-]{12,}")),
    ("phone", re.compile(r"(?<![\d-])(?:\+?1[\s.-]?)?\(?\d{3}\)?[\s.-]\d{3}[\s.-]\d{4}(?![\d-])")),
    # c5 zero-secret scan. Each kind below is a secret, not personal data.
    ("private_key", re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----")),
    # A Vault secret path (KV v2 data/metadata form, or a mount with two more
    # segments), or a vault CLI read/write of any path. Not a repo path: the
    # mount must start the path (nothing like "src/" before it).
    ("vault_path", re.compile(
        r"(?<![\w./-])(?:secret|kv|kv-v2|fnf)/(?:data|metadata)/[\w.-]+"
        r"|(?<![\w./-])(?:secret|kv|kv-v2|fnf)/[\w.-]+/[\w.-]+"
        r"|\bvault\s+(?:kv\s+)?(?:get|read|write|put|list|patch)\s+(?:-\S+\s+)*\S+")),
    # macOS Keychain: the security CLI reading or writing an item, a named
    # keychain item or service, or a keychain file.
    ("keychain", re.compile(
        r"\bsecurity\s+(?:find|add|delete)-(?:generic|internet)-password\b[^\n]*"
        r"|(?i:\bkeychain[ _-]?(?:item|service|entry|account)\s*[:=]\s*['\"]?[\w.@-]{3,})"
        r"|[\w.-]+\.keychain(?:-db)?\b")),
    # A Cookie / Set-Cookie header with a value (name=value), whole line.
    ("cookie", re.compile(r"(?i)(?<![\w-])(?:set-)?cookie['\"]?\s*:\s*['\"]?[^\s=;:'\"]+=[^\n]*")),
    # RFC1918 private IPv4 (10/8, 172.16/12, 192.168/16), full dotted quad only:
    # never a version like 10.4.1, never a public address like 192.169.1.1.
    ("private_ip", re.compile(
        r"(?<![\w.])(?:10\.(?:" + _OCTET + r")|172\.(?:1[6-9]|2\d|3[01])|192\.168)"
        r"(?:\.(?:" + _OCTET + r")){2}(?![\w]|\.\d)")),
    # A local home path names the account (and the Mac) it came from.
    ("home_path", re.compile(r"(?<![\w/])/(?:Users|home)/[A-Za-z0-9._-]+/")),
]
SECRET_KINDS = frozenset({"password", "token", "private_key", "vault_path", "keychain", "cookie", "private_ip"})


def _strings(value: Any, path: str = ""):
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, dict):
        for k, v in value.items():
            yield from _strings(v, f"{path}.{k}" if path else str(k))
    elif isinstance(value, list):
        for i, v in enumerate(value):
            yield from _strings(v, f"{path}[{i}]")


def _mask(s: str) -> str:
    return s[:3] + "…" if len(s) > 4 else "…"


def pii_scan(handoff_json: dict, dm_text: str) -> list[dict]:
    """Every PII-looking string, as ``{"kind", "where", "sample"}`` (masked)."""
    hits = []
    for where, text in list(_strings(handoff_json)) + [("dm_text", dm_text or "")]:
        for kind, pattern in PII_PATTERNS:
            for m in pattern.finditer(text):
                hits.append({"kind": kind, "where": where, "sample": _mask(m.group(0))})
    return hits


def annotation_scan(handoff_json: dict, dm_text: str) -> list[tuple[str, str]]:
    """The annotation kind and location of each hit, without the note text."""
    return [(kind, where)
            for where, value in (*_strings(handoff_json), ("dm_text", dm_text or ""))
            for kind, pattern in ANNOTATION_MARKERS
            for _ in pattern.finditer(value)]


def annotation_block_reason(handoff: dict) -> str | None:
    hits = annotation_scan(handoff.get("json") or {}, handoff.get("dm_text") or "")
    if hits:
        locations = ", ".join(f"{kind} in {where}" for kind, where in hits[:5])
        return f"Internal plan notes remain ({len(hits)}): {locations}. Recheck before sharing."
    return None


def guard_annotations(handoff: dict) -> None:
    if reason := annotation_block_reason(handoff):
        raise _err(409, "internal_notes_found", reason)


# ---------------------------------------------------------------------------
# The cases
# ---------------------------------------------------------------------------

_REGRESSION = re.compile(r"\bSteps:\s*(.+?)\s*Expected:\s*(.+)$", re.S)
_NUMBERED = re.compile(r"(?:^|\s)\d+\.\s+")
_VIEWPORT = re.compile(r"\b(\d{3,4})x(\d{3,4})\b")
_LETTERED = re.compile(r"\(([a-z])\)\s")

WHY_NO_STEPS = "regression line has no steps and expected result to hand off"


def case_entry(c: dict, label: str) -> dict | None:
    """One case as Swarm gets it, or None when there is nothing to hand off."""
    item = c.get("case")
    if isinstance(item, dict):
        out = {"id": c["id"], "title": _clean(item.get("title"), label)}
        if item.get("preconditions"):
            out["preconditions"] = _clean(item["preconditions"], label)
        out["steps"] = [_clean(s, label) for s in item.get("steps") or [] if isinstance(s, str)]
        out["expected"] = _clean(item.get("expected"), label)
        if item.get("test_data"):
            out["test_data"] = _clean(item["test_data"], label)
        out["account_label"] = label
        return out if out["steps"] and out["expected"] else None
    if not isinstance(item, str):
        return None
    text = scrub_accounts(strip_regression_notes(item), label)
    m = _REGRESSION.search(text or "")
    if not m:
        return None
    steps = [s.strip() for s in _NUMBERED.split(m.group(1)) if s.strip()]
    if not steps:
        return None
    return {"id": c["id"], "title": text, "steps": steps, "expected": m.group(2).strip(),
            "account_label": label}


def _out_of_scope(route: dict, cases: list[dict], skipped: dict[str, str]) -> list[dict]:
    """Every case not handed off, with why, grouped: where it runs, then already
    passed, then over the limit, then unit-tested (pilot #1's order)."""
    placement = route.get("placement") or {}
    excluded = (route.get("cases") or {}).get("excluded") or {}
    handed = set((route.get("cases") or {}).get("swarm") or [])
    order = {None: 0, qa_router.WHY_PASSED: 1, qa_router.WHY_OVER_LIMIT: 2, qa_router.WHY_UNIT: 3}
    rows = []
    for pos, c in enumerate(cases):
        cid = c["id"]
        if cid in handed and cid not in skipped:
            continue
        why = skipped.get(cid) or excluded.get(cid)
        if why is None:
            p = placement.get(cid) or {}
            why = p.get("why") or (
                f"{qa_router._PLATFORM_WORDS.get(p.get('platform'), p.get('platform'))} case; "
                "the local runner takes it")
        rows.append((order.get(why, 0), pos, {"id": cid, "why": why}))
    return [r for _, _, r in sorted(rows, key=lambda t: (t[0], t[1]))]


# ---------------------------------------------------------------------------
# The build gate
# ---------------------------------------------------------------------------


def _clock(at: datetime) -> str:
    out = at.strftime("%H:%MZ")
    if settings.swarm_local_tz:
        try:
            from zoneinfo import ZoneInfo

            local = at.astimezone(ZoneInfo(settings.swarm_local_tz))
            tz = local.tzname() or ""
            if len(tz) == 3 and tz[1] in "SD" and tz.endswith("T"):
                tz = tz[0] + "T"  # PST/PDT -> PT
            hour = local.strftime("%I").lstrip("0") or "12"
            out += f" ({hour}:{local.strftime('%M')}{local.strftime('%p').lower()} {tz})"
        except Exception:  # noqa: BLE001 — a bad zone name only loses the local time
            logger.warning("SWARM_LOCAL_TZ %r is not a time zone", settings.swarm_local_tz)
    return out


def _env_label(target: dict | None, family: str) -> str:
    """``integ (integ-west)`` when the deploy source names the copy, else ``integ``."""
    from ..deploy_check import env_family

    for d in (target or {}).get("deploy") or []:
        if env_family(d.get("env")) != family:
            continue
        names = [d.get("env")] + str(d.get("source") or "").split("/")
        for n in names:
            if n and n != family and env_family(n) == family and re.fullmatch(r"[\w.-]+", n):
                return f"{family} ({n.split('.')[-1] if '.' in n else n})"
    return family


def build_gate(check: dict, ticket: dict, repos: list[str]) -> dict:
    """``{"status", "text", "dm", "builds", "lines"}`` for the repos the handed-off
    cases exercise. ``status``: confirmed / swarm_checks / wrong_build /
    not_deployed. ``wrong_build`` (n30): integ runs another branch's build
    (a feature/* reskin), so the handoff is held like a missing fix."""
    targets = {t["repo"]: t for t in ticket.get("targets") or []}
    entries = [r for r in check.get("repos") or [] if not repos or r["repo"] in repos]
    family = (check.get("families") or ["integ"])[0]
    when = _clock(datetime.fromisoformat(check["checked_at"])) if check.get("checked_at") else "now"
    builds, confirmed, tags, to_check, missing, wrong = [], [], [], [], [], []
    for e in entries:
        if e["state"] == "not_applicable":
            continue
        name, sha = short_name(e["repo"]), (e.get("commit") or "")[:7]
        # The why, also when the fix is missing: integ on another branch's build.
        wrong.extend(w for w in e.get("wrong_build") or [] if w not in wrong)
        prs = [m for m in e.get("matched") or [] if m.get("number")]
        pr_words = ", ".join(f"#{m['number']}" for m in prs)
        builds.append({"repo": e["repo"], "env": _env_label(targets.get(e["repo"]), family),
                       "required_commit": e.get("commit"),
                       "pr": ", ".join(f"{e['repo']}#{m['number']}" for m in prs) or None})
        what = f"{family} {name} contains {sha}" + (f" (PR {pr_words})" if pr_words else "")
        if e["state"] == "deployed":
            confirmed.append(what)
            for d in ((e.get("envs") or {}).get(family) or {}).get("deployed") or []:
                tag = d.get("tag") or (d.get("deployed_commit") or "")[:7]
                if tag and f"{family} {name} {tag}" not in tags:
                    tags.append(f"{family} {name} {tag}")
        elif e["state"] == "not_deployed":
            missing.extend(e.get("lines") or [f"{name} fix {sha} is not on {family}"])
        elif e["state"] == "wrong_build":
            wrong.extend(w for w in e.get("wrong_build") or e.get("lines") or [] if w not in wrong)
        else:
            to_check.append(what)
    if check.get("status") == "unconfirmed" and not entries:
        to_check.append("the build " + "; ".join(check.get("lines") or []))
    if missing:
        text = "Not sendable yet: " + "; ".join(missing + wrong) + "."
        return {"status": "not_deployed", "text": text, "dm": text, "builds": builds, "lines": missing + wrong,
                "wrong_build": wrong}
    if wrong:
        text = "Not sendable yet: " + "; ".join(wrong) + "."
        return {"status": "wrong_build", "text": text, "dm": text, "builds": builds, "lines": wrong,
                "wrong_build": wrong}
    if to_check or not confirmed:
        what = " and ".join(to_check) or "the build contains the change"
        return {"status": "swarm_checks", "builds": builds, "lines": [],
                "text": (f"Before any case: confirm {what}. If it does not, stop and report every "
                         "case as blocked: build not deployed."),
                "dm": f"please confirm {what} before any case; if it doesn't, report every case as blocked."}
    seen = ", ".join(tags)
    return {"status": "confirmed", "builds": builds, "lines": [],
            "text": (f"Build already confirmed by us: {'; '.join(confirmed)} as of {when}"
                     + (f", {seen}" if seen else "") + ". You don't need to check it. If the change "
                     "is not there, stop and report every case as blocked: build not deployed."),
            "dm": (f"we confirmed {'; '.join(confirmed)} at {when}" + (f", {seen}" if seen else "")
                   + ", so you don't need to check it.")}


# ---------------------------------------------------------------------------
# Building
# ---------------------------------------------------------------------------


def _body(plan) -> dict:
    body = plan.body
    if isinstance(body, str):
        try:
            body = json.loads(body)
        except (ValueError, TypeError):
            body = {}
    return body if isinstance(body, dict) else {}


def build(route: dict, *, plan, cases: list[dict], ticket: dict, check: dict) -> dict:
    """``(json, dm_text, gate, skipped)`` as a dict, pure: no reads, no writes."""
    key = route["ticket_key"]
    body = _body(plan)
    logins = route.get("logins") or []
    label = logins[0] if logins else "Swarm"
    confs = settings.swarm_logins or {}
    by_id = {c["id"]: c for c in cases}
    placement = route.get("placement") or {}
    entries, skipped = [], {}
    for cid in (route.get("cases") or {}).get("swarm") or []:
        c = by_id.get(cid)
        e = case_entry(c, (placement.get(cid) or {}).get("login") or label) if c else None
        if e is None:
            skipped[cid] = WHY_NO_STEPS
        else:
            entries.append(e)
    repos = sorted({r for cid in (route.get("cases") or {}).get("swarm") or []
                    for r in (placement.get(cid) or {}).get("repos") or []})
    gate = build_gate(check, ticket, repos)
    shared = []
    for i, p in enumerate(body.get("shared_preconditions") or []):
        if isinstance(p, dict):
            shared.append({"id": p.get("id") or f"S{i + 1}", "text": _clean(p.get("text"), label)})
        elif isinstance(p, str):
            shared.append({"id": f"S{i + 1}", "text": _clean(p, label)})
    vp = next((m.group(0) for s in shared for m in [_VIEWPORT.search(s["text"] or "")] if m), None)
    base = {lb: (confs.get(lb) or {}).get("base_url") for lb in logins}
    out: dict[str, Any] = {
        "ticket": key, "plan_id": plan.id, "plan_version": plan.version,
        "progress_key": route.get("progress_key"),
        "builds": gate["builds"], "gate": gate["text"],
    }
    if any(base.values()):
        out["base_url"] = base[label] if len(base) == 1 else base
    if vp:
        out["viewport"] = f"{vp} unless the case says otherwise"
    out["shared_preconditions"] = shared
    out["cases"] = entries
    out["out_of_scope"] = _out_of_scope(route, cases, skipped)
    first = entries[0] if entries else None
    example = (f" (e.g. {first['id'].replace(':', '_')}-step{len(first['steps'])}.png)" if first else "")
    family = (check.get("families") or ["integ"])[0]
    run_block = {f"{short_name(b['repo']).replace('-', '_')}_build_seen":
                 f"{family} {short_name(b['repo'])} tag or commit you confirmed at the gate"
                 for b in gate["builds"]}
    run_block["account_label_used"] = label if len(logins) <= 1 else ", ".join(logins)
    if any(_LETTERED.search(s["text"] or "") for s in shared):
        run_block["test_data_used"] = "which record you used for each lettered item in the preconditions, name only"
    out["return"] = {
        "where": "files in this DM thread; nothing to Jira",
        "per_case": {"id": "case id as given", "status": "passed | failed | blocked",
                     "observed": "one or two lines on what you saw, quoting the Expected line it fails if failed",
                     "evidence": f"screenshot per check named <id>.png{example}",
                     "blocked_reason": "if blocked: what stopped you"},
        "run": run_block,
        "format": "one results.json in the thread plus the evidence files",
    }
    file_name = f"{key}-swarm.json"
    dm = dm_text(key, route.get("summary"), out, gate, file_name, label, logins)
    return {"json": out, "dm_text": dm, "gate": gate, "skipped": skipped, "file_name": file_name}


def _out_words(rows: list[dict]) -> str:
    counts: dict[str, int] = {}
    for r in rows:
        counts[r["why"]] = counts.get(r["why"], 0) + 1
    return "; ".join(f"{n} {why}" for why, n in counts.items())


def dm_text(key: str, summary: str | None, out: dict, gate: dict, file_name: str, label: str,
            logins: list[str]) -> str:
    n = len(out["cases"])
    urls = out.get("base_url")
    if isinstance(urls, str):
        base = urls
    elif isinstance(urls, dict) and any(urls.values()):
        base = ", ".join(f"{k}: {v}" for k, v in urls.items() if v)
    else:
        base = "the app behind that login"
    account = f"account *{label}*" if len(logins) <= 1 else "accounts " + ", ".join(f"*{x}*" for x in logins)
    lines = [f"*Swarm handoff: {key}*" + (f", {summary}" if summary else "")]
    vp = f" Viewport {out['viewport'].replace(' unless the case says otherwise', '')} unless a case says otherwise." \
        if out.get("viewport") else ""
    lines.append(f"• *In scope:* {n} web case{'s' if n != 1 else ''} on {base}, {account}.{vp} The full case "
                 f"list is in the attached {file_name}. Please follow the steps and expected results as written.")
    lines.append(f"• *Build:* {gate['dm']}")
    if out["shared_preconditions"]:
        ids = ", ".join(s["id"] for s in out["shared_preconditions"])
        lines.append(f"• *Setup:* shared preconditions {ids} are in the JSON. Use existing test data; please "
                     "don't create, send or edit anything a case doesn't ask for.")
    if out["out_of_scope"]:
        lines.append(f"• *Out of scope:* {_out_words(out['out_of_scope'])}.")
    lines.append("• *Send back in this thread:* a results.json (per case: id, passed/failed/blocked, what you "
                 "saw, evidence file names) and a screenshot per check.")
    lines.append("• Please *don't touch Jira*. I'll record the results on our side.")
    return "\n".join(lines)


async def build_for_route(db, route: dict, *, plan, cases: list[dict], ticket: dict | None) -> dict:
    """The stored handoff for a new route. A build that fails is stored as
    ``build_failed`` with the error, never as a handoff ready to send."""
    from .. import deploy_check

    now = utcnow()
    try:
        if ticket is None:
            raise ValueError("the ticket's builds were not read")
        check = deploy_check.evaluate(ticket, "uat")
        built = build({**route, "summary": ticket.get("summary")}, plan=plan, cases=cases,
                      ticket=ticket, check=check)
    except Exception as e:  # noqa: BLE001 — stored and shown; the next recheck retries
        logger.exception("swarm handoff for %s could not be built", route.get("ticket_key"))
        return {"state": "build_failed", "state_at": now, "error": f"{type(e).__name__}: {e}"[:400],
                "built_at": now}
    return _stored(built, check, now)


def _stored(built: dict, check: dict, now) -> dict:
    hits = pii_scan(built["json"], built["dm_text"])
    blocked = []
    if hits:
        blocked.append(f"PII scan: {len(hits)} hit(s) — " + ", ".join(
            f"{h['kind']} in {h['where']} ({h['sample']})" for h in hits[:5]))
    if reason := annotation_block_reason(built):
        blocked.append(reason)
    if built["gate"]["status"] == "not_deployed":
        blocked.append("build not deployed: " + "; ".join(built["gate"]["lines"]))
    elif built["gate"]["status"] == "wrong_build":
        blocked.append("wrong build on integ: " + "; ".join(built["gate"]["lines"]))
    if not built["json"]["cases"]:
        blocked.append("no case could be handed off")
    return {"state": "blocked" if blocked else "pending_approval", "state_at": now,
            "blocked_reasons": blocked, "pii_hits": hits, "json": built["json"],
            "dm_text": built["dm_text"], "file_name": built["file_name"],
            "gate": {"status": built["gate"]["status"], "text": built["gate"]["text"],
                     "wrong_build": built["gate"].get("wrong_build") or [],
                     "checked_at": check.get("checked_at")},
            "built_at": now, "error": None}


# ---------------------------------------------------------------------------
# Actions (all need a person)
# ---------------------------------------------------------------------------


class SlackSender(Protocol):
    async def send(self, channel: str, text: str, file_name: str, content: bytes) -> dict: ...


class SlackApiSender:
    """Posts one top-level message with the JSON attached, as the token's user.

    Uses Slack's external upload (files.getUploadURLExternal, upload,
    files.completeUploadExternal with ``initial_comment``). Needs the
    ``files:write`` scope on SLACK_USER_TOKEN.
    """

    def __init__(self, token: str | None = None):
        self.token = token or settings.slack_user_token

    async def send(self, channel: str, text: str, file_name: str, content: bytes) -> dict:
        import httpx

        if not self.token:
            raise RuntimeError("SLACK_USER_TOKEN is not set")
        auth = {"Authorization": f"Bearer {self.token}"}
        async with httpx.AsyncClient(timeout=30.0) as client:
            r = await client.post("https://slack.com/api/files.getUploadURLExternal", headers=auth,
                                  data={"filename": file_name, "length": str(len(content))})
            data = r.json()
            if not data.get("ok"):
                raise RuntimeError(f"Slack refused the upload: {data.get('error')}")
            up = await client.post(data["upload_url"], content=content)
            up.raise_for_status()
            r = await client.post("https://slack.com/api/files.completeUploadExternal", headers=auth,
                                  json={"files": [{"id": data["file_id"], "title": file_name}],
                                        "channel_id": channel, "initial_comment": text})
            done = r.json()
            if not done.get("ok"):
                raise RuntimeError(f"Slack refused the message: {done.get('error')}")
        f = (done.get("files") or [{}])[0]
        return {"file_id": data["file_id"], "permalink": f.get("permalink")}


def _err(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"error": code, "message": message})


async def _route_or_404(db, key: str) -> dict:
    doc = await qa_router.latest_for_ticket(db, key)
    if doc is None:
        raise _err(404, "no_route", f"{key.upper()} has not been routed")
    return doc


def _path(field: str, name: str) -> str:
    """``handoff.state`` on a route doc; plain ``state`` on a row that is the
    send record itself (``field`` empty: a c5 fix brief)."""
    return f"{field}.{name}" if field else name


def _sub(doc: dict | None, field: str) -> dict:
    return ((doc or {}).get(field) or {}) if field else (doc or {})


async def _set_state(db, doc: dict, state: str, *, expect: tuple[str, ...], extra: dict | None = None,
                     by: str | None = None, collection: str | None = None, field: str = "handoff") -> dict:
    coll = db[collection or qa_router.COLLECTION]
    now = utcnow()
    res = await coll.update_one(
        {"_id": doc["_id"], _path(field, "state"): {"$in": list(expect)}},
        {"$set": {_path(field, "state"): state, _path(field, "state_at"): now, **(extra or {})},
         "$push": {_path(field, "history"): {"state": state, "at": now, "by": by}}})
    if res.modified_count != 1:
        current = _sub(await coll.find_one({"_id": doc["_id"]}), field)
        what = "handoff" if field else "brief"
        raise _err(409, "handoff_state", f"the {what} is {current.get('state')}, not {' or '.join(expect)}")
    return await coll.find_one({"_id": doc["_id"]})


# ---------------------------------------------------------------------------
# Send lock (n16): one sender per handoff, one handoff per Swarm slot
# ---------------------------------------------------------------------------

LOCKS = "swarm_locks"
SLOT_MUTEX = "swarm_slot"
MUTEX_SECONDS = 60


async def _take_mutex(db, token: str) -> None:
    """The short global mutex around "is Swarm free? then claim". Without it two
    tickets could both see the slot free and both claim it. Raises 409 when
    another sender holds it; an abandoned one expires after a minute."""
    from datetime import timedelta

    from pymongo.errors import DuplicateKeyError

    now = utcnow()
    try:
        await db[LOCKS].find_one_and_update(
            {"_id": SLOT_MUTEX, "$or": [{"expires_at": {"$lte": now}}, {"owner": token}]},
            {"$set": {"owner": token, "at": now, "expires_at": now + timedelta(seconds=MUTEX_SECONDS)}},
            upsert=True)
    except DuplicateKeyError:
        raise _err(409, "send_in_progress", "another send to Swarm is being claimed right now; try again")


async def _drop_mutex(db, token: str) -> None:
    await db[LOCKS].delete_one({"_id": SLOT_MUTEX, "owner": token})


async def claim_send(db, doc: dict, *, owner: str, by: str | None, collection: str | None = None,
                     field: str = "handoff", expect: tuple[str, ...] = ("pending_approval",),
                     guard=None) -> dict:
    """Claim ``doc``'s handoff for one sender: ``pending_approval`` -> ``sending``
    with a lease (owner, token, expiry), atomically, and only while no other
    handoff holds Swarm's slot. Exactly one of any number of concurrent callers
    (the Send button, auto-send, two sweeps) wins; the rest get a 409 and send
    nothing. A lease that runs out is settled by `settle_expired_sends`, never
    by a blind re-send.

    ``collection`` / ``field`` / ``expect`` let another send record use the
    same lock: a c5 fix brief (``swarm_fix_send``) is its own row in
    ``swarm_fix_briefs`` with a top-level ``state`` (``field=""``) claimed
    from ``draft``. A fix brief asks the slot of every other send, its own
    ticket's included (``except_brief``: only its own row stands aside).

    ``guard``: an async callable run under the mutex after the slot check;
    a reason it returns refuses the claim (409 ``claim_refused``). The c5
    one-attempt-per-failing-run cap uses it, so two briefs of one run can
    never both be claimed."""
    import uuid
    from datetime import timedelta

    token = uuid.uuid4().hex
    await _take_mutex(db, token)
    try:
        h = _sub(doc, field)
        # Only a route handoff's own unsent build time lets a later pending
        # handoff stand aside; any other record waits behind every one.
        own = h.get("built_at") if field == "handoff" else None
        if field:
            busy = await qa_router.swarm_busy(db, except_key=doc["ticket_key"], own_built_at=own)
        else:
            busy = await qa_router.swarm_busy(db, except_brief=doc["_id"])
        if busy:
            raise _err(409, "swarm_busy", f"Swarm is busy with {busy['ticket_key']} ({busy['state_words']})")
        if guard is not None and (why := await guard()):
            raise _err(409, "claim_refused", why)
        now = utcnow()
        lease = {"owner": owner, "token": token, "at": now,
                 "expires_at": now + timedelta(minutes=settings.swarm_send_lease_minutes)}
        return await _set_state(db, doc, "sending", expect=expect, by=by, collection=collection, field=field,
                                extra={_path(field, "send_lease"): lease})
    finally:
        await _drop_mutex(db, token)


def lease_live(h: dict, now=None) -> bool:
    """A ``sending`` handoff whose lease has not run out: someone is posting it."""
    lease = h.get("send_lease") or {}
    exp = lease.get("expires_at")
    if h.get("state") != "sending" or exp is None:
        return False
    from .qa_router import _utc

    return _utc(exp) > _utc(now or utcnow())


async def renew_lease(db, doc: dict, *, collection: str | None = None, field: str = "handoff") -> bool:
    """Push this sender's lease out by another ``SWARM_SEND_LEASE_MINUTES``
    while it still owns the record (``sending`` + its token), before a further
    step of the same send (the one retry, or the DM read that settles an
    uncertain post). False: the lease is gone (settled by someone else), so
    the sender must do nothing more."""
    coll = db[collection or qa_router.COLLECTION]
    token = (_sub(doc, field).get("send_lease") or {}).get("token")
    if not token:
        return False
    res = await coll.update_one(
        {"_id": doc["_id"], _path(field, "state"): "sending", _path(field, "send_lease.token"): token},
        {"$set": {_path(field, "send_lease.expires_at"): utcnow() + _lease_delta()}})
    return res.matched_count == 1


async def finish_send(db, doc: dict, state: str, *, by: str | None, extra: dict | None = None,
                      collection: str | None = None, field: str = "handoff") -> dict:
    """Leave ``sending`` for ``state`` only while this sender's lease still owns
    the handoff (``expect`` sending + the lease token), clearing the lease."""
    coll = db[collection or qa_router.COLLECTION]
    token = (_sub(doc, field).get("send_lease") or {}).get("token")
    now = utcnow()
    res = await coll.update_one(
        {"_id": doc["_id"], _path(field, "state"): "sending", _path(field, "send_lease.token"): token},
        {"$set": {_path(field, "state"): state, _path(field, "state_at"): now, _path(field, "send_lease"): None,
                  **(extra or {})},
         "$push": {_path(field, "history"): {"state": state, "at": now, "by": by}}})
    if res.modified_count != 1:
        current = _sub(await coll.find_one({"_id": doc["_id"]}), field)
        what = "handoff" if field else "brief"
        raise _err(409, "handoff_state", f"the {what} is {current.get('state')} and no longer this sender's")
    return await coll.find_one({"_id": doc["_id"]})


async def settle_expired_sends(db, *, find_post) -> list[dict]:
    """Every ``sending`` handoff whose lease ran out (the sender crashed or hung),
    settled from a read of the DM, never by sending again:

    * the post is there -> ``sent`` (with its ts), so the follow-up watches it;
    * the read worked and there is no post -> back to ``pending_approval``
      with the reason, so a later send (by a person or auto-send) may retry;
    * the read failed -> ``needs_check``: a person looks at the DM, then marks
      it sent or runs it locally.

    ``find_post(ticket_key, since)`` returns ``{"ok", "ts", "permalink",
    "error"}``. Returns one ``{ticket_key, to, detail}`` per handoff settled."""
    out = []
    now = utcnow()
    async for doc in db[qa_router.COLLECTION].find({"handoff.state": "sending"}):
        h = doc["handoff"]
        lease = h.get("send_lease") or {}
        exp = lease.get("expires_at")
        if exp is not None and lease_live(h, now):
            continue
        if exp is None and qa_router._utc(h["state_at"]) > now - _lease_delta():
            continue  # an old-style claim (no lease) still inside the lease window
        since = lease.get("at") or h.get("state_at")
        found = await find_post(doc["ticket_key"], since)
        by = "agent:swarm-lease-expiry"
        match = {"_id": doc["_id"], "handoff.state": "sending", "handoff.state_at": h["state_at"]}
        if found.get("ok") and found.get("ts"):
            to, extra = "sent", {"handoff.sent": {"at": now, "by": {"kind": "agent", "name": "swarm-lease-expiry"},
                                                  "channel": settings.swarm_slack_channel, "by_hand": False,
                                                  "ts": found["ts"], "permalink": found.get("permalink"),
                                                  "note": "found in the DM after the send lease ran out"}}
            detail = f"the post was in the DM ({found['ts']}): marked sent"
        elif found.get("ok"):
            to, extra = "pending_approval", {"handoff.last_send_error": (
                "the send lease ran out and no post was found in the DM; not sent, safe to send again")}
            detail = "no post in the DM: back to pending approval"
        else:
            to, extra = "needs_check", {"handoff.last_send_error": (
                "the send lease ran out and the DM could not be read: check the DM, then mark it sent "
                f"or run it locally ({found.get('error')})")[:300]}
            detail = f"DM unreadable ({found.get('error')}): needs a person"
        res = await db[qa_router.COLLECTION].update_one(match, {
            "$set": {"handoff.state": to, "handoff.state_at": now, "handoff.send_lease": None, **extra},
            "$push": {"handoff.history": {"state": to, "at": now, "by": by}}})
        if res.modified_count == 1:
            out.append({"ticket_key": doc["ticket_key"], "to": to, "detail": detail})
    out += await _settle_expired_fix_briefs(db, find_post=find_post, now=now)
    return out


async def _settle_expired_fix_briefs(db, *, find_post, now) -> list[dict]:
    """`settle_expired_sends` for c5 fix briefs (``swarm_fix_briefs``): a
    ``sending`` brief whose lease ran out is settled from a DM read, never
    re-sent: the post is there -> ``sent`` (the reply tracker follows it);
    no post -> back to ``draft`` (sendable again only by a person's --send);
    the read failed -> ``needs_check``. ``find_post`` gets ``what`` naming
    the brief, so a handoff post for the same ticket is not taken for it."""
    out = []
    by = "agent:swarm-lease-expiry"
    async for row in db[qa_router.FIX_BRIEFS].find({"state": "sending"}):
        lease = row.get("send_lease") or {}
        exp = lease.get("expires_at")
        if exp is not None and lease_live(row, now):
            continue
        if exp is None and qa_router._utc(row["state_at"]) > now - _lease_delta():
            continue
        since = lease.get("at") or row.get("state_at")
        found = await find_post(row["ticket_key"], since, what=f"a Swarm fix brief for case {row.get('case_id')}")
        match = {"_id": row["_id"], "state": "sending", "state_at": row["state_at"]}
        if found.get("ok") and found.get("ts"):
            to, extra = "sent", {"sent": {"at": now, "by": {"kind": "agent", "name": "swarm-lease-expiry"},
                                          "channel": settings.swarm_slack_channel, "ts": found["ts"],
                                          "permalink": found.get("permalink"),
                                          "note": "found in the DM after the send lease ran out"},
                                 "dry_run": False}
            detail = f"fix brief {row.get('case_id')}: the post was in the DM ({found['ts']}): marked sent"
        elif found.get("ok"):
            to, extra = "draft", {"last_send_error": (
                "the send lease ran out and no post was found in the DM; not sent, safe to send again")}
            detail = f"fix brief {row.get('case_id')}: no post in the DM: back to draft"
        else:
            to, extra = "needs_check", {"last_send_error": (
                "the send lease ran out and the DM could not be read: check the DM before anything else "
                f"({found.get('error')})")[:300]}
            detail = f"fix brief {row.get('case_id')}: DM unreadable ({found.get('error')}): needs a person"
        res = await db[qa_router.FIX_BRIEFS].update_one(match, {
            "$set": {"state": to, "state_at": now, "send_lease": None, **extra},
            "$push": {"history": {"state": to, "at": now, "by": by}}})
        if res.modified_count == 1:
            out.append({"ticket_key": row["ticket_key"], "to": to, "detail": detail, "kind": "fix_brief",
                        "brief_id": row["_id"]})
    return out


def _lease_delta():
    from datetime import timedelta

    return timedelta(minutes=settings.swarm_send_lease_minutes)


async def _actor(db) -> dict:
    from ..repositories import case_result_repository

    return await case_result_repository.human_actor(db)


async def _live_plan_id(db, key: str) -> int | None:
    from . import uat_runs

    found = await uat_runs._live_run_plan(db, key)
    return found[1].id if found else None


async def send(db, key: str, *, confirm: bool, sender: SlackSender | None = None) -> dict:
    """Post the handoff to Swarm. Needs ``confirm``; refuses a blocked, stale,
    PII-flagged or already-sent handoff, one while Swarm is busy, and one
    whose fresh build read shows the fix missing or integ on another
    branch's build (``wrong_build``)."""
    if not confirm:
        raise _err(422, "confirm_required", "sending to Swarm needs an explicit confirmation")
    doc = await _route_or_404(db, key)
    h = doc.get("handoff") or {}
    if h.get("state") != "pending_approval":
        raise _err(409, "handoff_state", f"the handoff is {h.get('state') or 'missing'}, not pending approval")
    if await _live_plan_id(db, doc["ticket_key"]) != doc["plan_id"]:
        raise _err(409, "stale_plan", f"plan {doc['plan_id']} is no longer the live plan; recheck first")
    hits = pii_scan(h["json"], h["dm_text"])
    if hits:
        raise _err(409, "pii_found", f"the PII scan found {len(hits)} hit(s); nothing was sent")
    guard_annotations(h)
    busy = await qa_router.swarm_busy(db, except_key=doc["ticket_key"], own_built_at=h.get("built_at"))
    if busy:
        raise _err(409, "swarm_busy", f"Swarm is busy with {busy['ticket_key']} ({busy['state_words']})")
    channel = settings.swarm_slack_channel
    if not channel:
        raise _err(409, "no_channel", "SWARM_SLACK_CHANNEL is not set; post it by hand and mark it sent")
    # n30: read integ's build now, not only when the handoff was built: a
    # feature branch can replace the dev build in between. A read that shows
    # the fix missing or integ on another branch's build refuses; a failed
    # read is "couldn't confirm" and the person's confirmed send goes on
    # (the handoff already tells Swarm what to check).
    from . import swarm_autosend, uat_runs

    fresh = await swarm_autosend._fresh_gate(doc, read_builds=uat_runs.read_ticket_builds)
    if fresh.get("status") in ("wrong_build", "not_deployed"):
        raise _err(409, fresh["status"], f"nothing was sent: {fresh['detail']}")
    actor = await _actor(db)
    # The claim re-checks Swarm's slot under the send lock: the button, auto-send
    # and mark-sent can never both send this handoff, nor two handoffs at once.
    doc = await claim_send(db, doc, owner="button", by=actor.get("email"))
    content = json.dumps(h["json"], indent=2, ensure_ascii=False).encode()
    try:
        result = await (sender or SlackApiSender()).send(channel, h["dm_text"], h["file_name"], content)
    except Exception as e:  # noqa: BLE001 — said, and the handoff stays sendable
        logger.warning("swarm handoff for %s was not sent: %s", key, e)
        await finish_send(db, doc, "pending_approval", by=actor.get("email"),
                          extra={"handoff.last_send_error": f"{type(e).__name__}: {e}"[:300]})
        raise _err(502, "send_failed", f"Slack did not take it: {e}")
    return await finish_send(db, doc, "sent", by=actor.get("email"), extra={
        "handoff.sent": {"at": utcnow(), "by": actor, "channel": channel, "by_hand": False, **result},
        "handoff.last_send_error": None})


async def mark_sent(db, key: str, *, confirm: bool, note: str | None = None) -> dict:
    if not confirm:
        raise _err(422, "confirm_required", "marking the handoff sent needs an explicit confirmation")
    doc = await _route_or_404(db, key)
    h = doc.get("handoff") or {}
    guard_annotations(h)
    if lease_live(h):
        # Another sender (auto-send or the button) is posting it right now:
        # marking it sent by hand now would mean two posts.
        raise _err(409, "send_in_progress", "the handoff is being sent right now; wait for it to finish")
    actor = await _actor(db)
    now = utcnow()
    # Atomic: only a handoff that is still unsent, unconfirmed, or sending with
    # a lease that has run out (a crash) can be marked sent by hand.
    res = await db[qa_router.COLLECTION].update_one(
        {"_id": doc["_id"], "$or": [
            {"handoff.state": {"$in": ["pending_approval", "needs_check"]}},
            {"handoff.state": "sending", "handoff.send_lease.expires_at": {"$not": {"$gt": now}}}]},
        {"$set": {"handoff.state": "sent", "handoff.state_at": now, "handoff.send_lease": None,
                  "handoff.sent": {"at": now, "by": actor, "by_hand": True, "note": (note or "").strip() or None}},
         "$push": {"handoff.history": {"state": "sent", "at": now, "by": actor.get("email")}}})
    if res.modified_count != 1:
        current = ((await db[qa_router.COLLECTION].find_one({"_id": doc["_id"]})) or {}).get("handoff") or {}
        raise _err(409, "handoff_state", f"the handoff is {current.get('state')}; it cannot be marked sent now")
    return await db[qa_router.COLLECTION].find_one({"_id": doc["_id"]})


SWARM_RESULT_STATUSES = ("passed", "failed", "not_run")


async def results_received(db, key: str, *, results: list[dict] | None = None,
                           confirm: bool = False) -> dict:
    """Mark a sent handoff's results received and, when ``results`` is given,
    record Swarm's verdicts as case results (actor ``swarm``, source
    ``swarm_import``) so the Tested by line can say Swarm. Each result is
    ``{case_id, status: passed|failed|not_run, note?}``; a case must be one
    the handoff gave Swarm. Recording needs ``confirm``: the person entering
    them vouches these are Swarm's verdicts, so they tick boxes at once.
    Everything is checked before anything is written."""
    from ..repositories import case_result_repository

    doc = await _route_or_404(db, key)
    if results:
        if not confirm:
            raise _err(422, "confirm_required", "recording Swarm's results needs an explicit confirmation")
        state = (doc.get("handoff") or {}).get("state")
        if state not in ("sent", "results_received"):
            raise _err(409, "handoff_state", f"the handoff is {state}; results come back only after it is sent")
        handed = set((doc.get("cases") or {}).get("swarm") or [])
        key_ = doc.get("progress_key")
        if not key_:
            raise _err(409, "no_progress_key", "this route has no progress key to record results under")
        bad = [r for r in results if not isinstance(r, dict) or r.get("case_id") not in handed
               or r.get("status") not in SWARM_RESULT_STATUSES]
        if bad:
            raise _err(422, "bad_results", "each result needs a case_id the handoff gave Swarm ("
                       + ", ".join(sorted(handed)) + ") and a status of passed, failed or not_run")
        actor, source = await case_result_repository.actor_for_kind(db, "swarm")
        for r in results:
            note = (r.get("note") or "").strip()
            extra: dict[str, Any] = {}
            if note and r["status"] != "not_run":
                extra["evidence"] = [{"kind": "assertion", "text": note[:500]}]
            if r["status"] == "not_run":
                extra["not_run"] = {"code": "swarm_not_run", "detail": note or "Swarm did not run it"}
            await case_result_repository.record(
                db, progress_key=key_, plan_id=doc.get("plan_id"), case_id=r["case_id"],
                status=r["status"], actor=actor, source=source, **extra)
        if state == "results_received":
            return await db[qa_router.COLLECTION].find_one({"_id": doc["_id"]})
    return await _set_state(db, doc, "results_received", expect=("sent",))


async def run_locally(db, key: str) -> dict:
    """Withdraw a handoff not yet sent and queue the local run, so the ticket is
    never left with nobody testing it. A sent handoff stays sent."""
    from . import uat_runs

    doc = await _route_or_404(db, key)
    state = (doc.get("handoff") or {}).get("state")
    if state in ("pending_approval", "blocked", "build_failed", "needs_check"):
        doc = await _set_state(db, doc, "withdrawn", expect=(state,))
    await db[qa_router.COLLECTION].update_one({"_id": doc["_id"]}, {"$set": {
        "local.wanted": True, "local.deferred": False, "local.requested_at": utcnow()}})
    try:
        run = await uat_runs.queue_run(db, ticket_key=doc["ticket_key"], trigger="route",
                                       budget_usd=settings.uat_run_budget_usd)
    except uat_runs.RunRefused as e:
        raise _err(e.status, e.code, e.message)
    if run is not None:
        await db[qa_router.COLLECTION].update_one({"_id": doc["_id"]}, {"$set": {"local.run_id": run.id}})
    return await db[qa_router.COLLECTION].find_one({"_id": doc["_id"]})


async def recheck(db, key: str, *, jira=None) -> dict:
    """Rebuild a handoff not yet sent from a fresh read of the ticket's builds."""
    from .. import deploy_check
    from ..repositories import plan_repository
    from . import uat_runs

    doc = await _route_or_404(db, key)
    state = (doc.get("handoff") or {}).get("state")
    if state not in ("pending_approval", "blocked", "build_failed"):
        raise _err(409, "handoff_state", f"the handoff is {state}; only an unsent one is rebuilt")
    found = await plan_repository.get_plan_with_cases(db, plan_id=doc["plan_id"])
    if found is None:
        raise _err(409, "plan_missing", f"plan {doc['plan_id']} is gone")
    plan = found[0]
    try:
        ticket = await uat_runs.read_ticket_builds(doc["ticket_key"], jira=jira)
    except Exception as e:  # noqa: BLE001
        raise _err(503, "ticket_unreadable", f"{doc['ticket_key']} could not be read: {type(e).__name__}: {e}")
    from . import progress_key as pk

    cases = pk.cases_by_id(plan.body)
    check = deploy_check.evaluate(ticket, "uat")
    built = build({**doc, "summary": ticket.get("summary")}, plan=plan, cases=cases, ticket=ticket, check=check)
    handoff = {**_stored(built, check, utcnow()), "history": (doc.get("handoff") or {}).get("history") or []}
    res = await db[qa_router.COLLECTION].update_one(
        {"_id": doc["_id"], "handoff.state": state}, {"$set": {"handoff": handoff}})
    if res.modified_count != 1:
        raise _err(409, "handoff_state", "the handoff changed while it was rebuilt; reload")
    return await db[qa_router.COLLECTION].find_one({"_id": doc["_id"]})


def view(doc: dict | None, *, live_plan_id: int | None) -> dict:
    """The route and its handoff as the UI reads them."""
    if doc is None:
        return {"route": None}
    h = doc.get("handoff")
    out = {k: doc.get(k) for k in ("ticket_key", "plan_id", "plan_version", "route", "rule", "reason",
                                   "decided_by", "model", "logins", "risky", "load", "local")}
    out["route_label"] = qa_router.ROUTE_LABELS.get(doc.get("route"), doc.get("route"))
    out["cases"] = doc.get("cases")
    out["created_at"] = doc["created_at"].isoformat() if hasattr(doc.get("created_at"), "isoformat") else None
    out["stale"] = live_plan_id is not None and live_plan_id != doc.get("plan_id")
    if h:
        hv = {k: h.get(k) for k in ("state", "blocked_reasons", "pii_hits", "json", "dm_text", "file_name",
                                     "gate", "error", "last_send_error")}
        if reason := annotation_block_reason(h):
            hv["blocked_reasons"] = list(dict.fromkeys([*(hv["blocked_reasons"] or []), reason]))
            if hv["state"] == "pending_approval":
                hv["state"] = "blocked"
            hv["json"] = hv["dm_text"] = None
        for k in ("state_at", "built_at"):
            hv[k] = h[k].isoformat() if hasattr(h.get(k), "isoformat") else h.get(k)
        sent = dict(h.get("sent") or {})
        if hasattr(sent.get("at"), "isoformat"):
            sent["at"] = sent["at"].isoformat()
        hv["sent"] = sent or None
        hv["can_send_by_slack"] = bool(settings.swarm_slack_channel)
        hv["autosend_enabled"] = settings.swarm_autosend_enabled
        hv["send_in_progress"] = lease_live(h)
        hv["followup"] = _jsonable(h.get("followup")) or None
        hv["autosend"] = _jsonable(h.get("autosend")) or None
        out["handoff"] = hv
    else:
        out["handoff"] = None
    return out


def _jsonable(v):
    """Datetimes as ISO strings, all the way down (the follow-up's facts)."""
    if isinstance(v, dict):
        return {k: _jsonable(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_jsonable(x) for x in v]
    return v.isoformat() if hasattr(v, "isoformat") else v
