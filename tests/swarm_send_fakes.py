"""Canned ``claude -p`` stream-json for a headless Slack SEND (never a real call).

A send is judged by its tool trace (``swarm_autosend.classify_send``), so the
fakes here build the stream the way the CLI writes it and parse it with the
same ``_result_json`` that ``run_headless`` uses.
"""

from __future__ import annotations

import json

from src.app.services import swarm_autosend

CLAUDE_AI, PLUGIN = swarm_autosend.SEND_TOOLS


def parse_send_cmd(cmd: list[str]) -> tuple[str, list[dict]]:
    """``(channel, messages)`` from a send command's prompt (a handoff/brief
    send, or a one-text nudge)."""
    prompt = cmd[2]
    channel = prompt.split("channel_id '", 1)[1].split("'", 1)[0]
    if "Messages (JSON array): " in prompt:
        return channel, json.loads(prompt.split("Messages (JSON array): ", 1)[1])
    return channel, [{"where": "thread", "text": json.loads(prompt.split("Text (JSON string): ", 1)[1])}]


def send_stream(messages: list[dict], channel: str, *, tool: str = CLAUDE_AI, posts: int | None = None,
                denied: bool = False, missing: bool = False, fail_at: int | None = None,
                fail_text: str = "internal_error", pending_at: int | None = None, to_channel: str | None = None,
                ts_base: int = 1797000000, answer: dict | None = None, is_error: bool = False) -> str:
    """One send's stream: a call per message, in order, until one is denied,
    missing, fails, never returns, or ``posts`` calls were made."""
    lines: list[dict] = [{"type": "system", "subtype": "init"}]
    denials, landed = [], 0
    for i, m in enumerate(messages):
        if posts is not None and i >= posts:
            break
        tid = f"tu{i}"
        inp = {"channel_id": to_channel or channel, "message": m["text"]}
        if i:
            inp["thread_ts"] = f"{ts_base}.000000"
        lines.append({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": tid, "name": tool, "input": inp}]}})
        if i == pending_at:
            break
        if denied:
            denials.append({"tool_name": tool, "tool_use_id": tid, "tool_input": inp})
            res = {"is_error": True, "content": f"Claude requested permissions to use {tool}, but you haven't "
                                                "granted it yet."}
        elif missing:
            res = {"is_error": True, "content": f"<tool_use_error>Error: No such tool available: {tool}"
                                                "</tool_use_error>"}
        elif i == fail_at:
            res = {"is_error": True, "content": fail_text}
        else:
            ts = f"{ts_base}.{i:06d}"
            res = {"is_error": False, "content": [{"type": "text", "text": json.dumps({
                "ok": True, "channel": channel, "ts": ts,
                "message_link": f"https://x.slack.com/archives/{channel}/p{ts.replace('.', '')}"})}]}
            landed += 1
        lines.append({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": tid, **res}]}})
        if res["is_error"]:
            break
    if answer is None:
        answer = {"ok": landed == len(messages), "ts": f"{ts_base}.000000" if landed else None, "posted": landed,
                  "permalink": None, "error": None if landed == len(messages) else "stopped"}
    lines.append({"type": "assistant", "message": {"content": [{"type": "text", "text": json.dumps(answer)}]}})
    lines.append({"type": "result", "is_error": is_error, "subtype": "error_during_execution" if is_error else "success",
                  "result": json.dumps(answer), "total_cost_usd": 0.02, "permission_denials": denials})
    return "\n".join(json.dumps(x) for x in lines)


def send_result(messages: list[dict], channel: str, **kw) -> dict:
    """What ``run_headless`` returns for that stream."""
    return swarm_autosend._result_json(send_stream(messages, channel, **kw))


def is_send(cmd: list[str]) -> bool:
    return cmd[cmd.index("--allowedTools") + 1] == swarm_autosend.send_allowlist()


class SendRunner:
    """A headless runner. Each send attempt takes the next entry of ``sends``
    (kwargs for `send_result`, or a ready dict such as a timeout's
    ``{"ok": False, ...}``); every read gets ``read``. Records every command."""

    def __init__(self, *sends, read: dict | None = None):
        self.sends, self.read, self.cmds = list(sends) or [{}], read, []

    def __call__(self, cmd, *, cwd, timeout=300):
        self.cmds.append(cmd)
        if is_send(cmd):
            swarm_autosend.check_send_cmd(cmd)
            spec = self.sends[min(len(self.send_cmds), len(self.sends)) - 1]
            if "ok" in spec:
                return dict(spec)
            channel, msgs = parse_send_cmd(cmd)
            return send_result(msgs, channel, **spec)
        assert all(t in cmd[cmd.index("--disallowedTools") + 1] for t in swarm_autosend.SEND_TOOLS)
        return dict(self.read or {"ok": True, "error": None, "ts": None, "permalink": None})

    @property
    def send_cmds(self):
        return [c for c in self.cmds if is_send(c)]

    @property
    def read_cmds(self):
        return [c for c in self.cmds if not is_send(c)]
