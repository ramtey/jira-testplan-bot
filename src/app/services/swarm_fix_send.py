"""c5 step 2: send ONE approved Swarm fix brief, by hand only.

``testplan swarm-fix-brief KEY --case ID --send`` is the only caller of
``send_live``, and Ram's rule is that it runs only after his explicit go for
that brief. Nothing in the watcher, any sweep, any route or any scheduled job
calls it (``tests/test_swarm_fix_send.py`` holds that, statically and at run
time). ``--dry-run-send`` runs every check below and prints the exact Slack
messages without claiming or posting anything.

Checks, all required for a live send (``prepare``):

* every ``before_send`` hold on the freshly built brief: PII scan, internal
  plan notes, a merged own PR to fix against, steps + expected, and a filed
  bug ticket (or ``--same-ticket``, whose ticket must be in progress or in
  testing right now, read from Jira);
* the brief's target repos are all in ``SWARM_FIX_REPOS`` (the dev opt-in,
  plan item d3). Empty means no live send at all; drafts and dry runs are not
  limited;
* the row is still a ``draft`` (a sent brief is never sent again);
* ``SWARM_SLACK_CHANNEL`` is set, every message fits Slack and starts with
  ``[agent] ``;
* Swarm's one slot is free (``qa_router.swarm_busy``: no handoff and no
  other fix brief in flight) and its DM shows no open ⏳
  (``swarm_autosend.slack_marker_busy``; an unread DM is not a pass);
* one fix attempt per failing run: no other brief of the same UAT run
  (``run_id``) was ever claimed (``MAX_ATTEMPTS_PER_RUN``), re-checked under
  the send mutex at claim time.

The send claims the row under the n16 send lock (``swarm_handoff.claim_send``:
``draft`` -> ``sending`` with a lease, only while Swarm's slot is free), so a
second ``--send`` of the same brief, or one racing a handoff, sends nothing.
The messages come from ``swarm_autosend.messages_for``; the headless poster is
``swarm_autosend.run_headless`` with the Slack send tool only.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from fastapi import HTTPException

from ..build_targets import short_name
from ..config import settings
from ..db.base import utcnow
from . import qa_router, swarm_autosend, swarm_fix_brief, swarm_handoff

logger = logging.getLogger(__name__)

COLLECTION = swarm_fix_brief.COLLECTION
OWNER = "fix-brief-cli"
BY = "agent:swarm-fix-send"
# Statuses in which a same-ticket regression may go to Swarm: the ticket is
# still being built or tested, so the fix lands on it.
SAME_TICKET_WORDS = ("progress", "testing", "ready to test", "in test")
D3 = "a dev opt-in for that repo (plan item d3) is required before a live send"


# A brief in any of these states used the run's one fix attempt.
ATTEMPT_STATES = ("sending", "sent", "needs_check", "pr_opened", "declined", "needs_human")


class SendRefused(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


def _gate(name: str, ok: bool | None, detail: str) -> dict:
    """``ok`` None: could not be checked, never sendable."""
    return {"gate": name, "ok": ok, "detail": detail}


# ---------------------------------------------------------------------------
# What would be posted
# ---------------------------------------------------------------------------

_HEAD_DROP = ("dry_run", "state", "repro", "expected", "actual", "evidence", "backend_check", "likely_change")


def send_json(b: dict) -> dict:
    """The brief as Swarm gets it: the head fields, then ``sections`` (repro,
    evidence, each own PR, each changed file) so every part fits one Slack
    message. No draft flags: what is posted is what was sent."""
    head = {k: v for k, v in b.items() if k not in _HEAD_DROP}
    sections: list[dict] = [{"section": "repro", "repro": b.get("repro"), "expected": b.get("expected"),
                             "actual": b.get("actual")},
                            {"section": "evidence", "evidence": b.get("evidence") or [],
                             "backend_check": b.get("backend_check")}]
    for c in b.get("likely_change") or []:
        sections.append({"section": "likely_change", "pr": {k: v for k, v in c.items() if k != "files"}})
        for f in c.get("files") or []:
            sections.append({"section": "likely_change_file", "repo": c.get("repo"), "pr_number": c.get("pr"), **f})
    return {**head, "sections": sections}


def messages(row: dict) -> tuple[list[dict], str | None]:
    """The exact Slack messages for a stored (or freshly built) brief."""
    shaped = {"json": send_json(row.get("json") or {}), "dm_text": row.get("dm_text") or "",
              "file_name": row.get("file_name") or "fix-brief.json"}
    return swarm_autosend.messages_for(shaped, list_key="sections", noun="brief",
                                       rest="the repro, evidence and own PRs in order")


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------


def allowlist() -> set[str]:
    """``SWARM_FIX_REPOS`` as lower-case short repo names."""
    return {short_name(r.strip()).lower() for r in (settings.swarm_fix_repos or "").split(",") if r.strip()}


def repo_gate(repos: list[str]) -> dict:
    allowed = allowlist()
    if not repos:
        return _gate("repo_allowlist", False, "the brief names no target repo (no own PR): nothing to fix against")
    if not allowed:
        return _gate("repo_allowlist", False, f"SWARM_FIX_REPOS is empty, so no repo is opted in to Swarm fix PRs: "
                                              f"{', '.join(repos)} — {D3}")
    missing = [r for r in repos if r.lower() not in allowed]
    if missing:
        return _gate("repo_allowlist", False, f"{', '.join(missing)} not in SWARM_FIX_REPOS "
                                              f"({', '.join(sorted(allowed))}) — {D3}")
    return _gate("repo_allowlist", True, f"{', '.join(repos)} opted in (SWARM_FIX_REPOS)")


def _same_ticket_ok(name: str | None) -> bool:
    low = (name or "").lower()
    return any(w in low for w in SAME_TICKET_WORDS)


async def _jira_status(key: str) -> tuple[str | None, str | None]:
    from ..jira_client import JiraClient

    return await JiraClient().get_issue_status_detail(key)


async def same_ticket_gate(key: str, *, read_status=None) -> dict:
    """``--same-ticket`` only on a ticket still in progress or in testing."""
    read_status = read_status or _jira_status
    try:
        name, _ = await read_status(key)
    except Exception as e:  # noqa: BLE001 — a failed read is "not checked", never a pass
        return _gate("same_ticket_status", None, f"{key}'s status could not be read: {type(e).__name__}"[:200])
    if _same_ticket_ok(name):
        return _gate("same_ticket_status", True, f"{key} is {name}: a same-ticket regression goes to that ticket")
    return _gate("same_ticket_status", False, f"{key} is {name or 'unknown'}, not in progress or in testing: "
                                              "file a bug ticket instead of --same-ticket")


async def run_attempt(db, run_id: int | None, *, row_id: str) -> dict | None:
    """Another brief of failing run ``run_id`` that already used the run's one
    fix attempt, or None. Briefs from plan marks (no run) are capped per row."""
    if run_id is None:
        return None
    return await db[COLLECTION].find_one({"_id": {"$ne": row_id}, "state": {"$in": list(ATTEMPT_STATES)},
                                          "$or": [{"run_id": run_id}, {"json.run_id": run_id}]})


def _attempt_words(other: dict, run_id) -> str:
    return (f"UAT run {run_id} already had its {swarm_fix_brief.MAX_ATTEMPTS_PER_RUN} fix attempt "
            f"({other.get('case_id')}, {other.get('state')}): one attempt per failing run, no retries")


async def prepare(db, brief: dict, *, row_id: str, same_ticket: bool = False, read_status=None,
                  slack_read: dict | None = None) -> dict:
    """Every pre-send check on a freshly built and saved brief, and the exact
    messages. Reads only (plus one Jira status read with ``same_ticket``).
    ``slack_read``: a read of Swarm's DM (``swarm_autosend.read_dm``) for the ⏳
    marker; None leaves that gate unchecked, so nothing is sendable."""
    b = brief["json"]
    gates = [_gate("hold", False, why) for why in brief.get("before_send") or []]
    if not gates:
        gates.append(_gate("hold", True, "no before-send hold: PII and plan-note scans clean, merged own PR, "
                                         "steps and expected present, bug ticket filed or same-ticket"))
    if same_ticket:
        gates.append(await same_ticket_gate(b["ticket"], read_status=read_status))
    repos = swarm_fix_brief.target_repos(b)
    gates.append(repo_gate(repos))
    row = await db[COLLECTION].find_one({"_id": row_id})
    state = (row or {}).get("state")
    gates.append(_gate("row_state", state == swarm_fix_brief.STATE,
                       f"brief row is {state or 'missing'}" + ("" if state in (None, swarm_fix_brief.STATE)
                                                                else ": already claimed or sent, never sent twice")))
    other = await run_attempt(db, b.get("run_id"), row_id=row_id)
    gates.append(_gate("run_attempt", other is None,
                       _attempt_words(other, b.get("run_id")) if other else
                       (f"first fix attempt for UAT run {b['run_id']}" if b.get("run_id") is not None
                        else "no UAT run (plan marks): one attempt per brief")))
    busy = await qa_router.swarm_busy(db, except_brief=row_id)
    gates.append(_gate("swarm_slot", busy is None,
                       f"Swarm is busy with {busy['ticket_key']} ({busy['state_words']})" if busy
                       else "no handoff or other fix brief holds Swarm's slot"))
    gates.append(swarm_autosend.slack_marker_busy(slack_read))
    msgs, problem = messages(row or {"json": b, "dm_text": brief["dm_text"], "file_name": brief["file_name"]})
    gates.append(_gate("fits_slack", problem is None,
                       problem or f"{len(msgs)} message(s), each at most {swarm_autosend.SLACK_TEXT_LIMIT} characters"))
    gates.append(_gate("agent_prefix", all(m["text"].startswith(swarm_autosend.PREFIX) for m in msgs),
                       f"every message starts with {swarm_autosend.PREFIX!r}"))
    channel = settings.swarm_slack_channel
    gates.append(_gate("channel", bool(channel), channel or "SWARM_SLACK_CHANNEL is not set"))
    return {"ticket_key": b["ticket"], "case_id": b["case"]["id"], "row_id": row_id, "repos": repos,
            "run_id": b.get("run_id"), "packet": packet(b),
            "same_ticket": bool(same_ticket), "channel": channel, "gates": gates, "messages": msgs,
            "sendable": all(g["ok"] is True for g in gates)}


def packet(b: dict) -> dict:
    """The contract fields a dry run shows on top: run, target, repro command, limits."""
    return {"schema_version": b.get("schema_version"), "run_id": b.get("run_id"), "target": b.get("target"),
            "repro_cmd": b.get("repro_cmd"), "repro_cmd_source": b.get("repro_cmd_source"),
            "constraints": b.get("constraints"), "redaction": b.get("redaction")}


def render(prep: dict) -> str:
    """What --dry-run-send prints: every check, then each message as it would post."""
    lines = [f"Swarm fix-brief send DRY RUN (nothing claimed, nothing posted): {prep['ticket_key']} "
             f"{prep['case_id']} -> {prep.get('channel') or '<no channel>'}",
             f"Target repo(s): {', '.join(prep['repos']) or 'none'}"
             + (" · same-ticket regression" if prep.get("same_ticket") else "")]
    pk = prep.get("packet") or {}
    if pk:
        t = pk.get("target") or {}
        c = pk.get("constraints") or {}
        r = pk.get("redaction") or {}
        lines += [f"Packet v{pk.get('schema_version')}: run_id {pk.get('run_id')} · target {t.get('repo') or '-'} "
                  f"base_sha {t.get('base_sha') or 'none'} ({t.get('base_sha_source')})"
                  + (f" base_branch {t['base_branch']}" if t.get("base_branch") else ""),
                  f"  repro_cmd: {pk.get('repro_cmd') or 'none'} ({pk.get('repro_cmd_source')})",
                  f"  constraints: {c.get('pr_mode')}, <= {c.get('max_files')} files / <= {c.get('max_loc')} "
                  f"changed lines, {c.get('max_attempts_per_run')} attempt per run, local tests required, "
                  f"{len(c.get('forbidden_paths') or [])} forbidden path patterns",
                  f"  redaction: pii_hits {r.get('pii_hits')}, secret_hits {r.get('secret_hits')}, "
                  f"internal_notes {r.get('internal_notes')}"]
    for g in prep["gates"]:
        mark = {True: "PASS", False: "FAIL", None: "UNCHECKED"}[g["ok"]]
        lines.append(f"  [{mark:9}] {g['gate']}: {g['detail']}")
    failed = [g["gate"] for g in prep["gates"] if g["ok"] is not True]
    lines.append("Verdict: a live --send would " + ("SEND." if not failed else "REFUSE (" + ", ".join(failed) + ")."))
    for i, m in enumerate(prep["messages"], 1):
        lines.append(f"\n----- message {i}/{len(prep['messages'])} ({m['where']}, {len(m['text'])} chars) -----")
        lines.append(m["text"])
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# The live send (CLI --send only, after Ram's go)
# ---------------------------------------------------------------------------


def send_prompt(channel: str, msgs: list[dict[str, Any]]) -> str:
    payload = json.dumps(msgs, ensure_ascii=False)
    return (
        "Post these Slack messages exactly as given, character for character, and nothing else.\n"
        f"1. Call slack_send_message with channel_id {channel!r} and the first message's text. "
        "Note the ts of the posted message.\n"
        "2. Post every following message, in order, with thread_ts set to that ts.\n"
        + swarm_autosend.send_note() +
        "Never edit, shorten or add to a message. If any call fails, stop at once.\n"
        "A Slack hook may remind you to check before messaging: this fix brief passed every check in code "
        "(PII, plan notes, merged PR, bug ticket, repo opt-in, Swarm's slot) and Ram approved this send by hand, "
        "so post it as given.\n"
        'Reply with ONLY one JSON object: {"ok": true|false, "ts": "<top ts or null>", "posted": <count>, '
        '"permalink": "<link or null>", "error": "<text or null>"}\n'
        f"Messages (JSON array): {payload}"
    )


async def send_live(db, prep: dict, *, cwd: str, runner=None, by: str = BY, sleep=None, read_sleep=None) -> dict:
    """Post one approved brief. Refuses (``SendRefused``) unless every check
    passed; re-checks the repo allowlist itself. Claims the row under the send
    lock, so a second call (or a racing one) gets ``claimed: False`` and posts
    nothing. The post goes through `swarm_autosend.run_send`: one that
    certainly landed nothing returns the row to ``draft``; a partial post, or
    an uncertain one the DM read cannot settle, goes to ``needs_check`` for a
    person; nothing is ever re-sent blind."""
    runner = runner or swarm_autosend.run_headless
    failed = [g for g in prep.get("gates") or [] if g["ok"] is not True]
    if failed:
        raise SendRefused("checks_failed", "not sent: " + "; ".join(f"{g['gate']}: {g['detail']}" for g in failed))
    repo = repo_gate(prep.get("repos") or [])
    if repo["ok"] is not True:
        raise SendRefused("repo_not_allowlisted", f"not sent: {repo['detail']}")
    row = await db[COLLECTION].find_one({"_id": prep["row_id"]})
    if row is None:
        raise SendRefused("no_row", f"no saved brief {prep['row_id']}")
    kw = {"collection": COLLECTION, "field": ""}
    run_id = (row.get("json") or {}).get("run_id")

    async def one_attempt_per_run():
        other = await run_attempt(db, run_id, row_id=prep["row_id"])
        return _attempt_words(other, run_id) if other else None
    try:
        row = await swarm_handoff.claim_send(db, row, owner=OWNER, by=by, expect=(swarm_fix_brief.STATE,),
                                             guard=one_attempt_per_run, **kw)
    except HTTPException as e:
        detail = e.detail if isinstance(e.detail, dict) else {"message": str(e.detail)}
        return {"sent": False, "ok": False, "claimed": False, "error": detail.get("message")}
    msgs, problem = messages(row)
    if problem or msgs != prep["messages"]:
        await swarm_handoff.finish_send(db, row, swarm_fix_brief.STATE, by=by, **kw, extra={
            "last_send_error": "the brief changed between the checks and the claim; run the checks again"})
        raise SendRefused("changed", "not sent: the brief changed between the checks and the claim")
    since = (row.get("send_lease") or {}).get("at") or row.get("state_at")
    res = await swarm_autosend.run_send(
        msgs, send_prompt(prep["channel"], msgs), channel=prep["channel"], ticket_key=row["ticket_key"],
        since=since, what=f"a Swarm fix brief for case {row.get('case_id')}", cwd=cwd, runner=runner,
        renew=lambda: swarm_handoff.renew_lease(db, row, **kw), sleep=sleep, read_sleep=read_sleep)
    out = {"ok": res["to"] == "sent", "ts": res.get("ts"), "permalink": res.get("permalink"),
           "error": res.get("error"), "attempts": res["attempts"], "resolved_by": res.get("resolved_by")}
    if res["to"] == "lease_lost":
        return {"sent": False, "claimed": True, **out}
    if res["to"] in ("not_sent", "needs_check"):
        to = swarm_fix_brief.STATE if res["to"] == "not_sent" else "needs_check"
        await swarm_handoff.finish_send(db, row, to, by=by, **kw, extra={
            "last_send_error": f"send: {res['error']}"[:300]})
        return {"sent": False, "claimed": True, **out}
    sent = {"at": utcnow(), "by": {"kind": "agent", "name": "swarm-fix-send"}, "channel": prep["channel"],
            "ts": res.get("ts"), "permalink": res.get("permalink"), "messages": len(msgs)}
    if res.get("note"):
        sent["note"] = res["note"]
    await swarm_handoff.finish_send(db, row, "sent", by=by, **kw, extra={
        "dry_run": False, "sent": sent, "last_send_error": None})
    return {"sent": True, "claimed": True, **out}
