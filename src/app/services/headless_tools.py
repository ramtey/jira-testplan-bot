"""Allowlists and tool-trace checks for headless ``claude -p`` runs that reach
a service through MCP connectors with a twin.

The race (2026-12-28, 17c189f / 22821dc): some services are reachable through
two MCP servers at once, a claude.ai connector and the engineering plugin's
server for the same service. In a headless run they connect in random order,
either may still be connecting when the model looks for its tool, and a model
told to call one reaches for whichever loaded. ``--permission-mode dontAsk``
then denies the twin that is not on the allowlist, so the step silently does
nothing.

The rules every such run follows:

* allow ONLY the intended tools, each on EVERY twin (``headless_allowlist``);
* deny every other write tool of the service on every twin, plus the general
  tools (Bash, WebFetch, WebSearch, Agent) the run does not need;
* refuse a command that allows more or denies less (``check_tool_flags``);
* trust an answer only when the stream-json tool trace shows an allowed call
  returning without an error (``tool_trace``, ``verify_trace``).

Which services have twins was read from the engineering plugin's ``.mcp.json``
and the tools a session loads (2026-12-29). Slack and Atlassian are both
connected through both servers; Linear, Asana and Notion are in both lists but
not signed in, and Gmail / Google Calendar have no URL in the plugin, so they
are not listed here until a run needs them and their tool names are read from
a live session.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Iterable

# Tools a connector run never needs. A Slack read once wandered into
# `gh search` through Bash (denied by dontAsk); denying them keeps a confused
# model from any route around the allowlist.
GENERAL_DENIED = ("Bash", "WebFetch", "WebSearch", "Agent")


@dataclass(frozen=True)
class TwinService:
    """One service reachable through several MCP servers.

    ``servers``: each twin's tool prefix (``mcp__<server>__``), the claude.ai
    connector first. ``writes``: every tool suffix that writes, posts, reacts,
    uploads, creates, edits or deletes on ANY twin (denied on all of them; a
    deny for a tool a server lacks is harmless). ``shared``: the suffixes every
    twin has under the same name, or None when the twins expose the same tools.
    ``read_prefix``: when set, a read tool's suffix starts with it."""

    name: str
    servers: tuple[str, ...]
    writes: tuple[str, ...]
    shared: frozenset[str] | None = None
    read_prefix: str | None = None

    def suffix_of(self, tool: str) -> str:
        """A tool's suffix, refusing a full name on a server that is not a twin."""
        if "__" not in tool:
            return tool
        server, _, suffix = tool.rpartition("__")
        if server + "__" not in self.servers:
            raise ValueError(f"{tool} is not a {self.name} tool on {', '.join(self.servers)}")
        return suffix

    def is_write(self, suffix: str) -> bool:
        return suffix in self.writes

    def is_read(self, suffix: str) -> bool:
        if self.is_write(suffix):
            return False
        return self.read_prefix is None or suffix.startswith(self.read_prefix)


SLACK = TwinService(
    name="Slack",
    servers=("mcp__claude_ai_Slack__", "mcp__plugin_engineering_slack__"),
    # Every Slack tool that writes, posts, reacts, uploads or creates something.
    writes=(
        "slack_send_message", "slack_send_message_draft", "slack_schedule_message", "slack_add_reaction",
        "slack_create_canvas", "slack_update_canvas", "slack_create_conversation", "slack_create_list",
        "slack_update_list", "slack_add_list_record", "slack_update_list_record", "slack_add_list_comment",
        "slack_update_list_comment", "slack_get_file_upload_url", "slack_complete_file_upload",
    ),
    read_prefix="slack_read_",
)

# The claude.ai connector is Atlassian's v2 server, the plugin still v1: the
# tool sets differ, so only the names both carry can be allowed as twins.
ATLASSIAN = TwinService(
    name="Atlassian",
    servers=("mcp__claude_ai_Atlassian_MCP__", "mcp__plugin_engineering_atlassian__"),
    writes=(
        # on both
        "createJiraIssue", "editJiraIssue", "transitionJiraIssue",
        # claude.ai connector (v2)
        "addOrEditJiraIssueComment", "createConfluenceContent", "updateConfluenceContent", "executeWrite",
        "executeDestructive", "addGraphContext", "showConfluenceEditor",
        # engineering plugin (v1)
        "addCommentToJiraIssue", "addWorklogToJiraIssue", "createConfluenceFooterComment",
        "createConfluenceInlineComment", "createConfluencePage", "createIssueLink", "updateConfluencePage",
    ),
    shared=frozenset({
        "atlassianUserInfo", "getAccessibleAtlassianResources", "getJiraIssue", "search",
        "searchJiraIssuesUsingJql", "createJiraIssue", "editJiraIssue", "transitionJiraIssue",
    }),
)

SERVICES = {s.name.lower(): s for s in (SLACK, ATLASSIAN)}


def service(name: str | TwinService) -> TwinService:
    if isinstance(name, TwinService):
        return name
    try:
        return SERVICES[name.lower()]
    except KeyError:
        raise ValueError(f"no twin service {name!r}; known: {', '.join(SERVICES)}") from None


Intended = Callable[[str], bool] | Iterable[str] | None


def _intended_ok(intended: Intended, suffix: str) -> bool:
    if intended is None:
        return True
    if callable(intended):
        return bool(intended(suffix))
    return suffix in set(intended)


def twin_tools(svc: str | TwinService, *tools: str, intended: Intended = None,
               refusal: str | None = None) -> tuple[str, ...]:
    """Each tool on every twin, in order (tool outer, twin inner).

    A tool is a full name (on one of the twins) or a bare suffix. Refuses
    (``ValueError``) a full name on another server, a suffix not on every
    twin, and anything ``intended`` (a set of suffixes or a predicate) does not
    cover; ``refusal`` (``{tool}`` is filled in) overrides that message."""
    s = service(svc)
    out: list[str] = []
    for tool in tools:
        try:
            suffix = s.suffix_of(tool)
        except ValueError:
            if refusal:
                raise ValueError(refusal.format(tool=tool)) from None
            raise
        if not _intended_ok(intended, suffix):
            raise ValueError(refusal.format(tool=tool) if refusal else f"{tool} is not an intended {s.name} tool")
        if s.shared is not None and suffix not in s.shared:
            raise ValueError(f"{tool} is not on every {s.name} twin ({', '.join(s.servers)})")
        out += [server + suffix for server in s.servers]
    return tuple(out)


def denied_tools(svc: str | TwinService, allowed: Iterable[str] = (), *,
                 general: tuple[str, ...] = GENERAL_DENIED) -> tuple[str, ...]:
    """Every write of the service on every twin (twin outer, write inner) that
    is not in ``allowed``, then ``general``."""
    s = service(svc)
    keep = set(allowed)
    return tuple(server + w for server in s.servers for w in s.writes if server + w not in keep) + tuple(general)


def headless_allowlist(svc: str | TwinService, tools: Iterable[str], *, intended: Intended = None,
                       general: tuple[str, ...] = GENERAL_DENIED,
                       refusal: str | None = None) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """``(allowed, denied)`` for a headless run of ``tools`` on ``svc``.

    ``allowed``: each intended tool on every twin. ``denied``: every other
    write of the service on every twin, plus ``general``. Refuses what
    ``twin_tools`` refuses."""
    allowed = twin_tools(svc, *tools, intended=intended, refusal=refusal)
    return allowed, denied_tools(svc, allowed, general=general)


def read_only(svc: str | TwinService) -> Callable[[str], bool]:
    """An ``intended`` predicate: the service's read tools only."""
    return service(svc).is_read


def _flag_values(cmd: list[str], flag: str) -> list[str]:
    """A flag's values, comma-joined (``--allowedTools a,b``) or as several
    arguments (``--allowedTools a b``, up to the next ``--`` flag)."""
    if flag not in cmd:
        return []
    out: list[str] = []
    for arg in cmd[cmd.index(flag) + 1:]:
        if arg.startswith("--"):
            break
        out += [t for t in arg.split(",") if t]
    return out


def tool_flags(cmd: list[str]) -> tuple[list[str], list[str]]:
    """``(allowed, denied)`` as a command carries them."""
    return _flag_values(cmd, "--allowedTools"), _flag_values(cmd, "--disallowedTools")


def check_tool_flags(cmd: list[str], allowed: Iterable[str], denied: Iterable[str], *, what: str = "run") -> None:
    """Refuse (``ValueError``) a command that allows anything but ``allowed``
    (exactly), does not deny all of ``denied``, or denies one of its own
    allowed tools. Run on a command before it starts."""
    allowed, denied = tuple(allowed), tuple(denied)
    got_allowed, got_denied = tool_flags(cmd)
    if sorted(got_allowed) != sorted(allowed):
        raise ValueError(f"a {what} may allow only {', '.join(allowed)}; got {', '.join(got_allowed) or 'nothing'}")
    missing = [t for t in denied if t not in got_denied]
    if missing:
        raise ValueError(f"a {what} must deny {', '.join(missing)}")
    if any(t in allowed for t in got_denied):
        raise ValueError(f"a {what} denies its own allowed tool")


def missing_twins(allowed: Iterable[str]) -> list[str]:
    """The twins of allowed connector tools that the allowlist lacks (the race
    above), for every known service. A whole-server allow (``mcp__<server>``)
    counts as every tool on it."""
    allowed = list(allowed)
    have = set(allowed)
    whole = {a + "__" for a in allowed if a.startswith("mcp__") and a.count("__") == 1}
    out: list[str] = []
    for s in SERVICES.values():
        for tool in allowed:
            server, _, suffix = tool.rpartition("__")
            if server + "__" not in s.servers or not suffix:
                continue
            if s.shared is not None and suffix not in s.shared:
                continue
            for twin in s.servers:
                t = twin + suffix
                if t not in have and twin not in whole and t not in out:
                    out.append(t)
    return out


# ---------------------------------------------------------------------------
# The stream-json tool trace
# ---------------------------------------------------------------------------


# An errored call whose result says it never reached the service: dontAsk
# denied it, or the tool was not loaded. Anything else that errors after a
# call started may have done something.
NOT_RUN_TEXT = ("No such tool available", "haven't granted", "requested permissions to use",
                "Permission to use", "permission denied", "Permission denied")


def block_text(content) -> str:
    """A tool_result's content as text (a string, or a list of text blocks)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text") or "" for b in content if isinstance(b, dict))
    return ""


def tool_trace(events: list[dict]) -> list[dict] | None:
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
                    c["text"] = block_text(block.get("content"))[:2000]
    return order


def trace_fields(trace: list[dict] | None) -> dict:
    """The trace keys a parsed answer carries (``_tool_calls``, ``_tools_used``,
    ``_tools_ok``); empty when there is no trace."""
    if trace is None:
        return {}
    return {"_tool_calls": trace, "_tools_used": [c["name"] for c in trace],
            "_tools_ok": [c["name"] for c in trace if c["status"] == "ok" and c["name"]]}


def verify_trace(out: dict, allowed: Iterable[str]) -> dict:
    """Whether an allowed tool ran and returned without an error, from a parsed
    answer's trace keys (``trace_fields`` + ``_permission_denials``).

    ``{"status", "ran", "detail"}``, status one of:

    * ``ok``: an allowed call returned without an error (``ran`` True);
    * ``denied``: no allowed call succeeded and dontAsk denied a call;
    * ``error``: an allowed call ran and returned an error;
    * ``missing``: no allowed call ran (never called, or not loaded);
    * ``no_trace``: the output carried no trace to judge by (``ran`` None).

    ``detail`` names the denied tools, else the tools called."""
    if "_tools_used" not in out:
        return {"status": "no_trace", "ran": None, "detail": "no tool trace"}
    allowed = set(allowed)
    if any(t in allowed for t in out.get("_tools_ok") or []):
        return {"status": "ok", "ran": True, "detail": ""}
    denied = [d.get("tool_name") for d in out.get("_permission_denials") or [] if isinstance(d, dict)]
    detail = (f"denied: {', '.join(filter(None, denied))}" if denied
              else f"tools called: {', '.join(filter(None, out.get('_tools_used') or [])) or 'none'}")
    if denied:
        status = "denied"
    elif any(c.get("name") in allowed and c.get("status") == "error"
             and not any(t in (c.get("text") or "") for t in NOT_RUN_TEXT) for c in out.get("_tool_calls") or []):
        status = "error"
    else:
        status = "missing"
    return {"status": status, "ran": False, "detail": detail}
