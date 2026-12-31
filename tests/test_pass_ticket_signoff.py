"""pass_ticket.py closes the bot's UAT run review itself (n34, retro Dec 17).

The pass-ticket skill script lives outside this repo
(``~/.claude/skills/pass-ticket/pass_ticket.py``), so this loads it by path:
``PASS_TICKET_SCRIPT`` if set, else that default; it skips when the file is
absent (the pre-push hook's clean env has no ~/.claude).

What it pins down:
- ``--dry-run`` never calls ``close_for_signoff`` with ``dry_run=False``;
- a deploy-check stop (exit 4) closes nothing;
- the checklist guard previews counting marks before any decision or Jira write;
- a fail-back previews outcome ``fail``;
- a preview failure stops (exit 8) before Jira.
"""
from __future__ import annotations

import asyncio
import importlib.machinery
import importlib.util
import os
import sys
import types
from pathlib import Path

import pytest

SCRIPT = Path(os.environ.get("PASS_TICKET_SCRIPT")
              or Path.home() / ".claude" / "skills" / "pass-ticket" / "pass_ticket.py")

pytestmark = pytest.mark.skipif(not SCRIPT.is_file(),
                                reason=f"pass-ticket script not found at {SCRIPT}")

DB = object()


class JiraReached(Exception):
    """The script got as far as Jira: every gate before it had passed."""


def _deploy(needs_confirmation: bool):
    async def check(key, step, envs):
        return {"needs_confirmation": needs_confirmation, "families": ["integ"],
                "step_label": "Ready for UAT", "lines": ["web: fix not on integ"] if needs_confirmation else [],
                "match": [], "notes": []}
    return check


@pytest.fixture
def run_script(monkeypatch, tmp_path):
    """Load the script with the bot's Jira, deploy check and DB faked, and
    return (run(argv) -> exit code, events)."""
    events: list[tuple] = []

    class FakeJira:
        def __init__(self, *a, **k):
            events.append(("jira",))
            raise JiraReached()

    app = types.ModuleType("app")
    jira_mod = types.ModuleType("app.jira_client")
    jira_mod.JiraClient = FakeJira
    deploy_mod = types.ModuleType("app.deploy_check")
    deploy_mod.check = _deploy(False)
    app.jira_client, app.deploy_check = jira_mod, deploy_mod
    for name, mod in {"app": app, "app.jira_client": jira_mod, "app.deploy_check": deploy_mod}.items():
        monkeypatch.setitem(sys.modules, name, mod)

    from src.app.db import mongo
    from src.app.services import uat_gap

    monkeypatch.setattr(mongo, "get_db", lambda: DB)

    state = {"close_error": None}

    async def close_for_signoff(db, *, ticket_key, outcome, source="pass-ticket", notes=None, dry_run=False):
        events.append(("close", outcome, dry_run))
        assert db is DB and source == "pass-ticket"
        if state["close_error"]:
            raise state["close_error"]
        return {"ticket_key": ticket_key, "outcome": outcome, "source": source, "dry_run": dry_run,
                "reviewer": {"kind": "human", "name": "QA", "email": "qa@example.test"},
                "closed": [{"run_id": 245, "revision": 2, "ticket_key": ticket_key, "plan_version": 3, "plan_live": True,
                            "counts": {"passed": 4, "failed": 0, "not_run": 1}}],
                "left_active": []}

    monkeypatch.setattr(uat_gap, "close_for_signoff", close_for_signoff)

    # An explicit loader: a backup copy (pass_ticket.py.bak-*) has no .py suffix.
    loader = importlib.machinery.SourceFileLoader("pass_ticket_under_test", str(SCRIPT))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    async def guard(key, *, no_marks_ok, reported, approving, db=None):
        events.append(("guard", approving))
        return state.get("guard_stop")

    monkeypatch.setattr(mod, "case_marks_guard", guard)
    monkeypatch.setenv("PASS_TICKET_CONFIRM", "1")
    note = tmp_path / "note.md"
    note.write_text("Issue: the save button does nothing.\nBuild/env: Integ\n")

    def run(*argv, deploy_warning=False, close_error=None, guard_stop=None):
        deploy_mod.check = _deploy(deploy_warning)
        state.update(close_error=close_error, guard_stop=guard_stop)
        monkeypatch.setattr(sys, "argv", ["pass_ticket.py", "--key", "SK-3466", "--assignee", "dev-1",
                                          "--note-file", str(note), *argv])
        try:
            return asyncio.run(mod.main())
        except JiraReached:
            return "jira"

    run.note = note
    return run, events


def test_dry_run_only_previews_the_close(run_script, capsys):
    run, events = run_script
    assert run("--target", "done", "--dry-run", guard_stop="NO CASE MARKS: 0 passed") == 0
    closes = [e for e in events if e[0] == "close"]
    assert closes == [("close", "pass", True)]
    assert ("jira",) not in events
    out = capsys.readouterr().out
    assert "uat run: would close run 245 on SK-3466" in out
    assert "A real run would stop here" in out


def test_dry_run_with_deploy_warning_never_closes_for_real(run_script):
    run, events = run_script
    assert run("--target", "uat", "--dry-run", deploy_warning=True) == 0
    assert all(e[2] is True for e in events if e[0] == "close")


def test_deploy_check_stop_closes_nothing(run_script, capsys):
    run, events = run_script
    assert run("--target", "uat", deploy_warning=True) == 4
    assert not [e for e in events if e[0] == "close"]
    assert "Stopped before any change" in capsys.readouterr().out


def test_real_pass_previews_and_guards_before_any_write(run_script, capsys):
    run, events = run_script
    assert run("--target", "done") == "jira"
    assert events == [("close", "pass", True), ("guard", {245}), ("jira",)]
    assert "uat run: would close run 245 on SK-3466 as reviewed by qa@example.test" in capsys.readouterr().out


def test_guard_stop_does_not_close_or_touch_jira(run_script, capsys):
    run, events = run_script
    assert run("--target", "uat", guard_stop="NO CASE MARKS: 0 passed") == 6
    assert events == [("close", "pass", True), ("guard", {245})]
    assert "Stopped before any change" in capsys.readouterr().out


def test_fail_back_previews_with_outcome_fail(run_script):
    run, events = run_script
    assert run("--target", "progress", "--reason", "save does nothing") == "jira"
    assert events == [("close", "fail", True), ("jira",)]


def test_close_failure_stops_before_jira(run_script, capsys):
    run, events = run_script
    assert run("--target", "done", close_error=RuntimeError("mongo down")) == 8
    assert ("jira",) not in events and not any(e[0] == "guard" for e in events)
    assert "UAT RUN NOT CLOSED" in capsys.readouterr().out


def test_no_run_awaiting_review_is_said(run_script, monkeypatch, capsys):
    run, events = run_script
    from src.app.services import uat_gap

    async def none_open(db, *, ticket_key, outcome, source="pass-ticket", notes=None, dry_run=False):
        events.append(("close", outcome, dry_run))
        return {"ticket_key": ticket_key, "outcome": outcome, "source": source, "dry_run": dry_run,
                "reviewer": {}, "closed": [], "left_active": [{"run_id": 246, "status": "running"}]}

    monkeypatch.setattr(uat_gap, "close_for_signoff", none_open)
    assert run("--target", "done") == "jira"
    out = capsys.readouterr().out
    assert "uat run: left alone: run 246 is running" in out
    assert "uat run: no run awaiting review on SK-3466; nothing would be closed" in out


# The fail back's results-message reason (SK-3480, Dec 18): --fail-reason wins;
# else the note's failure line, never its counts or run id; else the neutral line.
@pytest.mark.parametrize("argv,note,said", [
    (("--fail-reason", "Start filling ignores the new document."),
     "Result: 6 passed, 1 failed (run 267).\nIssue: something else", "Start filling ignores the new document."),
    (("--reason", "Old flag still works."), "Issue: x y z", "Old flag still works."),
    ((), "Result: 6 passed, 1 failed, 19 not run (run 267).\nFailure: Upload spins forever.",
     "Upload spins forever."),
    ((), "❌ QA Failed — back to In Progress\nResult: 6 passed, 1 failed, 19 not run (run 267).\n"
         "Build: 527004b\nEvidence: ~/x", "See QA notes on the ticket")])
def test_fail_reason_line(run_script, capsys, argv, note, said):
    run, events = run_script
    run.note.write_text(note)
    assert run("--target", "progress", "--dry-run", *argv) == 0
    out = capsys.readouterr().out
    assert f"results message reason: {said}\n" in out
    assert "passed" not in out.split("results message reason: ")[-1].splitlines()[0]


# SK-3414 (Dec 18): a normal one-sentence reason keeps its ending (cap 220);
# past the cap the script warns before anything changes.
def test_a_200_char_fail_reason_is_kept_whole_and_not_warned(run_script, capsys):
    run, _events = run_script
    run.note.write_text("Issue: x")
    reason = ("Mobile embedding doc Forms onboarding section is present but the sample snippet calls an "
              "endpoint that no longer exists, which the doc's own checklist says must be verified before release.")
    assert 180 < len(reason) <= 220
    assert run("--target", "progress", "--dry-run", "--fail-reason", reason) == 0
    out = capsys.readouterr().out
    assert f"results message reason: {reason}\n" in out and "WARNING" not in out


def test_a_fail_reason_past_the_cap_warns(run_script, capsys):
    run, _events = run_script
    run.note.write_text("Issue: x")
    assert run("--target", "progress", "--dry-run", "--fail-reason", "word " * 60) == 0
    out = capsys.readouterr().out
    assert "WARNING: --fail-reason is 299 chars" in out and "<= 180 chars" in out


def test_fail_reason_is_refused_on_a_pass(run_script):
    run, _events = run_script
    with pytest.raises(SystemExit):
        run("--target", "uat", "--fail-reason", "nope")
