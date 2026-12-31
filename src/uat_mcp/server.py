"""MCP server a headless UAT runner uses to read its run and record results.

One server process serves one leg of one run: the run id, leg and evidence
directory come from its environment, set by ``testplan uat-run``, so a runner
cannot write to another run. It has no tracker tools at all.

Every result is appended to ``<evidence>/results.jsonl`` before it is sent.
When the backend cannot take it, the tool answers ``spooled`` and the runner
carries on; ``finish_run`` (and the CLI after the runner exits) replays every
unacknowledged line. The backend dedupes on ``client_id``, so a replay of a
result that did land writes nothing.

Environment:
    TESTPLAN_API_URL        backend base URL (default http://localhost:8000)
    UAT_RUN_ID, UAT_LEG     the run and leg this process serves
    UAT_EVIDENCE_DIR        absolute evidence directory for the run
    UAT_HTTP_ALLOWED_HOSTS  comma-separated hosts http_request may call
    UAT_HTTP_ALLOWED_METHODS  comma-separated methods it may use (unset: any).
                            A read-only leg sets GET,HEAD: anything else is
                            refused before a request is sent.
    UAT_HTTP_SEND_GUARD     "1": refuse any request that could email or text a
                            real person (src/app/send_guard.py), whatever the
                            method or host, before it is sent.
    UAT_HTTP_REFUSED_PATHS  JSON list of extra path regexes the send guard
                            refuses (only adds refusals; implies the guard).
    UAT_SIMULATOR_UDID      the leg's own simulator (mobile legs only). The
                            sim_settings tool acts on it and nothing else.
    UAT_ANDROID_SERIAL      the leg's own Android emulator (Android legs only).
    UAT_ANDROID_PACKAGE     the app under test there. The android_* tools act
                            on that emulator and app and nothing else.
    UAT_BACKEND_LOGS        the MCP server the leg reads non-production Loki
                            logs through (e.g. grafana-npe), or empty: no log
                            access. UAT_BACKEND_LOGS_WHY says why it is empty.
"""

from __future__ import annotations

import asyncio
import atexit
import base64
import json
import os
import re
import signal
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import ImageContent, TextContent, Tool

from ..app import backend_check, send_guard
from . import android, sim_settings
from .redact import redact

app = Server("testplan-uat")

_SECRET_HEADERS = {"authorization", "cookie", "set-cookie", "x-api-key", "proxy-authorization"}
_BODY_LIMIT = 20_000


def _env() -> dict:
    return {
        "api": os.environ.get("TESTPLAN_API_URL", "http://localhost:8000").rstrip("/"),
        "run_id": os.environ.get("UAT_RUN_ID", ""),
        "leg": os.environ.get("UAT_LEG", ""),
        "attempt_id": os.environ.get("UAT_ATTEMPT_ID", ""),
        "evidence": os.environ.get("UAT_EVIDENCE_DIR", ""),
        "hosts": {h.strip().lower() for h in os.environ.get("UAT_HTTP_ALLOWED_HOSTS", "").split(",") if h.strip()},
        "methods": {m.strip().upper() for m in os.environ.get("UAT_HTTP_ALLOWED_METHODS", "").split(",") if m.strip()},
        "logs": os.environ.get("UAT_BACKEND_LOGS", "").strip(),
        "logs_why": os.environ.get("UAT_BACKEND_LOGS_WHY", "").strip(),
        **_guard_env(),
    }


def _guard_env() -> dict:
    """The send guard's settings. A refused-paths value that is not a JSON list
    of strings turns the guard on with a pattern that refuses everything: a
    typo must never switch it off."""
    raw = os.environ.get("UAT_HTTP_REFUSED_PATHS", "").strip()
    extra: list[str] = []
    if raw:
        try:
            parsed = json.loads(raw)
            extra = [str(p) for p in parsed] if isinstance(parsed, list) else ["("]
        except ValueError:
            extra = ["("]
    on = os.environ.get("UAT_HTTP_SEND_GUARD", "").strip().lower() in ("1", "true", "yes") or bool(extra)
    return {"send_guard": on, "refused_paths": extra}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# Spool
# ---------------------------------------------------------------------------


def spool_path(evidence_dir: str) -> Path:
    return Path(evidence_dir) / "results.jsonl"


def _append(evidence_dir: str, entry: dict) -> None:
    path = spool_path(evidence_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as f:
        # Evidence on disk never holds a credential (signed URLs, tokens).
        f.write(json.dumps(redact(entry)) + "\n")
        f.flush()
        os.fsync(f.fileno())


def pending(evidence_dir: str) -> list[dict]:
    """Spooled results the backend has neither acknowledged nor refused."""
    path = spool_path(evidence_dir)
    if not path.exists():
        return []
    results: dict[str, dict] = {}
    settled: set[str] = set()
    for line in path.read_text().splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        cid = entry.get("client_id")
        if entry.get("type") == "result" and cid:
            results[cid] = entry
        elif entry.get("type") in ("ack", "refused") and cid:
            settled.add(cid)
    return [e for cid, e in results.items() if cid not in settled]


async def send(client: httpx.AsyncClient, env: dict, entry: dict) -> dict:
    """Send one spooled result. Returns {"state": ack|refused|spooled, ...}."""
    url = f"{env['api']}/uat-runs/{env['run_id']}/legs/{env['leg']}/results"
    try:
        r = await client.post(url, json=entry["payload"], timeout=20)
    except httpx.HTTPError as e:
        return {"state": "spooled", "why": f"backend unreachable ({type(e).__name__})"}
    if r.status_code >= 500:
        return {"state": "spooled", "why": f"backend answered {r.status_code}"}
    if r.status_code >= 400:
        try:
            detail = r.json().get("detail")
        except ValueError:
            detail = r.text[:500]
        _append(env["evidence"], {"type": "refused", "client_id": entry["client_id"],
                                  "status": r.status_code, "detail": detail, "at": _now()})
        return {"state": "refused", "status": r.status_code, "detail": detail}
    _append(env["evidence"], {"type": "ack", "client_id": entry["client_id"], "at": _now(),
                              "duplicate": bool(r.json().get("duplicate"))})
    return {"state": "ack", **r.json()}


async def replay(env: dict) -> dict:
    """Send every pending spooled result again. Safe to repeat."""
    out = {"sent": 0, "refused": [], "still_spooled": 0}
    async with httpx.AsyncClient() as client:
        for entry in pending(env["evidence"]):
            if entry.get("leg", env["leg"]) != env["leg"]:
                continue
            res = await send(client, env, entry)
            if res["state"] == "ack":
                out["sent"] += 1
            elif res["state"] == "refused":
                out["refused"].append({"case_id": entry["payload"].get("case_id"), "detail": res["detail"]})
            else:
                out["still_spooled"] += 1
    return out


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


_EVIDENCE_SCHEMA = {
    "type": "array",
    "description": "What shows the result. Required for passed and failed.",
    "items": {
        "type": "object",
        "properties": {
            "kind": {"type": "string", "enum": ["assertion", "screenshot", "video_ts", "unit_test", "http", "log",
                                                backend_check.EVIDENCE_KIND]},
            "outcome": {"type": "string", "enum": list(backend_check.OUTCOMES),
                        "description": "backend_check items only: copy evidence_item from record_backend_check"},
            "ref": {"type": "string", "description": "File path under the evidence dir, timestamp, or http evidence ref"},
            "at_s": {"type": "number", "description": "Seconds into the walkthrough video"},
            "text": {"type": "string", "description": "What was observed, in one sentence"},
        },
        "required": ["kind"],
    },
}


@app.list_tools()
async def list_tools() -> list[Tool]:
    return [
        Tool(
            name="get_uat_run",
            description=(
                "Your run: the pinned plan version, an index of the cases this leg must run (id, title, "
                "surface, each repo's build status, any result already recorded — skip those), the "
                "video walkthrough chapters, and the evidence directory. Call this first, then "
                "get_case for each case's full content. Do not read the plan from the tracker."
            ),
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="get_case",
            description=(
                "One case in full: steps, preconditions, test data, expected result, and the builds of "
                "the repos it exercises. Read each case with this before running it."
            ),
            inputSchema={
                "type": "object",
                "properties": {"case_id": {"type": "string", "description": "Canonical id from get_uat_run"}},
                "required": ["case_id"],
            },
        ),
        Tool(
            name="record_case_result",
            description=(
                "Record one case's result as soon as it is known. passed and failed need evidence; "
                "not_run needs not_run.code and not_run.detail. Answers 'recorded', 'spooled' (the "
                "backend is down; it is kept and replayed, carry on) or 'refused' with the reason "
                "(fix the call; nothing was recorded)."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "case_id": {"type": "string", "description": "Canonical id from get_uat_run, e.g. happy_path:0"},
                    "status": {"type": "string", "enum": ["passed", "failed", "not_run"]},
                    "evidence": _EVIDENCE_SCHEMA,
                    "not_run": {
                        "type": "object",
                        "properties": {"code": {"type": "string"}, "detail": {"type": "string"}},
                    },
                    "observed_environment": {"type": "string", "description": "Environment actually tested (when known)"},
                    "observed_build": {"type": "string", "description": "Build or app version actually observed (when known)"},
                    "failure_group": {"type": "string", "maxLength": 120,
                                      "description": "Reuse this label for cases that reproduced the same bug in this run"},
                    "flaky": {"type": "boolean", "description": "Passed only on a retry"},
                    "attempts": {"type": "integer"},
                    "started_at": {"type": "string"},
                    "finished_at": {"type": "string"},
                },
                "required": ["case_id", "status"],
            },
        ),
        Tool(
            name="should_continue",
            description=(
                "Call before each case. continue=false means stop now: the run was cancelled, the "
                "plan was replaced, the ticket moved, or the checks stayed unavailable after retries. Then call finish_run and end."
            ),
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="finish_run",
            description=(
                "Call once at the end. Replays any spooled results and lists cases that still have "
                "no result. If any are listed, record each (a result or a not_run reason) and call "
                "finish_run again."
            ),
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="http_request",
            description=(
                "Make one HTTP request for a request-level case, to an allowlisted host only. The "
                "request and response are saved under the evidence directory (secrets redacted); "
                "use the returned ref as http evidence."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "method": {"type": "string", "enum": ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"]},
                    "url": {"type": "string"},
                    "headers": {"type": "object", "additionalProperties": {"type": "string"}},
                    "body": {"description": "JSON value or string"},
                    "label": {"type": "string", "description": "Short name for the evidence file, e.g. edge_cases-3-no-token"},
                },
                "required": ["method", "url"],
            },
        ),
        Tool(
            name="record_backend_check",
            description=(
                "For a case whose get_case has backend_check (its Expected is a server-side effect): record "
                "the Loki query you ran and what it matched. Run the case first, then query the leg's "
                "log server (backend_logs in get_uat_run) with query_loki_logs: the hint's logql over "
                "[start, end] = from just before the step that triggers the effect to now (at most "
                f"{backend_check.MAX_WINDOW_MIN} min), and its liveness_logql with its [15m] range set to "
                "that window's length (queryType instant, endRfc3339 = end; the count goes in stream_lines). Pass the matched lines as returned. "
                "When you could not run the query (no log server, an error, a refused query), pass error "
                "with the reason instead. Answers the outcome (confirmed / not_found / could_not_check) "
                "and evidence_item: put it in record_case_result's evidence. could_not_check is never a "
                "pass or a failure: record that case not_run backend_unchecked with the reason. Never "
                "query production."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "case_id": {"type": "string"},
                    "logql": {"type": "string", "description": "The query you ran (the hint's, or a narrower one)"},
                    "start": {"type": "string", "description": "RFC 3339 window start you queried"},
                    "end": {"type": "string", "description": "RFC 3339 window end you queried"},
                    "stream_lines": {"type": ["integer", "null"],
                                     "description": "liveness_logql's count: lines the service logged in the window"},
                    "matched_lines": {"type": "array", "items": {"type": "object", "properties": {
                        "timestamp": {"type": "string"}, "line": {"type": "string"}}},
                        "description": "What query_loki_logs returned (up to 20)"},
                    "error": {"type": "string", "description": "Why the query could not be run"},
                },
                "required": ["case_id"],
            },
        ),
    ] + _sim_tools() + _android_tools()


def _sim_tools() -> list[Tool]:
    """sim_settings, on a leg that has a simulator only."""
    if not sim_settings.leg_udid():
        return []
    return [Tool(
        name="sim_settings",
        description=(
            "Change this leg's simulator accessibility settings for a case that needs them: Dynamic "
            "Type (content_size), Increase Contrast, light/dark appearance. Use this, never Bash "
            "`xcrun simctl ui`. It acts on your own simulator only and answers with the values it "
            "reads back (`current`); assert on those. Relaunch or re-render the screen afterwards "
            "if the app does not pick the change up. reset: true restores large / disabled / light; "
            "call it after the last case that changed a setting (the dispatcher also resets after "
            "the leg). An `error` answer means the setting is not in effect."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "content_size": {"type": "string", "enum": list(sim_settings.VALUES["content_size"])},
                "increase_contrast": {"type": "string", "enum": list(sim_settings.VALUES["increase_contrast"])},
                "appearance": {"type": "string", "enum": list(sim_settings.VALUES["appearance"])},
                "reset": {"type": "boolean", "description": "Restore the defaults; alone"},
            },
        },
    )]


def _android_tools() -> list[Tool]:
    """android_*, on a leg that has an Android emulator only."""
    if not android.leg_serial():
        return []
    return [Tool(name=name, description=desc + " Acts on this leg's own emulator only.",
                 inputSchema={"type": "object", "properties": props})
            for name, (desc, props) in android.TOOL_SPECS.items()]


def _android_answer(name: str, res: dict) -> list:
    """The tool's JSON, plus the screenshot itself for android_screenshot so the
    runner sees the screen without another call."""
    out: list = _text(res)
    preview = res.get("preview") if name == "android_screenshot" else None
    if preview:
        try:
            data = Path(preview).read_bytes()
        except OSError:
            return out
        out.append(ImageContent(type="image", data=base64.b64encode(data).decode(), mimeType="image/jpeg"))
    return out


def _text(obj: Any) -> list[TextContent]:
    return [TextContent(type="text", text=obj if isinstance(obj, str) else json.dumps(obj, indent=1))]


def _configured(env: dict) -> str | None:
    missing = [k for k, v in (("UAT_RUN_ID", env["run_id"]), ("UAT_LEG", env["leg"]),
                              ("UAT_EVIDENCE_DIR", env["evidence"])) if not v]
    if missing:
        return "This server is not bound to a run (unset: " + ", ".join(missing) + "). Stop and report it."
    return None


@app.call_tool()
async def call_tool(name: str, arguments: Any) -> list[TextContent | ImageContent]:
    env = _env()
    problem = _configured(env)
    if problem:
        return _text({"error": "not_configured", "message": problem})
    args = arguments or {}
    if name == "get_uat_run":
        return _text(compact(await _get_run(env), hosts=env["hosts"], methods=env.get("methods") or frozenset(),
                             logs=env.get("logs", ""), logs_why=env.get("logs_why", "")))
    if name == "get_case":
        return _text(await _get_case(env, args.get("case_id") or ""))
    if name == "record_case_result":
        return _text(await _record(env, args))
    if name == "should_continue":
        return _text(await _continue(env))
    if name == "finish_run":
        return _text(await _finish(env))
    if name == "http_request":
        return _text(await _http(env, args))
    if name == "record_backend_check":
        return _text(await _backend_check(env, args))
    if name == "sim_settings":
        return _text(await asyncio.to_thread(sim_settings.tool_call, args))
    if name in android.TOOL_SPECS:
        res = await asyncio.to_thread(android.tool_call, name, args, env["evidence"])
        return _android_answer(name, res)
    raise ValueError(f"Unknown tool: {name}")


async def _get_run(env: dict) -> dict:
    try:
        async with httpx.AsyncClient() as client:
            r = await client.get(f"{env['api']}/uat-runs/{env['run_id']}", params={"leg": env["leg"]}, timeout=30)
    except httpx.HTTPError as e:
        return {"error": "backend_unreachable",
                "message": f"The run could not be read ({type(e).__name__}). Stop: without it no case can run."}
    if r.status_code != 200:
        return {"error": "run_unreadable", "status": r.status_code, "message": r.text[:1000]}
    return r.json()


def compact(run: dict, hosts: set[str] | frozenset[str] = frozenset(),
            methods: set[str] | frozenset[str] = frozenset(), logs: str = "", logs_why: str = "") -> dict:
    """The run without each case's full content, which get_case returns.

    The full view of a 49-case plan is ~137k characters: past what one tool
    result may hold, so the runner had to page it back in from a file.
    """
    if run.get("error"):
        return run
    out = {k: v for k, v in run.items() if k not in ("cases", "legs", "builds")}
    leg = (run.get("legs") or {}).get(run.get("leg")) or {}
    out["leg_info"] = {k: leg.get(k) for k in ("repos", "surfaces", "agent", "status")}
    # The hosts http_request will call. On the first real run the runner did
    # not know one was allowed and wrote off every request-level case.
    out["http_allowed_hosts"] = sorted(hosts)
    # Empty means any method. A read-only leg (GET, HEAD) says so up front, so
    # the runner records a write-only case as not run instead of trying it.
    out["http_allowed_methods"] = sorted(methods)
    # The server backend checks read logs through, or why there is none.
    out["backend_logs"] = ({"server": logs, "tool": f"mcp__{logs}__query_loki_logs",
                            "datasource": backend_check.LOKI_DATASOURCE} if logs
                           else {"server": None, "why": logs_why or "this leg has no log access"})
    out["builds"] = [{k: b.get(k) for k in ("repo", "status", "env", "detail")} for b in run.get("builds") or []]
    out["cases"] = [{
        "id": c["id"], "section": c.get("section"), "title": c.get("title"), "surface": c.get("surface"),
        "builds": {b["repo"]: b.get("status") for b in c.get("builds") or []},
        "result": (c.get("result") or {}).get("status"),
        # get_case carries the hint; a case with one is not passed on the screen alone.
        "backend_check": bool(c.get("backend_check")),
    } for c in run.get("cases") or []]
    return out


async def _get_case(env: dict, case_id: str) -> dict:
    run = await _get_run(env)
    if run.get("error"):
        return run
    for c in run.get("cases") or []:
        if c["id"] == case_id:
            return c
    return {"error": "unknown_case_id", "message": f"{case_id!r} is not one of this leg's cases",
            "known": [c["id"] for c in run.get("cases") or []]}


async def _record(env: dict, args: dict) -> dict:
    payload = {k: args.get(k) for k in ("case_id", "status", "not_run", "flaky", "attempts",
                                        "started_at", "finished_at", "observed_environment", "observed_build", "failure_group") if args.get(k) is not None}
    payload["evidence"] = args.get("evidence") or []
    # Redact before the spool and the send, so both carry the same masked text.
    payload = redact(payload)
    payload["attempt_id"] = env.get("attempt_id")
    payload["client_id"] = str(uuid.uuid4())
    entry = {"type": "result", "leg": env["leg"], "client_id": payload["client_id"], "payload": payload, "at": _now()}
    _append(env["evidence"], entry)
    async with httpx.AsyncClient() as client:
        res = await send(client, env, entry)
    if res["state"] == "ack":
        return {"result": "recorded", "case_id": payload.get("case_id"), "duplicate": res.get("duplicate", False)}
    if res["state"] == "refused":
        return {"result": "refused", "case_id": payload.get("case_id"), "detail": res["detail"],
                "message": "Nothing was recorded. Fix the call and record this case again."}
    return {"result": "spooled", "case_id": payload.get("case_id"), "why": res["why"],
            "message": "Kept locally and replayed later. Carry on with the next case."}


# Waits between tries when a check could not be made. A blip (or a backend
# restart) pauses the run; only an outage that outlasts these stops it.
CONTINUE_WAITS_S = (10, 30)


async def _continue(env: dict) -> dict:
    for wait in (*CONTINUE_WAITS_S, None):
        out = await _check_continue(env)
        if not out.get("retryable") or wait is None:
            return out
        await asyncio.sleep(wait)


async def _check_continue(env: dict) -> dict:
    try:
        async with httpx.AsyncClient() as client:
            r = await client.get(f"{env['api']}/uat-runs/{env['run_id']}/continue", timeout=30)
        if r.status_code == 200:
            return r.json()
        why = f"backend answered {r.status_code}"
    except httpx.HTTPError as e:
        why = f"backend unreachable ({type(e).__name__})"
    return {"continue": False, "reason": "preflight unavailable; retry",
            "retryable": True, "checks": {"unchecked": why}}


async def _finish(env: dict) -> dict:
    replayed = await replay(env)
    run = await _get_run(env)
    if run.get("error"):
        return {"replayed": replayed, "missing": None,
                "message": "The run could not be read to check for missing results; the CLI will "
                           "replay the spool and close the leg after you exit."}
    missing = run.get("missing") or []
    return {
        "replayed": replayed,
        "missing": missing,
        "message": ("Every case has a result. End now." if not missing and not replayed["still_spooled"]
                    else "Record a result or a not_run reason for each missing case, then call finish_run again."
                    if missing else "Some results are still spooled; the CLI replays them after you exit. End now."),
    }


def _redact(headers: dict) -> dict:
    return {k: ("<redacted>" if k.lower() in _SECRET_HEADERS else v) for k, v in (headers or {}).items()}


async def _http(env: dict, args: dict) -> dict:
    url = args.get("url") or ""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https") or not host:
        return {"error": "bad_url", "message": "url must be an absolute http(s) URL"}
    if host not in env["hosts"]:
        return {"error": "host_not_allowed",
                "message": f"{host} is not in this leg's http_allowed_hosts. Record the case as not_run "
                           f"permission_denied naming the host; do not try another route."}
    method = (args.get("method") or "GET").upper()
    allowed_methods = env.get("methods") or set()
    if allowed_methods and method not in allowed_methods:
        return {"error": "method_not_allowed",
                "message": f"{method} is not allowed on this leg (http_allowed_methods: "
                           f"{', '.join(sorted(allowed_methods))}): it may only read. Nothing was sent. "
                           f"Record the case as not_run permission_denied naming the method and host; "
                           f"do not try another route."}
    if env.get("send_guard"):
        why = send_guard.refusal(method, url, env.get("refused_paths") or [])
        if why:
            return {"error": "send_guard_refused",
                    "message": f"{why}. Nothing was sent. This leg never sends anything that could email or "
                               f"text a real person. Record the case as not_run permission_denied quoting this "
                               f"reason; do not try another route or method."}
    headers = {str(k): str(v) for k, v in (args.get("headers") or {}).items()}
    body = args.get("body")
    kwargs: dict[str, Any] = {"headers": headers}
    if body is not None:
        if isinstance(body, (dict, list)):
            kwargs["json"] = body
        else:
            kwargs["content"] = str(body)
    started = _now()
    try:
        async with httpx.AsyncClient(follow_redirects=False) as client:
            r = await client.request(method, url, timeout=30, **kwargs)
        response = {"status": r.status_code, "headers": _redact(dict(r.headers)), "body": r.text[:_BODY_LIMIT],
                    "truncated": len(r.text) > _BODY_LIMIT}
    except httpx.HTTPError as e:
        response = {"error": f"{type(e).__name__}: {e}"}
    label = re.sub(r"[^A-Za-z0-9_.-]+", "-", args.get("label") or "request").strip("-")[:60] or "request"
    out_dir = Path(env["evidence"]) / "http"
    out_dir.mkdir(parents=True, exist_ok=True)
    n = len(list(out_dir.glob("*.json"))) + 1
    ref = out_dir / f"{n:03d}-{label}.json"
    ref.write_text(json.dumps(redact({"at": started, "request": {"method": method, "url": url,
                                                                 "headers": _redact(headers), "body": body},
                                      "response": response}), indent=1))
    return {"ref": str(ref), **response}


async def _backend_check(env: dict, args: dict) -> dict:
    """Validate, scrub and save one backend check; answer its outcome and evidence item."""
    case_id = str(args.get("case_id") or "")
    case = await _get_case(env, case_id)
    if case.get("error"):
        return case
    hint = case.get("backend_check") or {}
    logql = str(args.get("logql") or "").strip()
    error = str(args.get("error") or "").strip() or None
    if not error and not env.get("logs"):
        error = f"no log access on this leg ({env.get('logs_why') or 'no log server configured'})"
    if logql:
        why = backend_check.check_query(logql, args.get("start"), args.get("end"))
        if why and not error:
            return {"error": "query_refused", "message": f"{why}. Nothing was recorded: fix the query and run "
                    "it again, or pass error if it cannot be run."}
        if why:
            logql = f"{logql}  [not runnable: {why}]"
    elif not error:
        return {"error": "query_required", "message": "pass the logql you ran, or error saying why none ran"}
    raw = args.get("matched_lines") or []
    lines = [{"timestamp": str((ln or {}).get("timestamp") or ""),
              "line": backend_check.scrub_line((ln or {}).get("line"))}
             for ln in raw if isinstance(ln, dict)][:backend_check.MAX_LINES]
    stream = args.get("stream_lines")
    stream = int(stream) if isinstance(stream, (int, float)) and not isinstance(stream, bool) else None
    outcome, reason = backend_check.outcome(error=error, stream_lines=stream, matched=len(lines))
    record = redact({"at": _now(), "case_id": case_id, "effect": hint.get("effect"), "server": env.get("logs") or None,
                     "datasource": backend_check.LOKI_DATASOURCE, "logql": logql or None,
                     "start": args.get("start"), "end": args.get("end"), "stream_lines": stream,
                     "matched": len(lines), "lines": lines, "outcome": outcome, "reason": reason})
    label = re.sub(r"[^A-Za-z0-9_.-]+", "-", case_id).strip("-")[:60] or "case"
    out_dir = Path(env["evidence"]) / "backend"
    out_dir.mkdir(parents=True, exist_ok=True)
    n = len(list(out_dir.glob("*.json"))) + 1
    ref = out_dir / f"{n:03d}-{label}.json"
    ref.write_text(json.dumps(record, indent=1))
    first = lines[0]["line"] if lines else None
    text = {"confirmed": f"Backend confirmed: {len(lines)} line(s) matched {logql}"
                         + (f"; first: {first[:200]}" if first else ""),
            "not_found": f"Backend not found: {logql} matched nothing in the window, though the service "
                         f"logged {stream} line(s)",
            "could_not_check": f"Backend could not be checked: {reason}"}[outcome]
    item = {"kind": backend_check.EVIDENCE_KIND, "ref": str(ref), "outcome": outcome, "text": text}
    nxt = {"confirmed": "Attach evidence_item to the case's result alongside the on-screen evidence.",
           "not_found": "The effect did not reach the service: the case fails unless the window or selector was "
                        "wrong (then fix it and check again). Attach evidence_item.",
           "could_not_check": f"Record this case not_run {backend_check.NOT_RUN_CODE} with this reason and "
                              "attach evidence_item; never pass or fail it on this check."}[outcome]
    return {"outcome": outcome, "reason": reason, "ref": str(ref), "evidence_item": item, "next": nxt}


async def _main() -> None:
    async with stdio_server() as (read_stream, write_stream):
        await app.run(read_stream, write_stream, app.create_initialization_options())


def _restore_network(*_: Any) -> None:
    """Back online on the leg's emulator if a case left it offline (n46)."""
    android.restore_on_exit(os.environ.get("UAT_EVIDENCE_DIR") or None)


def _on_signal(signum: int, _frame: Any) -> None:
    """SIGTERM/SIGHUP: restore, then exit at once, as the default action would.
    Raising SystemExit instead hangs: asyncio.run waits on the stdin reader
    thread, which never returns (seen on the real server, n46)."""
    _restore_network()
    os._exit(128 + signum)


def main() -> None:
    if android.leg_serial():
        atexit.register(_restore_network)
        for sig in (signal.SIGTERM, signal.SIGHUP):
            signal.signal(sig, _on_signal)
    try:
        asyncio.run(_main())
    finally:
        _restore_network()


if __name__ == "__main__":
    main()
