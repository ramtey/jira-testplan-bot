"""Auto-send of a stored Swarm handoff (goal n16), step 1: gates and the message.

A headless agent (``claude -p`` with the Slack connector) will post the stored
handoff into Ram's Swarm DM. This module decides whether it may and prepares
exactly what it would post; ``scripts/swarm_autosend.py`` drives it. Nothing
here sends: the real send is behind ``SWARM_AUTOSEND_ENABLED`` (off).

Gates, all required:

* the handoff is ``pending_approval`` on the live plan, with clean PII and
  annotation scans (the same refusals as the Send button);
* the deploy check passes: the stored gate is ``confirmed`` and a fresh read
  of the ticket's builds still confirms it;
* at most ``SWARM_MAX_CASES`` (10) cases;
* Swarm is not busy: no other handoff holds its slot (``qa_router.slot_windows``,
  the router's rule), and the
  DM's newest message carries no ⏳ without a ✅ (Swarm reacts ⏳ when it picks a
  run up and ✅ when it is done), nor does Swarm's newest message say ⏳.

Every message starts with ``[agent] `` (Ram's rule for agent-sent Slack).
The connector posts at most 5000 characters per message, and a handoff's JSON
is ~10k, so the JSON goes into the thread as parts: each part is a whole JSON
object, the first with everything but the cases, then the cases in order.
"""

from __future__ import annotations

import json
from typing import Any

from ..config import settings
from . import qa_router, swarm_handoff

PREFIX = "[agent] "
SLACK_TEXT_LIMIT = 5000
BUSY_REACTIONS = frozenset({"hourglass_flowing_sand", "hourglass"})
DONE_REACTIONS = frozenset({"white_check_mark", "heavy_check_mark", "ballot_box_with_check"})
BUSY_TEXT = ("⏳", ":hourglass_flowing_sand:", ":hourglass:")


def _gate(name: str, ok: bool | None, detail: str) -> dict:
    """``ok`` None means the gate could not be checked: never sendable."""
    return {"gate": name, "ok": ok, "detail": detail}


# ---------------------------------------------------------------------------
# The message
# ---------------------------------------------------------------------------


def _part_text(file_name: str, i: int, n: int, obj: dict) -> str:
    body = json.dumps(obj, ensure_ascii=False, indent=1)
    return f"{PREFIX}{file_name} part {i}/{n}\n```json\n{body}\n```"


def _json_parts(handoff_json: dict, file_name: str) -> list[dict]:
    """The handoff JSON as objects that each fit one message once wrapped."""
    head = {k: v for k, v in handoff_json.items() if k != "cases"}
    cases = list(handoff_json.get("cases") or [])
    parts: list[dict] = [{**head, "cases": "in the parts that follow, in order"}] if cases else [head]
    chunk: list[dict] = []
    for case in cases:
        trial = chunk + [case]
        # n is at most 2 digits here; 99/99 sizes the label conservatively.
        if chunk and len(_part_text(file_name, 99, 99, {"ticket": head.get("ticket"), "cases": trial})) > SLACK_TEXT_LIMIT:
            parts.append({"ticket": head.get("ticket"), "cases": chunk})
            chunk = [case]
        else:
            chunk = trial
    if chunk:
        parts.append({"ticket": head.get("ticket"), "cases": chunk})
    return parts


def messages_for(handoff: dict) -> tuple[list[dict], str | None]:
    """``(messages, problem)``. Messages are ``{"where": "top"|"thread", "text"}``
    in posting order; ``problem`` says why they cannot be posted as they are."""
    js, file_name = handoff.get("json") or {}, handoff.get("file_name") or "handoff.json"
    parts = _json_parts(js, file_name)
    n = len(parts)
    top = handoff.get("dm_text") or ""
    attached = f"The full case list is in the attached {file_name}."
    instead = (f"The full case list is in this thread as JSON ({n} part{'s' if n != 1 else ''}: the first "
               f"has the setup and what to send back, the rest the cases in order).")
    top = top.replace(attached, instead) if attached in top else f"{top}\n{instead}"
    messages = [{"where": "top", "text": PREFIX + top}]
    messages += [{"where": "thread", "text": _part_text(file_name, i, n, p)} for i, p in enumerate(parts, 1)]
    too_long = [i for i, m in enumerate(messages) if len(m["text"]) > SLACK_TEXT_LIMIT]
    problem = None
    if too_long:
        problem = (f"{len(too_long)} message(s) exceed Slack's {SLACK_TEXT_LIMIT} characters (a single case "
                   "is too long to post inline); send it by hand with the JSON attached")
    return messages, problem


# ---------------------------------------------------------------------------
# Swarm's busy marker
# ---------------------------------------------------------------------------


def slack_marker_busy(read: dict | None) -> dict:
    """The Swarm-marker gate from a read of the DM's newest messages.

    ``read`` is ``{"ok", "self_user_id", "messages": [{"ts", "user_id",
    "reactions": [names], "has_hourglass_text"}]}``, newest first, as the
    headless read returns it. A read that failed or is missing is not a pass.
    """
    if not read or not read.get("ok"):
        why = (read or {}).get("error") or "the DM was not read"
        return _gate("swarm_marker", None, f"Swarm's DM could not be checked: {why}")
    msgs = read.get("messages") or []
    if not msgs:
        return _gate("swarm_marker", True, "the DM has no messages")
    newest = msgs[0]
    reactions = set(newest.get("reactions") or [])
    if reactions & BUSY_REACTIONS and not reactions & DONE_REACTIONS:
        return _gate("swarm_marker", False, f"the newest DM message ({newest.get('ts')}) has ⏳ and no ✅: "
                                            "Swarm is still on it")
    me = read.get("self_user_id")
    theirs = next((m for m in msgs if me and m.get("user_id") and m.get("user_id") != me), None)
    if theirs and theirs.get("has_hourglass_text"):
        return _gate("swarm_marker", False, f"Swarm's newest message ({theirs.get('ts')}) says ⏳")
    return _gate("swarm_marker", True, f"no open ⏳ on the newest DM message ({newest.get('ts')})")


# ---------------------------------------------------------------------------
# Gates
# ---------------------------------------------------------------------------


async def _fresh_gate(doc: dict, *, read_builds) -> dict:
    """The deploy-check gate re-read now for the repos the handed-off cases use."""
    from .. import deploy_check

    try:
        ticket = await read_builds(doc["ticket_key"])
    except Exception as e:  # noqa: BLE001 — a failed read is "not checked", never a pass
        return _gate("deploy_check_fresh", None, f"the ticket's builds could not be read: {type(e).__name__}: {e}"[:300])
    check = deploy_check.evaluate(ticket, "uat")
    placement = doc.get("placement") or {}
    repos = sorted({r for cid in (doc.get("cases") or {}).get("swarm") or []
                    for r in (placement.get(cid) or {}).get("repos") or []})
    gate = swarm_handoff.build_gate(check, ticket, repos)
    if gate["status"] == "confirmed":
        return _gate("deploy_check_fresh", True, gate["dm"])
    return _gate("deploy_check_fresh", False, f"a fresh deploy check says {gate['status']}: {gate['text']}")


async def prepare(db, key: str, *, slack_read: dict | None, read_builds=None) -> dict:
    """Every gate and the exact messages for ``key``'s stored handoff. Reads only."""
    from . import uat_runs

    read_builds = read_builds or uat_runs.read_ticket_builds
    doc = await qa_router.latest_for_ticket(db, key)
    if doc is None:
        return {"ticket_key": key.upper(), "sendable": False, "messages": [],
                "gates": [_gate("handoff", False, f"{key.upper()} has not been routed")]}
    h = doc.get("handoff") or {}
    gates = [_gate("handoff", h.get("state") == "pending_approval",
                   f"handoff is {h.get('state') or 'missing'}"
                   + (": " + "; ".join(h.get("blocked_reasons") or []) if h.get("blocked_reasons") else ""))]
    live = await swarm_handoff._live_plan_id(db, doc["ticket_key"])
    gates.append(_gate("live_plan", live == doc.get("plan_id"),
                       f"handoff plan {doc.get('plan_id')}, live plan {live}"))
    js, dm = h.get("json") or {}, h.get("dm_text") or ""
    hits = swarm_handoff.pii_scan(js, dm)
    notes = swarm_handoff.annotation_block_reason(h)
    gates.append(_gate("scans", not hits and not notes,
                       "PII and annotation scans clean" if not hits and not notes
                       else "; ".join(filter(None, [f"{len(hits)} PII hit(s)" if hits else None, notes]))))
    stored = (h.get("gate") or {}).get("status")
    gates.append(_gate("deploy_check", stored == "confirmed", f"stored build gate: {stored}"))
    gates.append(await _fresh_gate(doc, read_builds=read_builds) if stored == "confirmed"
                 else _gate("deploy_check_fresh", False, "not read: the stored gate is not confirmed"))
    n = len(js.get("cases") or [])
    limit = settings.swarm_max_cases
    gates.append(_gate("case_limit", 0 < n <= limit, f"{n} case(s), limit {limit}"))
    busy = await qa_router.swarm_busy(db, except_key=doc["ticket_key"],
                                      own_built_at=h.get("built_at") if h.get("state") == "pending_approval" else None)
    gates.append(_gate("swarm_slot", busy is None,
                       f"Swarm is busy with {busy['ticket_key']} ({busy['state_words']})" if busy
                       else "no other handoff holds Swarm's slot"))
    gates.append(slack_marker_busy(slack_read))
    messages, problem = messages_for(h) if js else ([], "no handoff JSON")
    gates.append(_gate("fits_slack", problem is None,
                       problem or f"{len(messages)} message(s), each at most {SLACK_TEXT_LIMIT} characters"))
    channel = settings.swarm_slack_channel
    gates.append(_gate("channel", bool(channel), channel or "SWARM_SLACK_CHANNEL is not set"))
    return {"ticket_key": doc["ticket_key"], "plan_id": doc.get("plan_id"), "channel": channel,
            "sendable": all(g["ok"] is True for g in gates), "gates": gates, "messages": messages,
            "send_enabled": settings.swarm_autosend_enabled}


def render(prep: dict) -> str:
    """What a dry run prints: each gate, then every message exactly as it would post."""
    lines = [f"Swarm auto-send dry run: {prep['ticket_key']} (plan {prep.get('plan_id')}) -> "
             f"{prep.get('channel') or '<no channel>'}"]
    for g in prep["gates"]:
        mark = {True: "PASS", False: "FAIL", None: "UNCHECKED"}[g["ok"]]
        lines.append(f"  [{mark:9}] {g['gate']}: {g['detail']}")
    verdict = "would send" if prep["sendable"] else "would NOT send"
    flag = "on" if prep.get("send_enabled") else "off (SWARM_AUTOSEND_ENABLED)"
    lines.append(f"Verdict: {verdict}. Real send flag: {flag}.")
    for i, m in enumerate(prep["messages"], 1):
        lines.append(f"\n----- message {i}/{len(prep['messages'])} ({m['where']}, {len(m['text'])} chars) -----")
        lines.append(m["text"])
    return "\n".join(lines)


def send_prompt(channel: str, messages: list[dict[str, Any]]) -> str:
    """The headless agent's instructions for the real send (flag-gated)."""
    payload = json.dumps(messages, ensure_ascii=False)
    return (
        "Post these Slack messages exactly as given, character for character, and nothing else.\n"
        f"1. Call mcp__claude_ai_Slack__slack_send_message with channel_id {channel!r} and the first "
        "message's text. Note the ts of the posted message.\n"
        "2. Post every following message, in order, with thread_ts set to that ts.\n"
        "Never edit, shorten or add to a message. If any call fails, stop at once.\n"
        'Reply with ONLY one JSON object: {"ok": true|false, "ts": "<top ts or null>", "posted": <count>, '
        '"permalink": "<link or null>", "error": "<text or null>"}\n'
        f"Messages (JSON array): {payload}"
    )


# ---------------------------------------------------------------------------
# Headless Slack (claude -p with the Slack connector)
# ---------------------------------------------------------------------------

READ_TOOL = "mcp__claude_ai_Slack__slack_read_channel"
SEND_TOOL = "mcp__claude_ai_Slack__slack_send_message"
# Denied outright on the read, so a confused model cannot write even by mistake.
WRITE_TOOLS = ("mcp__claude_ai_Slack__slack_send_message", "mcp__claude_ai_Slack__slack_send_message_draft",
               "mcp__claude_ai_Slack__slack_add_reaction", "mcp__claude_ai_Slack__slack_schedule_message",
               "mcp__claude_ai_Slack__slack_create_canvas", "mcp__claude_ai_Slack__slack_update_canvas")
HEADLESS_MODEL = "claude-haiku-5-5"


def read_prompt(channel: str, limit: int = 10) -> str:
    return (
        f"Call {READ_TOOL} once with channel_id {channel!r}, limit {limit}, response_format \"detailed\". "
        "Do not call any other tool and never send, react or write anything. Reply with ONLY one JSON "
        'object, no prose and no code fence: {"ok": true|false, "error": string|null, "self_user_id": '
        '"<the logged-in user id the Slack tools describe, or null>", "messages": [{"ts": string, '
        '"user_id": string, "user_name": string, "reactions": [emoji names], "has_hourglass_text": '
        "boolean}]} newest first. Do not include message text."
    )


def _claude_cmd(prompt: str, allowed: str, denied: tuple[str, ...] = ()) -> list[str]:
    cmd = ["claude", "-p", prompt, "--model", HEADLESS_MODEL, "--permission-mode", "dontAsk",
           "--allowedTools", allowed, "--output-format", "json"]
    if denied:
        cmd += ["--disallowedTools", ",".join(denied)]
    return cmd


def _result_json(stdout: str) -> dict:
    """The agent's JSON answer from ``claude -p --output-format json`` output."""
    outer = json.loads(stdout)
    if outer.get("is_error"):
        return {"ok": False, "error": f"claude -p failed: {outer.get('subtype')}: {str(outer.get('result'))[:200]}"}
    text = (outer.get("result") or "").strip()
    if text.startswith("```"):
        text = text.strip("`").removeprefix("json").strip()
    inner = json.loads(text)
    inner["_cost_usd"] = outer.get("total_cost_usd")
    inner["_permission_denials"] = outer.get("permission_denials") or []
    return inner


def run_headless(cmd: list[str], *, cwd: str, timeout: int = 300) -> dict:
    """Run one ``claude -p`` call; never raises: a failure is ``{"ok": False}``."""
    import subprocess

    try:
        with open("/dev/null") as devnull:  # without it claude -p waits on stdin
            proc = subprocess.run(cmd, cwd=cwd, stdin=devnull, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"[:300]}
    if proc.returncode != 0:
        return {"ok": False, "error": f"claude -p exited {proc.returncode}: {proc.stderr[-300:]}"}
    try:
        return _result_json(proc.stdout)
    except (ValueError, TypeError, AttributeError) as e:
        return {"ok": False, "error": f"unreadable answer ({type(e).__name__}): {proc.stdout[-200:]}"}


def read_dm(channel: str, *, cwd: str, runner=run_headless) -> dict:
    """Swarm's DM, newest messages first, through the headless connector. Read-only."""
    return runner(_claude_cmd(read_prompt(channel), READ_TOOL, WRITE_TOOLS), cwd=cwd)


async def send(db, prep: dict, *, cwd: str, runner=run_headless) -> dict:
    """The real send. Refuses unless the flag is on and every gate passed.

    Holds Swarm's slot first (``pending_approval`` -> ``sending``), so two runs
    can never both post; a failed post returns the handoff to pending.
    """
    if not settings.swarm_autosend_enabled:
        raise RuntimeError("SWARM_AUTOSEND_ENABLED is off: dry run only")
    if not prep.get("sendable"):
        failed = [g["gate"] for g in prep.get("gates") or [] if g["ok"] is not True]
        raise RuntimeError("gates did not pass: " + ", ".join(failed))
    doc = await qa_router.latest_for_ticket(db, prep["ticket_key"])
    by = "agent:swarm-autosend"
    doc = await swarm_handoff._set_state(db, doc, "sending", expect=("pending_approval",), by=by)
    out = runner(_claude_cmd(send_prompt(prep["channel"], prep["messages"]), SEND_TOOL), cwd=cwd, timeout=600)
    if not out.get("ok") or out.get("posted") != len(prep["messages"]):
        # A partial post is said, not retried: a person checks the DM first.
        state = "pending_approval" if not out.get("posted") else "sending"
        if state == "pending_approval":
            await swarm_handoff._set_state(db, doc, state, expect=("sending",), by=by, extra={
                "handoff.last_send_error": f"auto-send: {out.get('error')}"[:300]})
        return {"sent": False, **out}
    from ..db.base import utcnow

    await swarm_handoff._set_state(db, doc, "sent", expect=("sending",), by=by, extra={
        "handoff.sent": {"at": utcnow(), "by": {"kind": "agent", "name": "swarm-autosend"},
                         "channel": prep["channel"], "by_hand": False, "ts": out.get("ts"),
                         "permalink": out.get("permalink")},
        "handoff.last_send_error": None})
    return {"sent": True, **out}
