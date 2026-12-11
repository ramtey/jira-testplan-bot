"""Escaped bugs per ticket (goal N4).

The rules are pinned on the wording real SK bugs use. Those bugs are written
with care and often say outright that the ticket they name did *not* cause
them ("Found while testing SK-3039. Not caused by that change.", "Already
there before the keyboard-arrows work in SK-1323"). The first dry run on
2026-12-10 counted every such mention as an escape: 39 escaped bugs, of
which 17 were denied by the bug itself and 4 were "round 2" follow-up work.
These tests use synthetic sentences in the same shapes.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timezone

import httpx
import pytest
from mongomock_motor import AsyncMongoMockClient

from src.app import escaped_bugs as eb
from src.app.config import settings
from src.app.db import mongo as db_mongo
from src.app.db.models.plan import PlanFormat
from src.app.db.models.run import RunStatus, RunType
from src.app.repositories import (
    case_result_repository,
    escaped_bug_repository,
    plan_repository,
    run_repository,
    user_repository,
)
from src.app.services import escaped_bugs as svc
from src.app.services.escaped_bugs_report import render
from src.app.services.progress_key import build_progress_key

KEYS = {"SK-1", "SK-2", "SK-3"}


def _history(at: str, frm: str, to: str, by: str = "QA") -> dict:
    return {"created": at, "author": {"displayName": by},
            "items": [{"field": "status", "fromString": frm, "toString": to}]}


QA = ["In Testing"]
OFF = ["Ready for UAT", "Ready for Release", "Done", "Closed"]


# --- Sign-off from the changelog ---------------------------------------------


def test_a_move_out_of_testing_is_a_sign_off_but_done_from_in_progress_is_not():
    hist = [
        _history("2026-10-02T10:00:00.000-0700", "In Progress", "In Testing"),
        _history("2026-10-03T10:00:00.000-0700", "In Testing", "Ready for UAT"),
        _history("2026-10-05T10:00:00.000-0700", "Ready for UAT", "In Progress"),
        _history("2026-10-06T10:00:00.000-0700", "In Progress", "Done"),
    ]
    offs = eb.signoffs(hist, QA, OFF)
    assert [o["to"] for o in offs] == ["Ready for UAT"]
    assert offs[0]["at"] == datetime(2026, 10, 3, 17, 0, tzinfo=timezone.utc)


def test_status_at_reads_the_last_move_before_the_moment():
    changes = eb.status_changes([
        _history("2026-10-02T10:00:00.000+0000", "In Progress", "In Testing"),
        _history("2026-10-03T10:00:00.000+0000", "In Testing", "Ready for UAT"),
    ])
    assert eb.status_at(changes, datetime(2026, 10, 1, tzinfo=timezone.utc)) == "In Progress"
    assert eb.status_at(changes, datetime(2026, 10, 4, tzinfo=timezone.utc)) == "Ready for UAT"


# --- Reading the bug's words -------------------------------------------------


def _kind(text: str, key: str = "SK-1") -> str | None:
    found = eb.key_mentions(text, KEYS).get(key)
    return found[0] if found else None


@pytest.mark.parametrize("text", [
    "Found while testing SK-1. Not caused by that change.",
    "Already there before the keyboard-arrows work in SK-1. Found while testing it.",
    "Found during SK-1 QA; not caused by it.",
    "Pre-existing: it reproduces on develop 589c83e, before SK-1, and those PRs didn't touch this screen.",
    "Not a regression: it's the same kind of issue as SK-1, but this sheet wasn't in scope.",
    "Already there before: not caused by SK-1 (PR #12), which fixed the field itself.",
])
def test_a_denial_next_to_the_key_rules_the_ticket_out(text):
    assert _kind(text) == eb.NEGATED


@pytest.mark.parametrize("text", [
    "Started when SK-1 added the app's own Done bar.",
    "Cause: the keyboard toolbar added in SK-1 leaves an invisible strip across the header.",
    "Not new: it has been there since the SDK upgrade (SK-1, PR #149), so production has it too.",
    "This is a regression from SK-1.",
])
def test_words_that_say_the_ticket_caused_it_are_causal(text):
    assert _kind(text) == eb.CAUSAL


def test_one_sentence_can_blame_one_key_and_clear_another():
    found = eb.key_mentions("Came in with the web reskin (SK-1); not caused by SK-2, where it was found.", KEYS)
    assert found["SK-1"][0] == eb.CAUSAL
    assert found["SK-2"][0] == eb.NEGATED


def test_follow_up_work_and_regression_testing_are_not_causes():
    assert _kind("Follows SK-1, which is Done.") == eb.FOLLOW_UP
    assert _kind("Remediate the remaining alerts (round 2) after SK-1.") == eb.FOLLOW_UP
    # "regression" as in regression *testing* says nothing about SK-1.
    assert _kind("Email validation from SK-1 still works. Found during the 2.16 release regression.") != eb.CAUSAL


def test_found_while_testing_and_bare_mentions():
    assert _kind("Found during the SK-1 deep dive. Narrated video attached.") == eb.FOUND_DURING
    assert _kind("Related: SK-1, SK-2.") == eb.BARE
    # "hasn't changed since SK-1" is a hint, not a claim.
    assert _kind("The screen hasn't changed since SK-1.") == eb.BARE


def test_a_key_inside_a_file_name_is_not_a_mention_but_a_slash_pair_is():
    assert eb.key_mentions("Upload SK-1-QA-upload.pdf to the file.", KEYS) == {}
    found = eb.key_mentions("Before SK-1/SK-2, logout cleared nothing.", KEYS)
    assert set(found) == {"SK-1", "SK-2"}


# --- Signals and confidence --------------------------------------------------


def _bug(**kw) -> dict:
    base = {"key": "SK-9", "summary": "Something breaks", "text": "", "issuelinks": [], "parent_key": None}
    base.update(kw)
    return base


def _relates(key: str) -> dict:
    return {"type": {"name": "Relates", "inward": "relates to", "outward": "relates to"},
            "outwardIssue": {"key": key}}


def test_a_caused_by_fix_link_is_high_and_a_relates_link_is_medium():
    caused = {"type": {"name": "Defect in fix", "inward": "is caused by fix for", "outward": "fix caused"},
              "inwardIssue": {"key": "SK-1"}}
    sigs = eb.link_signals(_bug(issuelinks=[caused, _relates("SK-2")]), KEYS)
    assert eb.confidence(sigs["SK-1"]) == eb.HIGH
    assert eb.confidence(sigs["SK-2"]) == eb.MEDIUM


def test_the_bugs_own_fix_caused_link_points_the_other_way_and_is_ignored():
    fix_caused = {"type": {"name": "Defect in fix", "inward": "is caused by fix for", "outward": "fix caused"},
                  "outwardIssue": {"key": "SK-1"}}
    assert eb.link_signals(_bug(issuelinks=[fix_caused]), KEYS) == {}


def test_a_relates_link_and_a_mention_are_one_source_not_two():
    sigs = eb.link_signals(_bug(issuelinks=[_relates("SK-1")], text="Found during the SK-1 deep dive."), KEYS)
    assert eb.confidence(sigs["SK-1"]) == eb.MEDIUM


def test_a_persons_link_agreeing_with_bug_lens_is_high():
    sigs = eb.link_signals(_bug(issuelinks=[_relates("SK-1")]), KEYS,
                           bug_lens=[{"ticket": "SK-1", "reason": "Bug Lens blamed a.ts:3 on x/y#5"}])
    assert eb.confidence(sigs["SK-1"]) == eb.HIGH


def test_a_denial_rules_out_a_relates_link_but_not_a_caused_by_link():
    denied = "Found while testing SK-1. Not caused by that change."
    sigs = eb.link_signals(_bug(issuelinks=[_relates("SK-1")], text=denied), KEYS)
    assert eb.confidence(sigs["SK-1"]) == eb.RULED_OUT
    caused = {"type": {"inward": "is caused by"}, "inwardIssue": {"key": "SK-1"}}
    sigs = eb.link_signals(_bug(issuelinks=[caused], text=denied), KEYS)
    assert eb.confidence(sigs["SK-1"]) == eb.HIGH


def test_a_bare_mention_in_a_comment_is_only_possible():
    sigs = eb.link_signals(_bug(), KEYS, comment_texts=["Still held under SK-1 for web."])
    assert "SK-1" not in sigs  # follow-up wording
    sigs = eb.link_signals(_bug(), KEYS, comment_texts=["See SK-1 for the screen."])
    assert eb.confidence(sigs["SK-1"]) == eb.LOW


def test_a_bug_never_links_to_itself_or_to_a_ticket_outside_the_window():
    sigs = eb.link_signals(_bug(key="SK-1", text="Regression from SK-1 and from SK-77."), KEYS)
    assert sigs == {}


# --- Where it was found ------------------------------------------------------


def test_where_found_prefers_the_bugs_words_then_the_tickets_status():
    assert eb.found_in("Repro on Integ, build 77", "Done", None)[0] == "UAT"
    assert eb.found_in("Customers report it in production", "Ready for UAT", None)[0] == "prod"
    assert eb.found_in("No env named", "Ready for Release", None)[0] == "staging"
    env, why = eb.found_in("Seen on integ and in prod", "Ready for UAT", None)
    assert env == "UAT" and "mentions" in why
    env, why = eb.found_in("", "In Progress", "Done")
    assert env == "prod" and "back in In Progress" in why
    assert eb.found_in("", "In Progress", None)[0] == "unknown"


# --- Plan coverage by text ---------------------------------------------------

CASES = [
    {"id": "happy_path:0", "title": "Typing an amount into the purchase price money field formats it",
     "case": {"steps": ["Click the purchase price field", "Type 250000"], "expected": "Shows $250,000"}},
    {"id": "edge_cases:0", "title": "Folder rename rejects an empty name",
     "case": {"steps": ["Rename a folder to blank"], "expected": "An error shows"}},
    {"id": "edge_cases:1", "title": "Recent activity lists the newest estimate first",
     "case": {"steps": ["Save two estimates"], "expected": "Newest on top"}},
]


def test_a_clear_text_match_and_a_clear_gap_need_no_model():
    ranked = eb.rank_cases("Typing into the purchase price money field adds an extra zero: 250000 shows $2,500,000",
                           CASES)
    decision, case, _ = eb.text_decision(ranked)
    assert decision == "match" and case["id"] == "happy_path:0"
    decision, case, _ = eb.text_decision(eb.rank_cases("Voice assistant orb clipped under the header", CASES))
    assert decision == eb.GAP and case is None


def test_a_bug_template_boilerplate_is_dropped():
    text = "Steps to Reproduce (Clear steps on how to reproduce the issue)\nTap Save\nBug Score (Score & explain the math)"
    assert eb.clean_bug_text(text) == "Tap Save"


def test_a_matched_cases_result_names_the_outcome():
    assert eb.outcome_for_case("passed", True) == eb.CASE_PASSED
    assert eb.outcome_for_case("failed", True) == eb.CASE_FAILED
    assert eb.outcome_for_case("not_run", True) == eb.CASE_NOT_RUN
    assert eb.outcome_for_case(None, True) == eb.CASE_NOT_RUN  # others marked, this one skipped
    assert eb.outcome_for_case(None, False) == eb.CASE_UNMARKED  # nothing in the bot: can't say not run


def test_the_summary_counts_each_bug_once_and_leaves_low_and_ruled_out_links_out():
    links = [
        {"bug_key": "SK-9", "ticket_key": "SK-1", "confidence": eb.HIGH, "signoff_at": "2026-10-03",
         "days_to_escape": 4.0, "found_in": "UAT", "coverage": {"outcome": eb.CASE_PASSED}},
        {"bug_key": "SK-9", "ticket_key": "SK-2", "confidence": eb.MEDIUM, "signoff_at": "2026-10-04",
         "days_to_escape": 3.0, "found_in": "UAT", "coverage": {"outcome": eb.GAP}},
        {"bug_key": "SK-8", "ticket_key": "SK-2", "confidence": eb.MEDIUM, "signoff_at": "2026-10-04",
         "days_to_escape": 10.0, "found_in": "prod", "coverage": {"outcome": eb.GAP}},
        {"bug_key": "SK-7", "ticket_key": "SK-3", "confidence": eb.LOW, "signoff_at": "2026-10-04",
         "days_to_escape": 1.0, "found_in": "prod"},
        {"bug_key": "SK-6", "ticket_key": "SK-3", "confidence": eb.RULED_OUT, "signoff_at": "2026-10-04",
         "days_to_escape": 1.0, "found_in": "prod"},
    ]
    s = eb.summarize(links, signed_off_tickets=10)
    assert s["escaped_bugs"] == 2
    assert s["tickets_with_escape"] == 2 and s["escape_rate_pct"] == 20.0
    assert s["escaped_bugs_per_ticket"] == 0.2
    assert s["missed_pct"] == 50.0 and s["gap_pct"] == 50.0 and s["had_case_pct"] == 50.0
    assert s["median_days_to_escape"] == 7.0
    assert s["possible_links"] == 1 and s["ruled_out_links"] == 1
    assert s["found_in"] == {"UAT": 1, "prod": 1}


# --- Bug Lens → ticket, by the f744ab0 rule ----------------------------------


class _FakeGH:
    def __init__(self, branches):
        self.branches = branches

    async def branch(self, repo, number):
        return self.branches.get((repo, number))


@pytest.mark.asyncio
async def test_bug_lens_blame_maps_to_a_ticket_only_through_a_tagged_branch_or_title(monkeypatch):
    monkeypatch.setattr(settings, "watch_projects", ["SK"])
    entries = [
        {"repo": "org/app", "pr_number": 5, "pr_title": "SK-1 feat: add the bar", "path": "a.ts", "line": 3},
        {"repo": "org/app", "pr_number": 6, "pr_title": "chore: bump deps", "path": "b.ts", "line": 9},
        {"repo": "org/app", "pr_number": 7, "pr_title": "fix: mentions SK-2 mid-title", "path": "c.ts", "line": 1},
        {"repo": "org/app", "pr_number": 8, "pr_title": "SK-3 fix", "blamed_own_fix": True},
    ]
    rows, unread = await svc.map_bug_lens(entries, KEYS, "SK", _FakeGH({("org/app", 6): "feat/SK-2-thing"}))
    assert sorted(r["ticket"] for r in rows) == ["SK-1", "SK-2"]
    assert any("title starts with SK-1" in r["reason"] for r in rows)
    assert any("branch starts with SK-2" in r["reason"] for r in rows)
    assert unread == ["branch of org/app#7 (Bug Lens blame)"]


# --- A whole run against an in-memory Mongo ----------------------------------


@pytest.fixture
def db(monkeypatch):
    client = AsyncMongoMockClient()
    database = client["testplan_test"]
    monkeypatch.setattr(db_mongo, "_client", client)
    monkeypatch.setattr(db_mongo, "_db", database)
    monkeypatch.setattr(db_mongo, "_supports_transactions", False)
    monkeypatch.setattr(settings, "jira_url", "https://example.atlassian.net")
    monkeypatch.setattr(settings, "escaped_bug_qa_statuses", QA)
    monkeypatch.setattr(settings, "escaped_bug_signoff_statuses", OFF)
    return database


BODY = {
    "happy_path": [{"title": "Typing an amount into the purchase price money field formats it",
                    "steps": ["Click the purchase price field", "Type 250000"], "expected": "Shows $250,000"}],
    "edge_cases": [{"title": "Folder rename rejects an empty name", "steps": ["Rename to blank"],
                    "expected": "Error"}],
    "integration_tests": [],
    "regression_checklist": [],
}


async def _live_plan(db, key="SK-1"):
    user = await user_repository.get_or_create_by_email(db, email="svc@example.com")
    run = await run_repository.create(db, user_id=user.id, run_type=RunType.test_plan, ticket_keys=[key],
                                      model="m", llm_provider="claude", status=RunStatus.ok)
    plan = await plan_repository.save_with_cases(db, run_id=run.id, format=PlanFormat.json,
                                                 body=json.dumps(BODY), cases=[])
    await plan_repository.mark_plan_posted_to_jira(db, plan_id=plan.id, ticket_key=key, jira_comment_id="100")
    return plan


class _FakeReader:
    def __init__(self, tickets, bugs):
        self.tickets, self.bugs = tickets, bugs

    async def search(self, jql, fields, *, expand=None, limit=2000):
        return self.bugs if "issuetype in" in jql else self.tickets

    async def changelog(self, key):
        raise AssertionError("search already carried the whole changelog")

    async def dev_prs(self, issue_id):
        return []


def _ticket(key, signoff_at):
    return {"key": key, "id": key, "fields": {"summary": f"Ticket {key}", "issuetype": {"name": "Story"},
                                              "status": {"name": "Ready for UAT"}},
            "changelog": {"total": 2, "histories": [
                _history("2026-10-01T09:00:00.000+0000", "Ready To Test", "In Testing"),
                _history(signoff_at, "In Testing", "Ready for UAT")]}}


def _bug_issue(key, created, summary, description, links=()):
    return {"key": key, "id": key, "fields": {
        "summary": summary, "created": created, "status": {"name": "To Do"},
        "description": {"type": "doc", "version": 1, "content": [
            {"type": "paragraph", "content": [{"type": "text", "text": description}]}]},
        "issuelinks": list(links), "labels": [], "comment": {"total": 0, "comments": []},
        "reporter": {"displayName": "Tester"}}}


@pytest.mark.asyncio
async def test_a_run_links_times_and_checks_the_plan_without_the_model(db):
    plan = await _live_plan(db, "SK-1")
    await case_result_repository.record(
        db, progress_key=build_progress_key(["SK-1"], plan.body), plan_id=plan.id, case_id="happy_path:0",
        status="passed", actor={"kind": "human"}, source="ui")
    reader = _FakeReader(
        tickets=[_ticket("SK-1", "2026-10-03T12:00:00.000+0000"), _ticket("SK-2", "2026-10-03T12:00:00.000+0000")],
        bugs=[
            _bug_issue("SK-9", "2026-10-07T12:00:00.000+0000",
                       "Typing into the purchase price money field adds an extra zero",
                       "Found during the SK-1 deep dive on Integ. Type 250000 and it shows $2,500,000.",
                       [_relates("SK-1")]),
            # Filed before SK-2 left QA: QA found it, not an escape.
            _bug_issue("SK-8", "2026-10-02T12:00:00.000+0000", "Folder rename crashes", "Found while testing SK-2."),
            # Denied by its own words.
            _bug_issue("SK-7", "2026-10-08T12:00:00.000+0000", "Tabs overlap",
                       "Found while testing SK-2. Not caused by that change."),
        ])
    out = await svc.collect(project="SK", since=date(2026, 10, 1), db=db, reader=reader,
                            use_model=False, use_github=False)
    links = {(x["bug_key"], x["ticket_key"]): x for x in out["links"]}
    assert set(links) == {("SK-9", "SK-1"), ("SK-7", "SK-2")}
    hit = links[("SK-9", "SK-1")]
    assert hit["confidence"] == eb.MEDIUM
    assert hit["days_to_escape"] == 4.0
    assert hit["found_in"] == "UAT"
    assert hit["coverage"]["outcome"] == eb.CASE_PASSED
    assert hit["coverage"]["case_id"] == "happy_path:0" and hit["coverage"]["method"] == "text"
    assert hit["coverage"]["plan_source"] == "live"
    assert links[("SK-7", "SK-2")]["confidence"] == eb.RULED_OUT
    assert out["run"]["counts"]["links_dropped_found_before_signoff"] == 1
    s = out["run"]["summary"]
    assert s["escaped_bugs"] == 1 and s["signed_off_tickets"] == 2 and s["missed_pct"] == 100.0


class _BrokenModel:
    async def _post_messages(self, payload, **kw):
        raise RuntimeError("overloaded")


@pytest.mark.asyncio
async def test_a_failed_model_call_is_undecided_never_a_gap(db):
    await _live_plan(db, "SK-1")
    bug = {"key": "SK-9", "summary": "Rename dialog title misaligned on the summary card", "text": ""}
    budget = {"left": 3, "cost_usd": 0.0}
    cov = await svc.coverage(db, bug, "SK-1", model_budget=budget, llm=_BrokenModel(), plan_cache={})
    assert cov["outcome"] == eb.UNDECIDED and cov["method"] == "model_failed"
    assert budget["left"] == 2


@pytest.mark.asyncio
async def test_a_ticket_with_no_stored_plan_says_so(db):
    cov = await svc.coverage(db, {"key": "SK-9", "summary": "x", "text": ""}, "SK-5",
                             model_budget={"left": 0, "cost_usd": 0.0}, plan_cache={})
    assert cov["outcome"] == eb.NO_PLAN


class _Model:
    def __init__(self, answer):
        self.answer = answer

    async def _post_messages(self, payload, **kw):
        return {"model": "claude-haiku-5-5", "usage": {},
                "content": [{"type": "tool_use", "name": "report_match", "input": self.answer}]}


@pytest.mark.asyncio
async def test_the_model_decides_only_the_unclear_middle_and_says_so(db):
    await _live_plan(db, "SK-1")
    bug = {"key": "SK-9", "summary": "Rename dialog title misaligned on the summary card", "text": ""}
    cov = await svc.coverage(db, bug, "SK-1", model_budget={"left": 1, "cost_usd": 0.0},
                             llm=_Model({"verdict": "match", "case_id": "edge_cases:0", "reason": "same rename"}),
                             plan_cache={})
    assert cov["method"] == "model" and cov["case_id"] == "edge_cases:0"
    assert cov["outcome"] == eb.CASE_UNMARKED  # nothing marked in the bot for this plan


# --- Report, storage, API ----------------------------------------------------


def _run_doc(links, run_id="20261210T000000Z", created=datetime(2026, 12, 10, tzinfo=timezone.utc)):
    return {"_id": run_id, "project": "SK", "since": "2026-10-01", "until": None, "created_at": created,
            "params": {"qa_statuses": QA, "signoff_statuses": OFF},
            "summary": eb.summarize(links, 2),
            "counts": {"tickets_signed_off": 2, "bugs_read": 3, "links_dropped_found_before_signoff": 1,
                       "model_calls": 0, "model_cost_usd": 0.0, "github_calls": 0},
            "unread": ["dev-panel PRs of SK-4"], "notes": [], "tickets": [{"key": "SK-1"}]}


LINK = {"bug_key": "SK-9", "bug_summary": "Extra zero", "bug_created": "2026-10-07T12:00:00+00:00",
        "bug_status": "To Do", "bug_reporter": "Tester", "ticket_key": "SK-1", "ticket_summary": "Money field",
        "signoff_at": "2026-10-03T12:00:00+00:00", "signoff_to": "Ready for UAT", "signoff_by": "QA",
        "days_to_escape": 4.0, "found_in": "UAT", "found_in_reason": 'the bug says "Integ"',
        "signals": [{"kind": "jira_link", "strength": "medium", "reason": 'Jira link: bug "relates to" SK-1'}],
        "confidence": "medium", "coverage": {"outcome": eb.CASE_PASSED, "case_id": "happy_path:0",
                                             "case_title": "Money", "plan_id": 1, "plan_version": 1,
                                             "plan_source": "live", "method": "text", "reason": "overlap"}}


def test_the_report_leads_with_numbers_and_links_every_key(monkeypatch):
    monkeypatch.setattr(settings, "jira_url", "https://example.atlassian.net")
    md = render(_run_doc([LINK]), [LINK])
    assert md.startswith("# Escaped bugs: SK, tickets signed off 2026-10-01 to 2026-12-10")
    assert "| Escaped bugs (high + medium) | 1 |" in md
    assert "| Escape rate (tickets with at least one escaped bug) | 50.0% (1 of 2) |" in md
    assert "[SK-9](https://example.atlassian.net/browse/SK-9)" in md
    assert "plan had a case, marked passed (missed)" in md
    assert "Could not read: dev-panel PRs of [SK-4]" in md


@pytest.mark.asyncio
async def test_runs_are_kept_side_by_side_and_served_by_the_api(db):
    from src.app import main

    older = _run_doc([], run_id="20261203T000000Z", created=datetime(2026, 12, 3, tzinfo=timezone.utc))
    await escaped_bug_repository.save_run(db, {**older, "report_markdown": "# old"}, [])
    newer = _run_doc([LINK])
    newer["report_markdown"] = render(newer, [LINK], previous=older)
    assert "(+1 vs last run)" in newer["report_markdown"]
    await escaped_bug_repository.save_run(db, newer, [LINK])

    api = httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test")
    runs = (await api.get("/escaped-bugs/runs?project=SK")).json()["runs"]
    assert [r["_id"] for r in runs] == ["20261210T000000Z", "20261203T000000Z"]
    assert "report_markdown" not in runs[0]
    latest = (await api.get("/escaped-bugs/runs/latest?project=SK")).json()
    assert latest["links"][0]["bug_key"] == "SK-9"
    md = await api.get("/escaped-bugs/runs/20261210T000000Z/report.md")
    assert md.status_code == 200 and md.text.startswith("# Escaped bugs")
    ticket = (await api.get("/escaped-bugs/tickets/SK-1")).json()
    assert ticket["in_window"] and ticket["links"][0]["bug_key"] == "SK-9"
    assert (await api.get("/escaped-bugs/runs/nope")).status_code == 404


class _PRReader(_FakeReader):
    def __init__(self, tickets, bugs, prs):
        super().__init__(tickets, bugs)
        self.prs = prs

    async def dev_prs(self, issue_id):
        return self.prs.get(issue_id, [])


class _Files:
    exhausted = False
    budget = 10
    calls = 0

    def __init__(self, files):
        self.map = files

    async def remaining(self):
        return 5000

    async def files(self, repo, number):
        return self.map.get((repo, number))

    async def branch(self, repo, number):
        return None


def _pr(repo, number, title, branch=""):
    return {"url": f"https://github.com/{repo}/pull/{number}", "title": title, "branch": branch,
            "repo": repo, "number": number, "status": "MERGED"}


@pytest.mark.asyncio
async def test_file_overlap_is_only_a_possible_link_from_the_bugs_own_fix(db):
    reader = _PRReader(
        tickets=[_ticket("SK-1", "2026-10-03T12:00:00.000+0000"), _ticket("SK-2", "2026-10-03T12:00:00.000+0000")],
        bugs=[_bug_issue("SK-9", "2026-10-07T12:00:00.000+0000", "Chips lose focus", "No ticket named."),
              _bug_issue("SK-8", "2026-10-07T12:00:00.000+0000", "Header clipped", "No ticket named.")],
        prs={
            "SK-1": [_pr("org/app", 10, "SK-1 feat: chips")],
            "SK-2": [_pr("org/app", 11, "SK-2 feat: header")],
            # SK-9's own fix shares two files with SK-1's PR; an untagged PR is ignored.
            "SK-9": [_pr("org/app", 20, "fix: chips focus", "bug/SK-9-focus"), _pr("org/app", 21, "chore: x")],
            # SK-8's fix shares one hot file out of five with SK-2's PR: not enough.
            "SK-8": [_pr("org/app", 22, "SK-8 fix header")],
        })
    gh = _Files({
        ("org/app", 10): ["src/chips.tsx", "src/chips.css", "package-lock.json"],
        ("org/app", 11): ["src/App.tsx", "src/header.tsx"],
        ("org/app", 20): ["src/chips.tsx", "src/chips.css", "package-lock.json"],
        ("org/app", 21): ["src/chips.tsx"],
        ("org/app", 22): ["src/App.tsx", "src/a.ts", "src/b.ts", "src/c.ts", "src/d.ts"],
    })
    out = await svc.collect(project="SK", since=date(2026, 10, 1), db=db, reader=reader,
                            use_model=False, gh=gh)
    assert [(x["bug_key"], x["ticket_key"], x["confidence"]) for x in out["links"]] == [("SK-9", "SK-1", eb.LOW)]
    assert "src/chips.css, src/chips.tsx" in out["links"][0]["signals"][0]["reason"]
    assert out["run"]["summary"]["escaped_bugs"] == 0 and out["run"]["summary"]["possible_links"] == 1


def test_shared_docs_and_agent_config_are_not_overlap():
    a = ["docs/threat-model.md", ".codex/agent.md", ".agents/skills/x/ref.md", "README.md", "src/a.ts", "yarn.lock"]
    assert eb.meaningful_overlap(a, a) == ["src/a.ts"]


def test_a_bare_mention_is_only_possible_when_the_bug_places_itself_elsewhere():
    # The 2026-12-10 spot check: "SK-3025 iPhone Duo simulator" named a test
    # device, while the bug said it was found during (and not caused by) SK-3189.
    text = ("Every time, SK-1 iPhone Duo simulator, iOS 27.1.\n\n"
            "Not caused by SK-50. Found during SK-50 QA (case edge_cases:0).")
    sigs = eb.link_signals(_bug(text=text), KEYS)
    assert eb.confidence(sigs["SK-1"]) == eb.LOW
    assert "places itself on SK-50" in sigs["SK-1"][0]["reason"]
    # With no such placement, the same bare mention stays medium.
    sigs = eb.link_signals(_bug(text="Every time, SK-1 iPhone Duo simulator, iOS 27.1."), KEYS)
    assert eb.confidence(sigs["SK-1"]) == eb.MEDIUM


# --- Handoff tickets are not escape sources ------------------------------------

_HANDOFF = dict(handoff_labels=["qa-handoff", "design-review"],
                handoff_keywords=["qa handoff", "design review handoff", "integration qa"],
                exclude_keys=["SK-77"])


def test_handoff_rule_catches_the_real_handoff_but_not_feature_tickets():
    why = eb.handoff_reason("SK-3071", "Agent Calculator web reskin: integration QA and design review handoff",
                            [], **_HANDOFF)
    assert why == 'summary says "design review handoff"'
    assert "integration qa" in eb.handoff_reason(
        "SK-1", "Integration QA pass for the reskin", [], **_HANDOFF)
    assert eb.handoff_reason("SK-1", "Review: Design-Review Handoff notes", [], **_HANDOFF)  # case-insensitive
    assert "label" in eb.handoff_reason("SK-1", "Anything", ["QA-Handoff"], **_HANDOFF)
    assert "ESCAPED_BUG_EXCLUDE_KEYS" in eb.handoff_reason("sk-77", "Anything", [], **_HANDOFF)
    # Product tickets that merely say "handoff" are features, not QA handoffs.
    assert eb.handoff_reason("SK-2599", "[Envelope Service] Hand-off signing sessions", [], **_HANDOFF) is None
    assert eb.handoff_reason("SK-3038", "iOS: require owner re-authentication after in-person signing handoff",
                             [], **_HANDOFF) is None
    assert eb.handoff_reason("SK-3325", "Forms background-load opens any page", ["security"], **_HANDOFF) is None
    # A phrase must stand alone, not sit inside another word.
    assert eb.handoff_reason("SK-1", "Disintegration QAs", [], **_HANDOFF) is None


@pytest.mark.asyncio
async def test_a_handoff_ticket_leaves_every_number_and_its_bugs_are_not_moved(db, monkeypatch):
    monkeypatch.setattr(settings, "escaped_bug_handoff_labels", ["qa-handoff"])
    monkeypatch.setattr(settings, "escaped_bug_handoff_keywords", ["integration qa"])
    monkeypatch.setattr(settings, "escaped_bug_exclude_keys", [])
    handoff = _ticket("SK-5", "2026-10-03T12:00:00.000+0000")
    handoff["fields"]["summary"] = "Web reskin: integration QA and design review handoff"
    reader = _FakeReader(
        tickets=[_ticket("SK-1", "2026-10-03T12:00:00.000+0000"), handoff],
        bugs=[
            # Only the handoff: set aside, not re-attributed.
            _bug_issue("SK-9", "2026-10-07T12:00:00.000+0000", "Chip colour wrong", "Found in review.",
                       [_relates("SK-5")]),
            # The handoff and a real ticket: counted under the real ticket only.
            _bug_issue("SK-10", "2026-10-08T12:00:00.000+0000", "Header spacing off", "Seen on staging.",
                       [_relates("SK-5"), _relates("SK-1")]),
            # Filed before the handoff's sign-off: not an escape, so not "set aside" either.
            _bug_issue("SK-11", "2026-10-02T12:00:00.000+0000", "Old", "x", [_relates("SK-5")]),
        ])
    out = await svc.collect(project="SK", since=date(2026, 10, 1), db=db, reader=reader,
                            use_model=False, use_github=False)
    run = out["run"]
    assert {(x["bug_key"], x["ticket_key"]) for x in out["links"]} == {("SK-10", "SK-1")}
    assert run["summary"]["signed_off_tickets"] == 1 and run["summary"]["escaped_bugs"] == 1
    assert [t["key"] for t in run["tickets"]] == ["SK-1"]
    (ex,) = run["excluded_tickets"]
    assert ex["key"] == "SK-5" and "integration qa" in ex["reason"]
    assert [(b["bug_key"], b["counted_under_another_ticket"]) for b in ex["bugs_set_aside"]] == [
        ("SK-10", True), ("SK-9", False)]
    assert run["counts"]["excluded_handoff_tickets"] == 1 and run["counts"]["bugs_set_aside"] == 2
    md = render(run, out["links"])
    assert "## Excluded handoff tickets (1)" in md
    assert "SK-5](https://example.atlassian.net/browse/SK-5)" in md and "2 bug(s) set aside" in md


@pytest.mark.asyncio
async def test_a_label_excludes_and_the_report_notes_when_last_run_counted_handoffs(db, monkeypatch):
    monkeypatch.setattr(settings, "escaped_bug_handoff_labels", ["qa-handoff"])
    t = _ticket("SK-5", "2026-10-03T12:00:00.000+0000")
    t["fields"]["labels"] = ["QA-Handoff"]
    reader = _FakeReader(tickets=[_ticket("SK-1", "2026-10-03T12:00:00.000+0000"), t], bugs=[])
    out = await svc.collect(project="SK", since=date(2026, 10, 1), db=db, reader=reader,
                            use_model=False, use_github=False)
    assert out["run"]["excluded_tickets"][0]["reason"] == 'label "QA-Handoff"'
    old = {"_id": "20261210T164324Z", "summary": {"signed_off_tickets": 2, "escaped_bugs": 3}}
    md = render(out["run"], out["links"], previous=old)
    assert "counted these tickets" in md and "-1 vs last run" in md
    assert "predates the handoff exclusion" in render({**out["run"], "excluded_tickets": None}, [])


# --- The weekly job -------------------------------------------------------------


def test_a_run_that_missed_inputs_is_not_fit_to_save():
    ok = {"counts": {"tickets_signed_off": 250}, "unread": ["dev-panel PRs of SK-1 (file-overlap check)"],
          "notes": ["GitHub call budget (300) ran out; some file-overlap (possible) links were not checked"]}
    assert eb.degraded_reasons(ok) == []  # weak-tier gaps never move the headline numbers
    assert eb.degraded_reasons({**ok, "counts": {"tickets_signed_off": 0}})
    assert eb.degraded_reasons({**ok, "unread": ["Bug Lens analyses (ServerSelectionTimeoutError); Bug Lens signals missing"]})
    assert eb.degraded_reasons({**ok, "unread": ["created date of SK-9"]})
    assert eb.degraded_reasons({**ok, "notes": ["GitHub reads skipped: only 10 calls left on the shared token"]})
    assert eb.degraded_reasons({**ok, "unread": ["full changelog of SK-4 (HTTPStatusError); used the first 100 entries"]})


@pytest.mark.asyncio
async def test_weekly_skips_when_a_run_was_saved_this_iso_week_and_refuses_a_degraded_run(db):
    now = datetime(2026, 12, 10, 9, 30).astimezone()  # a Thursday
    monday = svc.week_start(now)
    assert monday.weekday() == 0 and (monday.hour, monday.minute) == (0, 0) and monday.date() == date(2026, 12, 7)
    assert await svc.ran_this_week(db, project="SK", since=date(2026, 10, 1), now=now) is None
    last_week = {"_id": "a", "project": "SK", "since": "2026-10-01", "created_at": datetime(2026, 12, 4, 17, 0)}
    other_window = {"_id": "b", "project": "SK", "since": "2026-11-01", "created_at": datetime(2026, 12, 8, 17, 0)}
    await escaped_bug_repository.save_run(db, last_week, [])
    await escaped_bug_repository.save_run(db, other_window, [])
    assert await svc.ran_this_week(db, project="SK", since=date(2026, 10, 1), now=now) is None
    this_week = {"_id": "c", "project": "SK", "since": "2026-10-01", "created_at": datetime(2026, 12, 8, 17, 0)}
    await escaped_bug_repository.save_run(db, this_week, [])
    assert (await svc.ran_this_week(db, project="SK", since=date(2026, 10, 1), now=now))["_id"] == "c"

    # Jira returned nothing: refuse, and save nothing.
    reader = _FakeReader(tickets=[], bugs=[])
    with pytest.raises(svc.DegradedRun):
        await svc.run(project="SK", since=date(2026, 10, 1), db=db, reader=reader, use_model=False,
                      use_github=False, refuse_degraded=True)
    assert await db["escaped_bug_runs"].count_documents({"_id": {"$nin": ["a", "b", "c"]}}) == 0


# --- Another team's workflow (Books' ZIP) and denials (ZIP-5138) ---------------


ZIP_KEYS = {"ZIP-4918", "ZIP-1"}


def test_not_introduced_by_the_tickets_prs_is_a_denial():
    # ZIP-5138, verbatim: counted as a HIGH-confidence escape of ZIP-4918 before.
    text = "Pre-existing gap, not introduced by ZIP-4918's PRs"
    assert eb.key_mentions(text, ZIP_KEYS)["ZIP-4918"][0] == eb.NEGATED


@pytest.mark.parametrize("text", [
    "Not introduced in ZIP-1; the same screen fails on the 2.15 build.",
    "This wasn't introduced by ZIP-1.",
    "Not caused by ZIP-1's PRs, which only touched the header.",
    "The bug predates ZIP-1.",
    "It pre-dates the ZIP-1 change.",
    "The overflow existed before ZIP-1 shipped.",
    "Found while testing ZIP-1. It existed before that work.",
    "Found while testing ZIP-1. Never introduced by that change, it predates it.",
])
def test_other_denial_phrasings_rule_the_ticket_out(text):
    assert eb.key_mentions(text, ZIP_KEYS)["ZIP-1"][0] == eb.NEGATED


@pytest.mark.parametrize("text", [
    "Introduced by ZIP-1's PRs.",
    "Regression introduced in ZIP-1.",
    "Caused by ZIP-1's PR #12, which removed the null check.",
    "Came in with ZIP-1.",
    "Not new: it has been there since the SDK upgrade (ZIP-1, PR #149).",
    "This is a regression from ZIP-1.",
])
def test_real_causes_stay_causal(text):
    assert eb.key_mentions(text, ZIP_KEYS)["ZIP-1"][0] == eb.CAUSAL


@pytest.mark.parametrize("text", [
    # SK-3402's comment, verbatim: the build that predates the ticket passed, so it blames the ticket.
    "Prod 1.3.13 (build 72) predates SK-1 and passed 3/3 1.3.14 build 77 has the bug.",
    "The old build predates SK-1; the crash starts with the first build that has it.",
    "That build predates SK-1 and is clean.",
])
def test_predates_with_something_else_as_subject_is_not_a_denial(text):
    assert _kind(text) != eb.NEGATED


def _zip_ticket(key, signoff_at, signoff_to="UAT"):
    return {"key": key, "id": key, "fields": {"summary": f"Ticket {key}", "issuetype": {"name": "Story"},
                                              "status": {"name": signoff_to}},
            "changelog": {"total": 2, "histories": [
                _history("2026-10-01T09:00:00.000+0000", "Ready To Test", "Testing"),
                _history(signoff_at, "Testing", signoff_to)]}}


ZIP_FLOW = {"qa_statuses": ["Testing"], "signoff_statuses": ["UAT", "Done", "Closed"]}


@pytest.mark.asyncio
async def test_status_overrides_count_another_teams_sign_offs_and_a_zero_is_never_silent(db):
    reader = _FakeReader(
        tickets=[_zip_ticket("ZIP-1", "2026-10-03T12:00:00.000+0000"),
                 _zip_ticket("ZIP-2", "2026-10-04T12:00:00.000+0000", "Done")],
        bugs=[_bug_issue("ZIP-9", "2026-10-07T12:00:00.000+0000", "Totals off by a cent",
                         "Regression from ZIP-1.")])
    # SK's statuses: no ZIP ticket ever left "In Testing", and the run says why it found none.
    out = await svc.collect(project="ZIP", since=date(2026, 10, 1), db=db, reader=reader,
                            use_model=False, use_github=False)
    assert out["run"]["summary"]["signed_off_tickets"] == 0
    hint = next(n for n in out["run"]["notes"] if n.startswith("0 signed-off tickets"))
    assert "In Testing" in hint and "Ready for UAT" in hint and "--qa-status" in hint and "--signoff-status" in hint
    assert "or the QA / sign-off statuses" in eb.degraded_reasons(out["run"])[0]

    out = await svc.collect(project="ZIP", since=date(2026, 10, 1), db=db, reader=reader,
                            use_model=False, use_github=False, **ZIP_FLOW)
    run = out["run"]
    assert run["params"]["qa_statuses"] == ["Testing"] and run["params"]["signoff_statuses"] == ["UAT", "Done", "Closed"]
    assert run["summary"]["signed_off_tickets"] == 2 and run["summary"]["escaped_bugs"] == 1
    assert not any(n.startswith("0 signed-off tickets") for n in run["notes"])
    link = out["links"][0]
    assert (link["ticket_key"], link["signoff_to"], link["found_in"]) == ("ZIP-1", "UAT", "UAT")
    assert "(moved from Testing to UAT, Done, Closed)" in render(run, out["links"])
    # The settings were not touched: the next run without overrides is SK's again.
    assert settings.escaped_bug_qa_statuses == ["In Testing"]


@pytest.mark.asyncio
async def test_no_week_over_week_delta_against_a_run_with_other_statuses(db):
    reader = _FakeReader(tickets=[_zip_ticket("ZIP-1", "2026-10-03T12:00:00.000+0000")], bugs=[])
    first = await svc.run(project="ZIP", since=date(2026, 10, 1), db=db, reader=reader, use_model=False,
                          use_github=False, **ZIP_FLOW)
    same = await svc.run(project="ZIP", since=date(2026, 10, 1), db=db, reader=reader, use_model=False,
                         use_github=False, **ZIP_FLOW)
    assert "same as last run" in same["markdown"]
    assert not any("no comparison" in n for n in same["run"]["notes"])
    other = await svc.run(project="ZIP", since=date(2026, 10, 1), db=db, reader=reader, use_model=False,
                          use_github=False, persist=False)
    assert "last run" not in other["markdown"]
    assert any(f"no comparison with run {same['run']['_id']}" in n for n in other["run"]["notes"])
    assert first["run"]["params"]["qa_statuses"] == ["Testing"]


@pytest.mark.asyncio
async def test_the_api_passes_status_overrides_through(db, monkeypatch):
    from src.app import escaped_bugs_routes, main
    from src.app.services import escaped_bugs as service

    seen = {}

    async def fake_run(**kw):
        seen.update(kw)

    monkeypatch.setattr(service, "run", fake_run)
    api = httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test")
    r = await api.post("/escaped-bugs/runs", json={"project": "zip", "since": "2026-10-01", **ZIP_FLOW})
    assert r.status_code == 202
    await escaped_bug_routes_task(escaped_bugs_routes, "ZIP")
    assert seen["qa_statuses"] == ["Testing"] and seen["signoff_statuses"] == ["UAT", "Done", "Closed"]
    r = await api.post("/escaped-bugs/runs", json={"project": "sk", "since": "2026-10-01"})
    await escaped_bug_routes_task(escaped_bugs_routes, "SK")
    assert seen["qa_statuses"] is None and seen["signoff_statuses"] is None


async def escaped_bug_routes_task(routes, project):
    await routes._running.pop(project)


def test_the_cli_passes_status_overrides_through(monkeypatch, tmp_path):
    from typer.testing import CliRunner

    from src.cli.main import app
    from src.app.services import escaped_bugs as service

    seen = {}

    async def fake_run(**kw):
        seen.update(kw)
        run = {"_id": "r1", "params": {"qa_statuses": kw["qa_statuses"] or ["In Testing"],
                                       "signoff_statuses": kw["signoff_statuses"] or ["Ready for UAT"]},
               "summary": {"signed_off_tickets": 0, "escaped_bugs": 0, "escaped_bugs_per_ticket": None,
                           "escape_rate_pct": None, "had_case_pct": None, "missed_pct": None, "not_run_pct": None,
                           "gap_pct": None, "no_plan_pct": None, "median_days_to_escape": None},
               "counts": {"excluded_handoff_tickets": 0, "bugs_set_aside": 0}, "excluded_tickets": [],
               "notes": [service.zero_signoffs_hint("ZIP", ["In Testing"], ["Ready for UAT"], 0)]}
        return {"run": run, "links": [], "markdown": "# x"}

    monkeypatch.setattr(service, "run", fake_run)
    res = CliRunner().invoke(app, ["escaped-bugs", "--since", "2026-10-01", "--project", "ZIP", "--no-save",
                                   "--qa-status", "Testing", "--signoff-status", "UAT", "--signoff-status", "Done"],
                             terminal_width=300)
    assert res.exit_code == 0, res.output
    assert seen["qa_statuses"] == ["Testing"] and seen["signoff_statuses"] == ["UAT", "Done"]
    assert "signed off = moved from Testing to UAT / Done" in res.output
    assert "0 signed-off tickets: no ZIP ticket moved from In Testing" in res.output
    CliRunner().invoke(app, ["escaped-bugs", "--since", "2026-10-01", "--no-save"])
    assert seen["qa_statuses"] is None and seen["signoff_statuses"] is None
