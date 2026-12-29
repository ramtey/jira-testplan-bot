"""Auto-send of a stored Swarm handoff (goal n16): gates, the message, the send.

A headless agent (``claude -p`` with the Slack connector) posts the stored
handoff into Ram's Swarm DM. This module decides whether it may and prepares
exactly what it would post; the watcher sweep (``swarm_followup.sweep``) and
``scripts/swarm_autosend.py`` drive it. The real send is behind
``SWARM_AUTOSEND_ENABLED`` and claims the handoff under the send lock
(``swarm_handoff.claim_send``), so it never races the Send button.

Gates, all required:

* the handoff is ``pending_approval`` on the live plan, with clean PII and
  annotation scans (the same refusals as the Send button);
* the deploy check passes: the stored gate is ``confirmed`` and a fresh read
  of the ticket's builds still confirms it (a fresh read that finds integ on
  another branch's build, n30, holds it as ``wrong_build``);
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

import asyncio
import json
import os
import re
from typing import Any

from fastapi import HTTPException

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


def _json_parts(handoff_json: dict, file_name: str, list_key: str = "cases") -> list[dict]:
    """The handoff JSON as objects that each fit one message once wrapped."""
    head = {k: v for k, v in handoff_json.items() if k != list_key}
    cases = list(handoff_json.get(list_key) or [])
    parts: list[dict] = [{**head, list_key: "in the parts that follow, in order"}] if cases else [head]
    chunk: list[dict] = []
    for case in cases:
        trial = chunk + [case]
        # n is at most 2 digits here; 99/99 sizes the label conservatively.
        if chunk and len(_part_text(file_name, 99, 99, {"ticket": head.get("ticket"), list_key: trial})) > SLACK_TEXT_LIMIT:
            parts.append({"ticket": head.get("ticket"), list_key: chunk})
            chunk = [case]
        else:
            chunk = trial
    if chunk:
        parts.append({"ticket": head.get("ticket"), list_key: chunk})
    return parts


def messages_for(handoff: dict, *, list_key: str = "cases", noun: str = "case list",
                 rest: str = "the cases in order") -> tuple[list[dict], str | None]:
    """``(messages, problem)``. Messages are ``{"where": "top"|"thread", "text"}``
    in posting order; ``problem`` says why they cannot be posted as they are.

    ``list_key`` / ``noun`` / ``rest`` let another record with the same shape
    (a c5 fix brief: ``sections``) be split the same way."""
    js, file_name = handoff.get("json") or {}, handoff.get("file_name") or "handoff.json"
    parts = _json_parts(js, file_name, list_key)
    n = len(parts)
    top = handoff.get("dm_text") or ""
    attached = f"The full {noun} is in the attached {file_name}."
    instead = (f"The full {noun} is in this thread as JSON ({n} part{'s' if n != 1 else ''}: the first "
               f"has the setup and what to send back, the rest {rest}).")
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
    # Without our own user id (a connector that does not name it) the newest
    # message stands in for Swarm's: a ⏳ in it reads busy, never skipped.
    theirs = (next((m for m in msgs if m.get("user_id") and m.get("user_id") != me), None) if me
              else newest)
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
        return {**_gate("deploy_check_fresh", True, gate["dm"]), "status": gate["status"]}
    return {**_gate("deploy_check_fresh", False, f"a fresh deploy check says {gate['status']}: {gate['text']}"),
            "status": gate["status"], "wrong_build": gate.get("wrong_build") or []}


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
        f"1. Call slack_send_message with channel_id {channel!r} and the first "
        "message's text. Note the ts of the posted message.\n"
        "2. Post every following message, in order, with thread_ts set to that ts.\n"
        + send_note() +
        "Never edit, shorten or add to a message. If any call fails, stop at once.\n"
        "A Slack hook may remind you to check before asking a person or Swarm: this handoff passed every gate "
        "in code (deploy check, Swarm's slot, the DM read) and Ram approved auto-send, so post it as given.\n"
        'Reply with ONLY one JSON object: {"ok": true|false, "ts": "<top ts or null>", "posted": <count>, '
        '"permalink": "<link or null>", "error": "<text or null>"}\n'
        f"Messages (JSON array): {payload}"
    )


# ---------------------------------------------------------------------------
# Headless Slack (claude -p with the Slack connector)
# ---------------------------------------------------------------------------

READ_TOOL = "mcp__claude_ai_Slack__slack_read_channel"
SEND_SUFFIX = "slack_send_message"
SEND_TOOL = "mcp__claude_ai_Slack__" + SEND_SUFFIX
# The same Slack workspace is reachable through two connectors: the claude.ai
# Slack connector and the engineering plugin's Slack server. Either may still
# be connecting when a headless run starts (both were seen alone on
# 2026-12-28), and a model told to call one that has not loaded yet reached
# for the other, which dontAsk then denied, so every DM read came back
# UNCHECKED. A read therefore allows the same READ tool on both connectors.
SLACK_SERVERS = ("mcp__claude_ai_Slack__", "mcp__plugin_engineering_slack__")
# Every Slack tool that writes, posts, reacts, uploads or creates something.
# Denied outright on every read, on both connectors, so a confused model
# cannot write even by mistake.
SLACK_WRITE_SUFFIXES = (
    "slack_send_message", "slack_send_message_draft", "slack_schedule_message", "slack_add_reaction",
    "slack_create_canvas", "slack_update_canvas", "slack_create_conversation", "slack_create_list",
    "slack_update_list", "slack_add_list_record", "slack_update_list_record", "slack_add_list_comment",
    "slack_update_list_comment", "slack_get_file_upload_url", "slack_complete_file_upload",
)
WRITE_TOOLS = tuple(server + suffix for server in SLACK_SERVERS for suffix in SLACK_WRITE_SUFFIXES) + (
    # Not writes, but never needed: a read once wandered into `gh search` (denied by dontAsk).
    "Bash", "WebFetch", "WebSearch", "Agent")
# A delay before the one retry of a read the connector was not ready for.
READ_RETRY_DELAY_S = 20

# A SEND races the same way as a read (2026-12-29): it allows slack_send_message
# on both connectors and nothing else, and denies every other Slack write on
# both, plus the general tools.
SEND_TOOLS = tuple(server + SEND_SUFFIX for server in SLACK_SERVERS)
SEND_DENIED = tuple(t for t in WRITE_TOOLS if t not in SEND_TOOLS)
# The one retry of a send that certainly posted nothing (its tool was denied,
# not loaded, or never called), after the connector had time to come up.
SEND_RETRY_DELAY_S = 20
SEND_TIMEOUT_S = 600


def slack_read_tools(*tools: str) -> tuple[str, ...]:
    """Each Slack READ tool on both connectors. Refuses anything that is not a
    ``slack_read_*`` tool or is a known write, so a read allowlist can never
    carry a write."""
    out = []
    for tool in tools:
        suffix = tool.rsplit("__", 1)[-1]
        if not suffix.startswith("slack_read_") or suffix in SLACK_WRITE_SUFFIXES:
            raise ValueError(f"{tool} is not a Slack read tool")
        out += [server + suffix for server in SLACK_SERVERS]
    return tuple(out)


def read_allowlist(*tools: str) -> str:
    """The ``--allowedTools`` value for a Slack read."""
    return ",".join(slack_read_tools(*tools))


def load_note(*tools: str) -> str:
    """The prompt line telling the model where the read tool may be."""
    names = slack_read_tools(*tools)
    return (f"If a tool is not loaded yet, load it with ToolSearch query \"select:{','.join(names)}\" "
            "(the same read-only tool on two Slack connectors; either may still be connecting) and use "
            "whichever loaded, preferring the claude_ai one. ")


def slack_send_tools(*tools: str) -> tuple[str, ...]:
    """``slack_send_message`` on both connectors. Refuses anything else (any
    other write, any read, a third server), so a send allowlist can carry
    exactly one kind of write: the message post."""
    for tool in tools or SEND_TOOLS:
        server, _, suffix = tool.rpartition("__")
        if suffix != SEND_SUFFIX or server + "__" not in SLACK_SERVERS:
            raise ValueError(f"{tool} is not a Slack send tool")
    return SEND_TOOLS


def send_allowlist(*tools: str) -> str:
    """The ``--allowedTools`` value for a Slack send: both send twins, nothing else."""
    return ",".join(slack_send_tools(*tools))


def check_send_cmd(cmd: list[str]) -> None:
    """Refuse (``ValueError``) a send command that allows anything but the two
    send twins, or that does not deny every other Slack write and the general
    tools. Run on every send before it starts."""
    allowed = cmd[cmd.index("--allowedTools") + 1].split(",") if "--allowedTools" in cmd else []
    denied = cmd[cmd.index("--disallowedTools") + 1].split(",") if "--disallowedTools" in cmd else []
    if sorted(allowed) != sorted(SEND_TOOLS):
        raise ValueError(f"a send may allow only {', '.join(SEND_TOOLS)}; got {', '.join(allowed) or 'nothing'}")
    missing = [t for t in SEND_DENIED if t not in denied]
    if missing:
        raise ValueError(f"a send must deny {', '.join(missing)}")
    if any(t in SEND_TOOLS for t in denied):
        raise ValueError("a send denies its own send tool")


def send_cmd(prompt: str) -> list[str]:
    cmd = _claude_cmd(prompt, send_allowlist(), SEND_DENIED)
    check_send_cmd(cmd)
    return cmd


def send_note() -> str:
    """The prompt lines telling the model where the send tool may be."""
    return (f"slack_send_message is on two Slack connectors (the same workspace, posting as the same user): "
            f"{SEND_TOOLS[0]} and {SEND_TOOLS[1]}. Either may still be connecting. If neither is loaded, load "
            f"them with ToolSearch query \"select:{','.join(SEND_TOOLS)}\" and use whichever loaded, preferring "
            "the claude_ai one, and the same one for every message. Never post the same message twice, and call "
            "no other Slack tool.\n")


READ_ALLOWLIST = read_allowlist(READ_TOOL)
HEADLESS_MODEL = "claude-haiku-5-5"


def read_prompt(channel: str, limit: int = 10) -> str:
    return (
        f"Call {READ_TOOL} once with channel_id {channel!r}, limit {limit}, response_format \"detailed\". "
        + load_note(READ_TOOL) +
        "Do not call any other tool and never send, react or write anything. Reply with ONLY one JSON "
        'object, no prose and no code fence: {"ok": true|false, "error": string|null, "self_user_id": '
        '"<the logged-in user id the Slack tools describe, or null>", "messages": [{"ts": string, '
        '"user_id": string, "user_name": string, "reactions": [emoji names], "has_hourglass_text": '
        "boolean}]} newest first. Do not include message text."
    )


def headless_env(base: dict | None = None) -> dict[str, str]:
    """The environment for every ``claude -p`` the bot starts.

    CLAUDE_HEADLESS=1 makes Ram's global Stop hook (require-links.py) exit at
    once: a headless answer has nobody to read links, and the hook pushing
    the model into another turn after its JSON is what made the swarm reads
    need stream-json to find the answer at all.
    """
    return {**(os.environ if base is None else base), "CLAUDE_HEADLESS": "1"}


def _claude_cmd(prompt: str, allowed: str, denied: tuple[str, ...] = ()) -> list[str]:
    # stream-json (needs --verbose) keeps every assistant message: Ram's Stop
    # hook (require-links.py) can push the model into another turn after its
    # JSON answer, and the plain json format keeps only that last turn.
    cmd = ["claude", "-p", prompt, "--model", HEADLESS_MODEL, "--permission-mode", "dontAsk",
           "--allowedTools", allowed, "--output-format", "stream-json", "--verbose"]
    if denied:
        cmd += ["--disallowedTools", ",".join(denied)]
    return cmd


def _inner_json(text: str) -> dict | None:
    """The answer object in one assistant message, or None."""
    text = (text or "").strip()
    if text.startswith("```"):
        text = text.strip("`").removeprefix("json").strip()
    try:
        inner = json.loads(text)
    except ValueError:
        # Wrapped in a sentence: the first whole object in the text.
        start = text.find("{")
        if start < 0:
            return None
        try:
            inner, _ = json.JSONDecoder().raw_decode(text[start:])
        except ValueError:
            return None
    return inner if isinstance(inner, dict) and "ok" in inner else None


def _block_text(content) -> str:
    """A tool_result's content as text (a string, or a list of text blocks)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text") or "" for b in content if isinstance(b, dict))
    return ""


def _trace(events: list[dict]) -> list[dict] | None:
    """Every tool call in a stream, in order: ``{"id", "name", "input",
    "status": "ok"|"error"|"pending", "text"}`` (``pending``: no result came
    back). None when the output carries no assistant messages (not stream-json)."""
    if not any(e.get("type") == "assistant" for e in events):
        return None
    calls: dict[str, dict] = {}
    order: list[dict] = []
    for e in events:
        for block in (e.get("message") or {}).get("content") or []:
            if not isinstance(block, dict):
                continue
            if e.get("type") == "assistant" and block.get("type") == "tool_use":
                c = {"id": block.get("id"), "name": block.get("name"), "input": block.get("input") or {},
                     "status": "pending", "text": ""}
                calls[block.get("id")] = c
                order.append(c)
            elif e.get("type") == "user" and block.get("type") == "tool_result":
                c = calls.get(block.get("tool_use_id"))
                if c is not None:
                    c["status"] = "error" if block.get("is_error") else "ok"
                    c["text"] = _block_text(block.get("content"))[:2000]
    return order


def _result_json(stdout: str) -> dict:
    """The agent's JSON answer from ``claude -p`` output (stream-json lines, or
    the single object of ``--output-format json``): the final message if it is
    the answer, else the newest earlier assistant message that is.

    With stream-json the tool trace rides along (``_tool_calls``,
    ``_tools_used``, ``_tools_ok``), also when the run failed or the answer is
    missing: a send is judged by what its tools did, not by what the model said."""
    stdout = stdout.strip()
    try:
        events = [json.loads(stdout)]
    except ValueError:
        events = [json.loads(line) for line in stdout.splitlines() if line.strip().startswith("{")]
    outer = next((e for e in reversed(events) if e.get("type") == "result" or "is_error" in e), None)
    if outer is None:
        raise ValueError("no result event in the output")
    trace = _trace(events)
    extra: dict[str, Any] = {"_cost_usd": outer.get("total_cost_usd"),
                             "_permission_denials": outer.get("permission_denials") or []}
    if trace is not None:
        extra["_tool_calls"] = trace
        extra["_tools_used"] = [c["name"] for c in trace]
        extra["_tools_ok"] = [c["name"] for c in trace if c["status"] == "ok" and c["name"]]
    if outer.get("is_error"):
        return {"ok": False, "error": f"claude -p failed: {outer.get('subtype')}: {str(outer.get('result'))[:200]}",
                **extra}
    texts = [outer.get("result") or ""]
    for e in reversed(events):
        if e.get("type") == "assistant":
            for block in reversed((e.get("message") or {}).get("content") or []):
                if block.get("type") == "text":
                    texts.append(block.get("text") or "")
    inner = next((x for x in map(_inner_json, texts) if x is not None), None)
    if inner is None:
        if trace is None:
            raise ValueError(f"no JSON object in the answer: {texts[0][:160]!r}")
        return {"ok": False, "error": f"no JSON object in the answer: {texts[0][:160]!r}", "_no_answer": True,
                **extra}
    return {**inner, **extra}


def run_headless(cmd: list[str], *, cwd: str, timeout: int = 300) -> dict:
    """Run one ``claude -p`` call; never raises: a failure is ``{"ok": False}``."""
    import subprocess

    try:
        with open("/dev/null") as devnull:  # without it claude -p waits on stdin
            proc = subprocess.run(cmd, cwd=cwd, stdin=devnull, capture_output=True, text=True,
                                  timeout=timeout, env=headless_env())
    except OSError as e:  # claude could not be started: nothing ran
        return {"ok": False, "error": f"{type(e).__name__}: {e}"[:300], "_not_started": True}
    except subprocess.TimeoutExpired as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"[:300]}
    if proc.returncode != 0:
        return {"ok": False, "error": f"claude -p exited {proc.returncode}: {proc.stderr[-300:]}"}
    try:
        return _result_json(proc.stdout)
    except (ValueError, TypeError, AttributeError) as e:
        return {"ok": False, "error": f"unreadable answer ({type(e).__name__}): {str(e)[:240]}"}


def _read_checked(out: dict, read_tools: tuple[str, ...]) -> dict:
    """``out`` unless it claims a read that never happened: an answer is only
    trusted when the tool trace shows an allowed Slack read returning without
    an error. Stubbed runners without a trace pass through unchanged."""
    if "_tools_used" not in out:
        return out
    denied = [d.get("tool_name") for d in out.get("_permission_denials") or [] if isinstance(d, dict)]
    if any(t in read_tools for t in out.get("_tools_ok") or []):
        return out  # the read ran; a model's own ok:false (and its error) stands as it is
    why = out.get("error") if not out.get("ok") else None
    detail = (f"denied: {', '.join(filter(None, denied))}" if denied
              else f"tools called: {', '.join(filter(None, out.get('_tools_used') or [])) or 'none'}")
    return {**out, "ok": False, "_read_ran": False,
            "error": f"no Slack read ran ({detail}){f': {why}' if why else ''}"[:300]}


def run_read(cmd: list[str], read_tools: tuple[str, ...], *, cwd: str, runner=run_headless, timeout: int = 300,
             sleep=None) -> dict:
    """One headless Slack READ: fail-closed and retried once when no read ran.

    A failed or denied read is ``{"ok": False, "error": <why>}``, never an
    empty pass. When the trace shows no allowed read ran (a connector still
    connecting, or the model reaching for a tool the allowlist denies) the
    call is retried once after ``READ_RETRY_DELAY_S``; a second miss says why.
    """
    import time

    out = _read_checked(runner(cmd, cwd=cwd, timeout=timeout), read_tools)
    if out.get("_read_ran") is False:
        (sleep or time.sleep)(READ_RETRY_DELAY_S)
        first = out.get("error")
        out = _read_checked(runner(cmd, cwd=cwd, timeout=timeout), read_tools)
        if not out.get("ok"):
            out["error"] = f"{out.get('error')} (retried once; first try: {first})"[:400]
    return out


def read_dm(channel: str, *, cwd: str, runner=run_headless, sleep=None) -> dict:
    """Swarm's DM, newest messages first, through the headless connector. Read-only."""
    cmd = _claude_cmd(read_prompt(channel), READ_ALLOWLIST, WRITE_TOOLS)
    return run_read(cmd, slack_read_tools(READ_TOOL), cwd=cwd, runner=runner, sleep=sleep)


# ---------------------------------------------------------------------------
# The send: judged from the tool trace, never retried blind
# ---------------------------------------------------------------------------

# A send call that never reached Slack: dontAsk denied it, or the tool was not
# loaded. Anything else that errors after a call started may have posted.
_NOT_RUN_TEXT = ("No such tool available", "haven't granted", "requested permissions to use",
                 "Permission to use", "permission denied", "Permission denied")
_TS_KEYED = re.compile(r"""["']?\b(?:message_)?ts["']?\s*[:=]\s*["']?(\d{9,11}\.\d{6})""")
_TS_LINK = re.compile(r"/archives/[A-Z0-9]+/p(\d{10})(\d{6})")
_PERMALINK = re.compile(r"https://[^\s\"'<>)\]]+/archives/[^\s\"'<>)\]]+")


def _ts_of(text: str) -> str | None:
    m = _TS_KEYED.search(text or "")
    if m:
        return m.group(1)
    m = _TS_LINK.search(text or "")
    return f"{m.group(1)}.{m.group(2)}" if m else None


def classify_send(out: dict, messages: list[dict], channel: str) -> dict:
    """What one headless send did, from its stream's tool trace alone:

    * ``sent``: one allowed send call per message came back without an error,
      all to ``channel`` (``ts`` from the first call's result, else the answer);
    * ``not_sent``: certainly nothing posted: no send call ran (none made, or
      each was denied / not loaded), or claude never started;
    * ``partial``: some calls posted, the rest certainly did not;
    * ``uncertain``: a send call errored after it started, never returned, went
      to another channel, or there is no trace at all (timeout, crash,
      garbled output): it may have posted.

    The model's own ``ok`` / ``posted`` are never trusted on their own."""
    n = len(messages)
    calls = out.get("_tool_calls")
    if calls is None:
        if out.get("_not_started"):
            return {"status": "not_sent", "confirmed": 0, "why": f"claude did not start: {out.get('error')}"}
        return {"status": "uncertain", "confirmed": 0,
                "why": f"no tool trace to judge the send by ({out.get('error') or 'no answer'})"}
    denials = [d for d in out.get("_permission_denials") or [] if isinstance(d, dict)]
    denied_ids = {d.get("tool_use_id") for d in denials if d.get("tool_use_id")}
    denied_names = {d.get("tool_name") for d in denials}

    def never_ran(c: dict) -> bool:
        return c["status"] == "error" and (c["id"] in denied_ids or c["name"] in denied_names
                                           or any(t in c["text"] for t in _NOT_RUN_TEXT))
    ok, unsure, skipped = [], [], []
    for c in calls:
        suffix = (c["name"] or "").rpartition("__")[2]
        if c["name"] in SEND_TOOLS:
            if never_ran(c):
                skipped.append(c)
            elif c["status"] == "ok" and c["input"].get("channel_id") == channel:
                ok.append(c)
            else:
                unsure.append(c)
        elif suffix in SLACK_WRITE_SUFFIXES and not never_ran(c):
            unsure.append(c)  # another Slack write that was not refused: never expected
    ts = (_ts_of(ok[0]["text"]) if ok else None) or (out.get("ts") if ok and _is_ts(out.get("ts")) else None)
    m = _PERMALINK.search(ok[0]["text"]) if ok else None
    permalink = m.group(0) if m else (out.get("permalink") if ok else None)
    base = {"confirmed": len(ok), "ts": ts, "permalink": permalink}
    if unsure:
        c = unsure[0]
        what = {"pending": "never returned", "ok": f"went to {c['input'].get('channel_id')!r}, not {channel!r}",
                "error": f"failed after it started: {c['text'][:160]}"}[c["status"]]
        return {**base, "status": "uncertain", "why": f"{c['name']} {what}"}
    if len(ok) == n:
        return {**base, "status": "sent", "why": f"{n} send call(s) succeeded"}
    if not ok:
        detail = (f"denied: {', '.join(sorted(filter(None, denied_names)))}" if denied_names
                  else f"tools called: {', '.join(filter(None, out.get('_tools_used') or [])) or 'none'}")
        why = out.get("error") if not out.get("ok") else None
        return {**base, "status": "not_sent", "why": f"no send ran ({detail}){f': {why}' if why else ''}"}
    return {**base, "status": "partial", "why": f"posted {len(ok)} of {n} messages"}


async def run_send(messages: list[dict], prompt: str, *, channel: str, ticket_key: str, since, what: str,
                   cwd: str, runner=run_headless, renew, sleep=None, read_sleep=None) -> dict:
    """Post ``messages`` once, under a send lease the caller already holds.

    Returns ``{"to": "sent"|"not_sent"|"needs_check"|"lease_lost", "ts",
    "permalink", "error", "attempts": [...], "resolved_by": "trace"|"find_post"}``.

    * Only a trace showing every message posted is ``sent``.
    * A certain miss (no send ran) retries once, after ``SEND_RETRY_DELAY_S``,
      with both twins still allowed; a second miss is ``not_sent``.
    * An uncertain outcome is never retried: the DM is read (``find_post``).
      The post found -> ``sent``; no post or no read -> ``needs_check``.
    * A partial post -> ``needs_check``.
    * ``renew()`` (async, True while the lease is still ours) extends the lease
      before each further step; once it is lost nothing more is done.
    """
    bad = [i for i, m in enumerate(messages) if not str(m.get("text") or "").startswith(PREFIX)]
    if bad:
        raise ValueError(f"message(s) {bad} do not start with {PREFIX!r}")
    cmd = send_cmd(prompt)
    attempts: list[dict] = []
    lost = {"to": "lease_lost", "ts": None, "permalink": None, "attempts": attempts, "resolved_by": None,
            "error": "the send lease was no longer ours; nothing more was done"}
    for attempt in (1, 2):
        out = await asyncio.to_thread(runner, cmd, cwd=cwd, timeout=SEND_TIMEOUT_S)
        c = classify_send(out, messages, channel)
        attempts.append({"attempt": attempt, "status": c["status"], "why": c["why"][:300],
                         "confirmed": c["confirmed"], "cost_usd": out.get("_cost_usd")})
        res = {"ts": c.get("ts"), "permalink": c.get("permalink"), "attempts": attempts, "resolved_by": "trace"}
        if c["status"] == "sent":
            return {**res, "to": "sent", "error": None}
        if c["status"] == "partial":
            return {**res, "to": "needs_check",
                    "error": (f"posted {c['confirmed']} of {len(messages)} messages (top ts {c.get('ts')}): check "
                              "the DM, then mark it sent or run it locally")}
        if c["status"] == "uncertain":
            if c["confirmed"]:
                return {**res, "to": "needs_check",
                        "error": (f"posted {c['confirmed']} of {len(messages)} messages for sure (top ts "
                                  f"{c.get('ts')}); the rest is uncertain ({c['why']}): check the DM")[:300]}
            if not await renew():
                return lost
            found = await asyncio.to_thread(find_post, channel, ticket_key, since, cwd=cwd, runner=runner,
                                            what=what, sleep=read_sleep)
            res["resolved_by"] = "find_post"
            if found.get("ok") and found.get("ts"):
                return {**res, "to": "sent", "ts": found["ts"], "permalink": found.get("permalink"), "error": None,
                        "note": f"the send's result was uncertain ({c['why']}); its post was found in the DM"[:300]}
            seen = "no post in the DM yet" if found.get("ok") else f"the DM could not be read ({found.get('error')})"
            return {**res, "to": "needs_check",
                    "error": (f"the send's result was uncertain ({c['why']}) and {seen}: check the DM, then "
                              "mark it sent or run it locally; not re-sent")[:300]}
        # not_sent: certain nothing posted
        if attempt == 2:
            first = attempts[0]["why"]
            return {**res, "to": "not_sent", "error": f"{c['why']} (retried once; first try: {first})"[:300]}
        await (sleep or asyncio.sleep)(SEND_RETRY_DELAY_S)
        if not await renew():
            return lost
    raise AssertionError("unreachable")


async def send(db, prep: dict, *, cwd: str, runner=run_headless, sleep=None, read_sleep=None) -> dict:
    """The real send. Refuses unless the flag is on and every gate passed.

    Claims the handoff under the send lock first (``swarm_handoff.claim_send``:
    ``pending_approval`` -> ``sending`` with a lease, only while Swarm's slot is
    free), so the Send button, mark-sent and any number of auto-send runs can
    never both post. Then `run_send`: a send that certainly posted nothing
    returns the handoff to pending; a partial or uncertain one that the DM
    read cannot settle goes to ``needs_check`` for a person; never re-sent.
    """
    if not settings.swarm_autosend_enabled:
        raise RuntimeError("SWARM_AUTOSEND_ENABLED is off: dry run only")
    if not prep.get("sendable"):
        failed = [g["gate"] for g in prep.get("gates") or [] if g["ok"] is not True]
        raise RuntimeError("gates did not pass: " + ", ".join(failed))
    doc = await qa_router.latest_for_ticket(db, prep["ticket_key"])
    by = "agent:swarm-autosend"
    try:
        doc = await swarm_handoff.claim_send(db, doc, owner="autosend", by=by)
    except HTTPException as e:
        detail = e.detail if isinstance(e.detail, dict) else {"message": str(e.detail)}
        return {"sent": False, "ok": False, "claimed": False, "error": detail.get("message")}
    since = (doc["handoff"].get("send_lease") or {}).get("at") or doc["handoff"].get("state_at")
    res = await run_send(prep["messages"], send_prompt(prep["channel"], prep["messages"]), channel=prep["channel"],
                         ticket_key=doc["ticket_key"], since=since, what="a Swarm handoff", cwd=cwd, runner=runner,
                         renew=lambda: swarm_handoff.renew_lease(db, doc), sleep=sleep, read_sleep=read_sleep)
    out = {"ok": res["to"] == "sent", "ts": res.get("ts"), "permalink": res.get("permalink"),
           "error": res.get("error"), "attempts": res["attempts"], "resolved_by": res.get("resolved_by")}
    if res["to"] == "lease_lost":
        return {"sent": False, "claimed": True, **out}
    if res["to"] == "not_sent":
        await swarm_handoff.finish_send(db, doc, "pending_approval", by=by, extra={
            "handoff.last_send_error": f"auto-send: {res['error']}"[:300]})
        return {"sent": False, **out}
    if res["to"] == "needs_check":
        await swarm_handoff.finish_send(db, doc, "needs_check", by=by, extra={
            "handoff.last_send_error": f"auto-send: {res['error']}"[:300]})
        return {"sent": False, **out}
    from ..db.base import utcnow

    sent = {"at": utcnow(), "by": {"kind": "agent", "name": "swarm-autosend"}, "channel": prep["channel"],
            "by_hand": False, "ts": res.get("ts"), "permalink": res.get("permalink")}
    if res.get("note"):
        sent["note"] = res["note"]
    await swarm_handoff.finish_send(db, doc, "sent", by=by, extra={
        "handoff.sent": sent, "handoff.last_send_error": None})
    return {"sent": True, **out}


# ---------------------------------------------------------------------------
# Finding a post after a send lease ran out
# ---------------------------------------------------------------------------


def find_post_prompt(channel: str, ticket_key: str, oldest: float, what: str = "a Swarm handoff") -> str:
    return (
        f"Call {READ_TOOL} once with channel_id {channel!r}, oldest \"{oldest:.6f}\", limit 50, response_format "
        "\"concise\". " + load_note(READ_TOOL)
        + "Do not call any other tool and never send, react or write anything. Look for a top-level "
        f"message whose text starts with \"{PREFIX}\" and names {ticket_key} as {what}. Reply with ONLY "
        'one JSON object, no prose and no code fence: {"ok": true|false, "error": string|null, "ts": "<that '
        'message\'s ts, or null if there is none>", "permalink": string|null}. ok is true whenever the read '
        "worked, including when no such message is there (then ts is null); ok is false only when the read failed."
    )


def find_post(channel: str, ticket_key: str, since, *, cwd: str, runner=run_headless,
              what: str = "a Swarm handoff", sleep=None) -> dict:
    """Whether ``ticket_key``'s handoff was posted in the DM since ``since``
    (the send lease's start). Read-only; a failed read says so, never "no post"."""
    from .qa_router import _utc

    oldest = _utc(since).timestamp() - 60
    cmd = _claude_cmd(find_post_prompt(channel, ticket_key, oldest, what), READ_ALLOWLIST, WRITE_TOOLS)
    out = run_read(cmd, slack_read_tools(READ_TOOL), cwd=cwd, runner=runner, sleep=sleep)
    if out.get("ok") and out.get("ts") and not _is_ts(out["ts"]):
        return {"ok": False, "error": f"unreadable ts {out['ts']!r}"}
    return out


def _is_ts(ts) -> bool:
    import re

    return isinstance(ts, str) and re.fullmatch(r"\d{9,11}\.\d{6}", ts) is not None
