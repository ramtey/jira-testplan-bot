"""c5 step 2: send an approved Swarm fix brief by hand, and track Swarm's reply.

* ``--dry-run-send`` runs every check and prints the exact messages; it never
  claims or posts;
* a live send needs every ``before_send`` hold cleared (PII, plan notes,
  merged PR, steps + expected, bug ticket or ``--same-ticket``) and the target
  repo in ``SWARM_FIX_REPOS`` (the d3 opt-in); empty refuses every repo;
* the send claims the row under the n16 lock: a second send posts nothing;
* the tracker reads the thread (read tool only) and moves ``sent`` to
  ``pr_opened`` / ``declined`` / ``needs_human`` with a notification payload;
* nothing in the watcher or any sweep reaches the send.

Slack, Jira and GitHub are never reached: every runner and reader is a fake.
"""

from __future__ import annotations

import ast
import asyncio
import json
import sys
from pathlib import Path

import pytest
import typer
from typer.testing import CliRunner

from src.app.config import settings
from src.app.db.base import utcnow
from src.app.github_client import FileChange, PRDetails
from src.app.services import (swarm_autosend, swarm_fix_brief, swarm_fix_followup, swarm_fix_send, swarm_followup,
                              swarm_handoff)
from tests.swarm_send_fakes import CLAUDE_AI, PLUGIN, SendRunner, is_send, parse_send_cmd, send_result
from tests.test_swarm_fix_brief import OWN, FakeGitHub, _failed
from tests.test_uat_runs import db  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
CH = "D0FIXTEST"
FIX_PR = "https://github.com/acme/mobile-app/pull/99"
# A read of Swarm's DM with no open ⏳ (the swarm_marker gate).
CLEAR = {"ok": True, "self_user_id": "URAM", "messages": []}


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setattr(settings, "swarm_slack_channel", CH)
    monkeypatch.setattr(settings, "swarm_fix_repos", "mobile-app")
    monkeypatch.setattr(settings, "swarm_send_lease_minutes", 15)
    monkeypatch.setattr(settings, "swarm_followup_poll_minutes", 15)
    monkeypatch.setattr(settings, "swarm_followup_enabled", True)
    monkeypatch.setattr(settings, "github_orgs", ["acme"])
    monkeypatch.setattr(swarm_autosend, "SEND_RETRY_DELAY_S", 0)


class Runner:
    """A headless runner: records each command, 'posts' every message."""

    def __init__(self, read: dict | None = None, posted: int | None = None, delay: float = 0.0, tool: str = CLAUDE_AI):
        self.cmds, self.read, self.posted, self.delay, self.tool = [], read, posted, delay, tool

    def __call__(self, cmd, *, cwd, timeout=300):
        import time

        time.sleep(self.delay)
        self.cmds.append(cmd)
        if is_send(cmd):
            swarm_autosend.check_send_cmd(cmd)
            channel, msgs = parse_send_cmd(cmd)
            return send_result(msgs, channel, posts=self.posted, tool=self.tool, ts_base=1797000000)
        return self.read or {"ok": True, "parent_user_id": "URAM", "replies": []}

    def sends(self):
        return [c for c in self.cmds if is_send(c)]


def boom(*a, **k):
    raise AssertionError("reached a send path")


async def GOOD_PR(url):  # noqa: N802 — a fake read_fix_pr: a draft PR inside the budget
    return {"ok": True, "draft": True, "state": "open", "merged": False, "changed_files": 2, "additions": 20,
            "deletions": 4, "files": ["App/OrderScreen.swift", "Tests/OrderScreenTests.swift"],
            "files_complete": True}


async def _ready(db, monkeypatch, *, bug: bool = True, same_ticket: bool = False, github=None, **kw):  # noqa: F811
    run = await _failed(db, monkeypatch, **kw)
    if bug:
        await db["uat_bug_drafts"].insert_one({"_id": 1, "run_id": run.id, "case_id": "happy_path:0",
                                               "state": "filed", "jira_key": "SK-42", "title": "Order not saved"})
    [b] = await swarm_fix_brief.briefs(db, "SK-1", github=github or FakeGitHub(), same_ticket=same_ticket)
    saved = await swarm_fix_brief.save(db, b, evidence_dir=b["evidence_dir"])
    return b, saved


async def _in_testing(key):
    return "In Testing", "indeterminate"


def _gates(prep):
    return {g["gate"]: g["ok"] for g in prep["gates"]}


# ---------------------------------------------------------------------------
# --dry-run-send
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dry_run_send_prints_the_exact_messages_and_posts_nothing(db, monkeypatch, env):  # noqa: F811
    monkeypatch.setattr(swarm_autosend, "run_headless", boom)
    monkeypatch.setattr(swarm_handoff, "claim_send", boom)
    b, saved = await _ready(db, monkeypatch)
    prep = await swarm_fix_send.prepare(db, b, slack_read=CLEAR, row_id=saved["id"])
    assert prep["sendable"] is True, prep["gates"]
    text = swarm_fix_send.render(prep)
    assert "nothing claimed, nothing posted" in text and "a live --send would SEND." in text
    msgs = prep["messages"]
    assert len(msgs) >= 2 and all(m["text"].startswith("[agent] ") for m in msgs)
    assert all(len(m["text"]) <= swarm_autosend.SLACK_TEXT_LIMIT for m in msgs)
    top = msgs[0]["text"]
    assert top.startswith("[agent] *Swarm fix brief: SK-1*") and "in this thread as JSON" in top
    assert "attached" not in top
    for m in msgs:
        assert m["text"] in text  # printed exactly as it would post
    parts = [json.loads(m["text"].split("```json\n", 1)[1].rsplit("\n```", 1)[0]) for m in msgs[1:]]
    assert "dry_run" not in parts[0] and parts[0]["sections"] == "in the parts that follow, in order"
    sections = [s["section"] for p in parts[1:] for s in p["sections"]]
    assert sections[:3] == ["repro", "evidence", "likely_change"] and "likely_change_file" in sections
    row = await db[swarm_fix_brief.COLLECTION].find_one({"_id": saved["id"]})
    assert row["state"] == "draft" and "send_lease" not in row


# ---------------------------------------------------------------------------
# SWARM_FIX_REPOS
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_empty_allowlist_refuses_every_live_send(db, monkeypatch, env):  # noqa: F811
    monkeypatch.setattr(settings, "swarm_fix_repos", "")
    runner = Runner()
    b, saved = await _ready(db, monkeypatch)
    prep = await swarm_fix_send.prepare(db, b, slack_read=CLEAR, row_id=saved["id"])
    gate = next(g for g in prep["gates"] if g["gate"] == "repo_allowlist")
    assert gate["ok"] is False and "SWARM_FIX_REPOS is empty" in gate["detail"] and "plan item d3" in gate["detail"]
    assert prep["messages"]  # the dry run still shows them
    with pytest.raises(swarm_fix_send.SendRefused) as e:
        await swarm_fix_send.send_live(db, prep, cwd=".", runner=runner)
    assert "plan item d3" in e.value.message and runner.cmds == []
    assert (await db[swarm_fix_brief.COLLECTION].find_one({"_id": saved["id"]}))["state"] == "draft"


@pytest.mark.asyncio
async def test_a_repo_not_in_the_allowlist_is_refused_and_a_listed_one_sends(db, monkeypatch, env):  # noqa: F811
    monkeypatch.setattr(settings, "swarm_fix_repos", "web-app, forms-api")
    runner = Runner()
    b, saved = await _ready(db, monkeypatch)
    prep = await swarm_fix_send.prepare(db, b, slack_read=CLEAR, row_id=saved["id"])
    assert _gates(prep)["repo_allowlist"] is False
    assert "mobile-app not in SWARM_FIX_REPOS" in swarm_fix_send.render(prep)
    # A prep whose gates were forged to pass is still refused on the repo.
    forged = {**prep, "gates": [{**g, "ok": True} for g in prep["gates"]]}
    with pytest.raises(swarm_fix_send.SendRefused) as e:
        await swarm_fix_send.send_live(db, forged, cwd=".", runner=runner)
    assert e.value.code == "repo_not_allowlisted" and runner.cmds == []

    monkeypatch.setattr(settings, "swarm_fix_repos", "acme/mobile-app")  # owner/name form works too
    prep = await swarm_fix_send.prepare(db, b, slack_read=CLEAR, row_id=saved["id"])
    assert prep["sendable"] is True
    out = await swarm_fix_send.send_live(db, prep, cwd=".", runner=runner)
    assert out["sent"] is True and len(runner.sends()) == 1
    posted = json.loads(runner.sends()[0][2].split("Messages (JSON array): ", 1)[1])
    assert posted == prep["messages"] and posted[0]["text"].startswith("[agent] ")
    row = await db[swarm_fix_brief.COLLECTION].find_one({"_id": saved["id"]})
    assert row["state"] == "sent" and row["sent"]["ts"] == "1797000000.000000" and row["send_lease"] is None
    assert row["dry_run"] is False


# ---------------------------------------------------------------------------
# The send lock
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_claim_send_dedupes_two_sends_of_one_brief(db, monkeypatch, env):  # noqa: F811
    runner = Runner(delay=0.05)
    b, saved = await _ready(db, monkeypatch)
    prep = await swarm_fix_send.prepare(db, b, slack_read=CLEAR, row_id=saved["id"])
    one, two = await asyncio.gather(swarm_fix_send.send_live(db, prep, cwd=".", runner=runner),
                                    swarm_fix_send.send_live(db, prep, cwd=".", runner=runner))
    assert sorted([one["sent"], two["sent"]]) == [False, True]
    assert len(runner.sends()) == 1
    loser = one if not one["sent"] else two
    assert loser["claimed"] is False
    # A third try after the send: the row is sent, never draft again.
    again = await swarm_fix_send.send_live(db, prep, cwd=".", runner=runner)
    assert again["claimed"] is False and "sent" in again["error"] and len(runner.sends()) == 1
    # Re-running the builder leaves the sent row as it was sent.
    before = await db[swarm_fix_brief.COLLECTION].find_one({"_id": saved["id"]})
    [b2] = await swarm_fix_brief.briefs(db, "SK-1", github=FakeGitHub())
    res = await swarm_fix_brief.save(db, b2, evidence_dir=b2["evidence_dir"])
    assert res["locked"] == "sent"
    assert await db[swarm_fix_brief.COLLECTION].find_one({"_id": saved["id"]}) == before
    prep2 = await swarm_fix_send.prepare(db, b2, slack_read=CLEAR, row_id=saved["id"])
    assert _gates(prep2)["row_state"] is False


@pytest.mark.asyncio
async def test_a_failed_post_returns_the_brief_to_draft_and_a_partial_one_needs_a_person(db, monkeypatch, env):  # noqa: F811
    b, saved = await _ready(db, monkeypatch)
    prep = await swarm_fix_send.prepare(db, b, slack_read=CLEAR, row_id=saved["id"])
    runner = Runner(posted=0)
    out = await swarm_fix_send.send_live(db, prep, cwd=".", runner=runner)
    assert out["sent"] is False and len(runner.sends()) == 2  # nothing ran: one retry, then back to draft
    row = await db[swarm_fix_brief.COLLECTION].find_one({"_id": saved["id"]})
    assert row["state"] == "draft" and "retried once" in row["last_send_error"]
    out = await swarm_fix_send.send_live(db, prep, cwd=".", runner=Runner(posted=1))
    row = await db[swarm_fix_brief.COLLECTION].find_one({"_id": saved["id"]})
    assert out["sent"] is False and row["state"] == "needs_check" and "check the DM" in row["last_send_error"]


# ---------------------------------------------------------------------------
# --same-ticket
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_same_ticket_satisfies_the_bug_ticket_hold_and_is_recorded(db, monkeypatch, env):  # noqa: F811
    b, saved = await _ready(db, monkeypatch, bug=False)
    assert any("no bug ticket filed" in why for why in b["before_send"])
    prep = await swarm_fix_send.prepare(db, b, slack_read=CLEAR, row_id=saved["id"])
    assert prep["sendable"] is False and _gates(prep)["hold"] is False

    [b] = await swarm_fix_brief.briefs(db, "SK-1", github=FakeGitHub(), same_ticket=True)
    saved = await swarm_fix_brief.save(db, b, evidence_dir=b["evidence_dir"])
    assert b["before_send"] == [] and b["json"]["same_ticket"] is True
    assert "Same-ticket regression" in b["dm_text"] and "--same-ticket" in b["markdown"]
    row = await db[swarm_fix_brief.COLLECTION].find_one({"_id": saved["id"]})
    assert row["same_ticket"] is True and row["json"]["same_ticket"] is True
    prep = await swarm_fix_send.prepare(db, b, slack_read=CLEAR, row_id=saved["id"], same_ticket=True, read_status=_in_testing)
    assert prep["sendable"] is True and _gates(prep)["same_ticket_status"] is True

    async def done(key):
        return "Done", "done"

    async def offline(key):
        raise ConnectionError("vpn")
    prep = await swarm_fix_send.prepare(db, b, slack_read=CLEAR, row_id=saved["id"], same_ticket=True, read_status=done)
    assert _gates(prep)["same_ticket_status"] is False and prep["sendable"] is False
    prep = await swarm_fix_send.prepare(db, b, slack_read=CLEAR, row_id=saved["id"], same_ticket=True, read_status=offline)
    assert _gates(prep)["same_ticket_status"] is None and prep["sendable"] is False


# ---------------------------------------------------------------------------
# PII and internal notes
# ---------------------------------------------------------------------------


class LeakyGitHub(FakeGitHub):
    def __init__(self, line: str):
        super().__init__()
        self.line = line

    async def fetch_pr_details(self, url, include_patch=False, include_comments=True):
        return PRDetails(number=7, title="t", description=None, state="merged", merged=True, files_changed=[
            FileChange("App/OrderScreen.swift", "modified", 5, 1, 6, f"@@ -1,2 +1,2 @@\n+confirmation order save {self.line}"),
        ], total_additions=5, total_deletions=1, total_changes=6, comments=[])


@pytest.mark.asyncio
@pytest.mark.parametrize("line, hold", [("password: hunter22x", "PII scan"),
                                        ("// Untraced path, at risk via OrderStore", "internal plan notes")])
async def test_pii_or_internal_notes_refuse_the_send(db, monkeypatch, env, line, hold):  # noqa: F811
    runner = Runner()
    b, saved = await _ready(db, monkeypatch, github=LeakyGitHub(line))
    assert any(why.startswith(hold) for why in b["before_send"]), b["before_send"]
    prep = await swarm_fix_send.prepare(db, b, slack_read=CLEAR, row_id=saved["id"])
    assert prep["sendable"] is False and _gates(prep)["hold"] is False
    with pytest.raises(swarm_fix_send.SendRefused) as e:
        await swarm_fix_send.send_live(db, prep, cwd=".", runner=runner)
    assert hold in e.value.message and runner.cmds == []


# ---------------------------------------------------------------------------
# The CLI: --dry-run-send prints, --send refuses an empty allowlist
# ---------------------------------------------------------------------------


def _cli(monkeypatch):
    import src.cli.commands.swarm_fix_brief_cmd  # noqa: F401

    mod = sys.modules["src.cli.commands.swarm_fix_brief_cmd"]
    monkeypatch.setattr(mod, "_setup", lambda: None)
    app = typer.Typer()
    app.command()(mod.swarm_fix_brief_cmd)
    return app


def test_cli_dry_run_send_prints_and_send_refuses_without_the_d3_opt_in(db, monkeypatch, env):  # noqa: F811
    monkeypatch.setattr(settings, "swarm_fix_repos", "")
    monkeypatch.setattr(swarm_autosend, "run_headless", boom)
    monkeypatch.setattr(swarm_handoff, "claim_send", boom)
    asyncio.run(_ready(db, monkeypatch))
    app = _cli(monkeypatch)
    monkeypatch.setattr(sys.modules["src.cli.commands.swarm_fix_brief_cmd"], "_read_dm", lambda: CLEAR)
    res = CliRunner().invoke(app, ["SK-1", "--case", "happy_path:0", "--no-diff", "--dry-run-send"])
    assert res.exit_code == 0, res.output
    assert "Swarm fix-brief send DRY RUN" in res.output and "REFUSE (repo_allowlist)" in res.output
    assert "----- message 1/" in res.output and "[agent] *Swarm fix brief: SK-1*" in res.output
    res = CliRunner().invoke(app, ["SK-1", "--case", "happy_path:0", "--no-diff", "--send"])
    assert res.exit_code == swarm_fix_send_exit("EXIT_REFUSED"), res.output
    assert "SWARM_FIX_REPOS is empty" in res.output and "plan item d3" in res.output
    row = asyncio.run(db[swarm_fix_brief.COLLECTION].find_one({"ticket_key": "SK-1"}))
    assert row["state"] == "draft"
    res = CliRunner().invoke(app, ["SK-1", "--send", "--dry-run-send"])
    assert res.exit_code == 2


def swarm_fix_send_exit(name: str) -> int:
    return getattr(sys.modules["src.cli.commands.swarm_fix_brief_cmd"], name)


# ---------------------------------------------------------------------------
# Reply parsing (pure)
# ---------------------------------------------------------------------------

OURS = {"ts": "1797000000.000200", "user_id": "URAM", "text": f"[agent] SK-1-happy_path_0-fix-brief.json part 3/4 {OWN}"}


def _read(*texts, user="USWARM"):
    replies = [OURS] + [{"ts": f"1797000001.{i:06d}", "user_id": user, "text": t} for i, t in enumerate(texts)]
    return {"ok": True, "parent_user_id": "URAM", "replies": replies}


def test_a_fix_pr_link_moves_to_pr_opened_with_a_one_line_root_cause():
    p = swarm_fix_followup.parse_replies(_read(
        "Looking now 👀",
        f"Opened {FIX_PR}\nRoot cause: the save handler dropped the order id. Checked with the repro steps."),
        own_prs={OWN}, orgs={"acme"})
    assert p["state"] == "pr_opened" and p["fix_pr_url"] == FIX_PR
    assert p["root_cause"] == "the save handler dropped the order id."


def test_our_own_pr_links_and_other_orgs_are_not_a_fix_pr():
    p = swarm_fix_followup.parse_replies(_read(f"Starting from {OWN}, and see https://github.com/evil/x/pull/1"),
                                         own_prs={OWN}, orgs={"acme"})
    assert p["state"] is None and p["signal"] == "acked" and p["fix_pr_url"] is None


@pytest.mark.parametrize("text, state, signal", [
    ("I can't reproduce this on integ, so I won't open a PR.", "declined", "refused"),
    ("Declining: this is out of scope for an automated fix.", "declined", "refused"),
    ("Which account should I use for the integ login?", "needs_human", "question"),
    ("The app is right here: the expected result is wrong, the confirmation was removed on purpose.",
     "declined", "expected_wrong"),
    ("Working as intended per the new spec; not a bug.", "declined", "expected_wrong"),
])
def test_refusal_question_and_expected_is_wrong(text, state, signal):
    p = swarm_fix_followup.parse_replies(_read("On it", text), own_prs={OWN}, orgs={"acme"})
    assert (p["state"], p["signal"]) == (state, signal)
    assert p["reply"]["ts"] and p["fix_pr_url"] is None


@pytest.mark.parametrize("text", [
    # CodeRabbit 2026-12-23: this read as "working as intended" and closed the brief as declined.
    "The app is not working as intended. I am investigating the fix.",
    "It isn't working as intended, the save drops the id.",
    "That's not working as designed.",
    "It doesn't seem to be working as expected.",
    "Not by design: it is a bug in the save handler.",
    "I don't think the expected result is wrong.",
    "It is a bug, not a bug in the plan.",
    "I'm not declining this, still looking.",
    "It's not out of scope.",
    "Looking into it now.",
])
def test_negated_or_contradicted_declines_stay_open(text):
    p = swarm_fix_followup.parse_replies(_read(text), own_prs={OWN}, orgs={"acme"})
    assert p["state"] is None and p["signal"] == "working" and p["fix_pr_url"] is None


def test_a_newer_still_working_reply_outranks_an_older_decline():
    p = swarm_fix_followup.parse_replies(_read(
        "Working as intended, I think.", "Actually it is not working as intended; investigating the fix."),
        own_prs={OWN}, orgs={"acme"})
    assert p["state"] is None and p["signal"] == "working"


def test_ambiguous_replies_stay_undecided():
    p = swarm_fix_followup.parse_replies(_read("Looking now 👀", "Thanks, will take a look."),
                                         own_prs={OWN}, orgs={"acme"})
    assert p["state"] is None and p["signal"] == "acked"


def test_a_pr_link_wins_over_a_decline_or_a_negation():
    p = swarm_fix_followup.parse_replies(_read(
        "It is not working as intended; investigating.", f"Fixed in {FIX_PR}", "Working as intended now; not a bug."),
        own_prs={OWN}, orgs={"acme"})
    assert p["state"] == "pr_opened" and p["fix_pr_url"] == FIX_PR


@pytest.mark.parametrize("text, kind", [
    ("This is not a bug.", "expected_wrong"),
    ("Working as intended per the new spec; not a bug.", "expected_wrong"),
    ("Not sure about the rest, but it's working as designed.", "expected_wrong"),
    ("I can't reproduce this on integ, so I won't open a PR.", "refused"),
])
def test_plain_declines_still_decline(text, kind):
    assert swarm_fix_followup.classify(text) == kind


def test_no_reply_or_only_our_messages_is_nothing_yet():
    p = swarm_fix_followup.parse_replies({"ok": True, "parent_user_id": "URAM", "replies": [OURS]},
                                         own_prs={OWN}, orgs={"acme"})
    assert p["state"] is None and p["signal"] == "no_reply"


# ---------------------------------------------------------------------------
# The tracker on a sent row
# ---------------------------------------------------------------------------


async def _sent_row(db, monkeypatch):  # noqa: F811
    b, saved = await _ready(db, monkeypatch)
    prep = await swarm_fix_send.prepare(db, b, slack_read=CLEAR, row_id=saved["id"])
    await swarm_fix_send.send_live(db, prep, cwd=".", runner=Runner())
    return saved["id"]


@pytest.mark.asyncio
async def test_the_tracker_records_a_fix_pr_and_a_notification_read_only(db, monkeypatch, env):  # noqa: F811
    row_id = await _sent_row(db, monkeypatch)
    runner = Runner(read=_read(f"Fix PR: {FIX_PR} — root cause: order id dropped on save."))
    lines = await swarm_fix_followup.sweep(db, cwd=".", runner=runner, read_pr=GOOD_PR, notify=boom)
    assert len(lines) == 1 and "pr_opened" in lines[0]
    [cmd] = runner.cmds
    assert cmd[cmd.index("--allowedTools") + 1] == swarm_autosend.read_allowlist(swarm_fix_followup.THREAD_TOOL)
    assert swarm_autosend.SEND_TOOL in cmd[cmd.index("--disallowedTools") + 1]
    row = await db[swarm_fix_brief.COLLECTION].find_one({"_id": row_id})
    assert row["state"] == "pr_opened" and row["fix_pr_url"] == FIX_PR
    assert row["root_cause"] == "order id dropped on save."
    note = row["notification"]
    assert note["kind"] == "swarm_fix_reply" and note["fix_pr_url"] == FIX_PR and "Ram's review" in note["text"]
    assert row["pr_guard"]["verdict"] == "pass" and note["pr_guard"] == "pass" and "PR guard pass" in lines[0]
    assert await swarm_fix_followup.sweep(db, cwd=".", runner=runner, read_pr=boom, notify=boom) == []
    assert len(runner.cmds) == 1


@pytest.mark.asyncio
async def test_an_unreadable_thread_is_said_never_read_as_no_reply(db, monkeypatch, env):  # noqa: F811
    row_id = await _sent_row(db, monkeypatch)
    runner = Runner(read={"ok": False, "error": "MCP connect timeout"})
    [line] = await swarm_fix_followup.sweep(db, cwd=".", runner=runner)
    assert "not read" in line and "not 'no reply'" in line
    row = await db[swarm_fix_brief.COLLECTION].find_one({"_id": row_id})
    assert row["state"] == "sent" and row["followup"]["read_fails"] == 1


# ---------------------------------------------------------------------------
# Nothing in the watcher or any sweep reaches the send
# ---------------------------------------------------------------------------

SEND_ENTRY = "send_live"


def _tree(path: Path) -> ast.AST:
    return ast.parse(path.read_text())


def _names(tree: ast.AST) -> set[str]:
    out = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Name):
            out.add(n.id)
        elif isinstance(n, ast.Attribute):
            out.add(n.attr)
        elif isinstance(n, (ast.Import, ast.ImportFrom)):
            out.update(a.name.split(".")[-1] for a in n.names)
            if isinstance(n, ast.ImportFrom) and n.module:
                out.update(n.module.split("."))
    return out


def test_only_the_cli_send_flag_reaches_the_live_send():
    # The module that defines it aside, the CLI is the only code that names it.
    users = {str(p.relative_to(ROOT)) for p in (ROOT / "src").rglob("*.py")
             if p.name != "swarm_fix_send.py"
             and (SEND_ENTRY in _names(_tree(p)) or "swarm_fix_send" in _names(_tree(p)))}
    assert users == {"src/cli/commands/swarm_fix_brief_cmd.py"}, users
    # In the CLI, every call of send_live sits under an `if send ...:` branch.
    cli = _tree(ROOT / "src/cli/commands/swarm_fix_brief_cmd.py")
    calls = [n for n in ast.walk(cli) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
             and n.func.attr == SEND_ENTRY]
    guarded = [c for i in ast.walk(cli) if isinstance(i, ast.If) and "send" in _names(i.test)
               and not ({"dry_run_send"} & _names(i.test)) for c in ast.walk(i) if c in calls]
    assert calls and len(set(map(id, guarded))) == len(calls)


@pytest.mark.parametrize("rel", ["src/app/services/queue_watcher.py", "src/app/services/swarm_followup.py",
                                 "src/app/services/swarm_fix_followup.py", "src/cli/commands/watch_cmd.py"])
def test_the_watcher_and_sweeps_never_import_the_send(rel):
    names = _names(_tree(ROOT / rel))
    assert "swarm_fix_send" not in names and SEND_ENTRY not in names


@pytest.mark.asyncio
async def test_a_watcher_sweep_with_drafts_and_sent_briefs_never_sends(db, monkeypatch, env):  # noqa: F811
    monkeypatch.setattr(settings, "swarm_autosend_enabled", True)  # even with auto-send on
    sent_id = await _sent_row(db, monkeypatch)
    # A second failure on another case, left as a sendable draft.
    draft = {**(await db[swarm_fix_brief.COLLECTION].find_one({"_id": sent_id}))}
    draft.update({"_id": "SK-1:draft:happy_path:1", "case_id": "happy_path:1", "state": "draft", "sent": None,
                  "built_at": utcnow()})
    await db[swarm_fix_brief.COLLECTION].insert_one(draft)
    monkeypatch.setattr(swarm_fix_send, "send_live", boom)
    monkeypatch.setattr(swarm_handoff, "claim_send", boom)
    monkeypatch.setattr(swarm_fix_followup, "read_fix_pr", GOOD_PR)
    runner = Runner(read=_read(f"PR: {FIX_PR}"))
    lines = await swarm_followup.sweep(db, cwd=".", runner=runner)
    assert any("pr_opened" in line for line in lines)
    assert runner.sends() == []
    assert (await db[swarm_fix_brief.COLLECTION].find_one({"_id": draft["_id"]}))["state"] == "draft"


@pytest.mark.asyncio
async def test_a_brief_posts_on_the_plugin_twin_and_a_denied_twin_is_retried_once(db, monkeypatch, env):  # noqa: F811
    b, saved = await _ready(db, monkeypatch)
    prep = await swarm_fix_send.prepare(db, b, slack_read=CLEAR, row_id=saved["id"])
    runner = SendRunner({"denied": True, "tool": CLAUDE_AI}, {"tool": PLUGIN, "ts_base": 1797500000})
    out = await swarm_fix_send.send_live(db, prep, cwd=".", runner=runner)
    assert out["sent"] is True and len(runner.send_cmds) == 2 and not runner.read_cmds
    row = await db[swarm_fix_brief.COLLECTION].find_one({"_id": saved["id"]})
    assert row["state"] == "sent" and row["sent"]["ts"] == "1797500000.000000"


@pytest.mark.asyncio
async def test_an_uncertain_brief_post_is_settled_from_the_dm_never_resent(db, monkeypatch, env):  # noqa: F811
    b, saved = await _ready(db, monkeypatch)
    prep = await swarm_fix_send.prepare(db, b, slack_read=CLEAR, row_id=saved["id"])
    runner = SendRunner({"pending_at": 0}, read={"ok": True, "error": None, "ts": None, "permalink": None})
    out = await swarm_fix_send.send_live(db, prep, cwd=".", runner=runner)
    assert out["sent"] is False and len(runner.send_cmds) == 1 and len(runner.read_cmds) == 1
    assert "fix brief for case" in runner.read_cmds[0][2]
    row = await db[swarm_fix_brief.COLLECTION].find_one({"_id": saved["id"]})
    assert row["state"] == "needs_check" and "not re-sent" in row["last_send_error"]
