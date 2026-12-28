"""n69 monthly quality scorecard: month buckets (PT), n/a rules, offline runs,
stubbed Jira / GitHub, and the Markdown / JSON shapes."""

from __future__ import annotations

import json
from datetime import date, datetime, timezone

import httpx
import pytest
from mongomock_motor import AsyncMongoMockClient
from typer.testing import CliRunner

from src.app import quality_scorecard as qs
from src.app.config import settings
from src.app.db import mongo as db_mongo
from src.app.services import quality_scorecard as svc

UTC = timezone.utc


def utc(*a) -> datetime:
    return datetime(*a, tzinfo=UTC)


# --- Months and windows -------------------------------------------------------


def test_months_window_ends_with_the_current_pt_month():
    w = qs.window_for_months(3, utc(2026, 12, 28, 17, 0))
    assert [m.key for m in w.months] == ["2026-10", "2026-11", "2026-12"]
    assert [m.partial for m in w.months] == [False, False, True]
    assert w.start == utc(2026, 10, 1, 7, 0)  # Oct 1 00:00 PDT


def test_month_edges_follow_pacific_time_across_dst():
    w = qs.window_for_dates(date(2026, 10, 1), date(2026, 12, 31))
    # Nov 1 00:00 is still PDT (DST ends 02:00 that day): 07:00 UTC.
    assert w.month_of(utc(2026, 11, 1, 6, 59)) == "2026-10"
    assert w.month_of(utc(2026, 11, 1, 7, 0)) == "2026-11"
    # Dec 1 00:00 PST is 08:00 UTC.
    assert w.month_of(utc(2026, 12, 1, 7, 59)) == "2026-11"
    assert w.month_of(utc(2026, 12, 1, 8, 0)) == "2026-12"
    # Naive datetimes (mongomock) and ISO strings are UTC.
    assert w.month_of(datetime(2026, 12, 1, 8, 0)) == "2026-12"
    assert w.month_of("2026-12-01T07:59:00+00:00") == "2026-11"
    # Outside the window.
    assert w.month_of(utc(2026, 10, 1, 6, 59)) is None
    assert w.month_of(utc(2027, 1, 1, 8, 0)) is None


def test_date_window_marks_cut_months_partial():
    w = qs.window_for_dates(date(2026, 10, 15), date(2026, 12, 28))
    assert [(m.key, m.partial) for m in w.months] == [("2026-10", True), ("2026-11", False), ("2026-12", True)]
    assert w.first_day == date(2026, 10, 15) and w.last_day == date(2026, 12, 28)
    with pytest.raises(ValueError):
        qs.window_for_dates(date(2026, 12, 2), date(2026, 12, 1))
    with pytest.raises(ValueError):
        qs.window_for_months(0, utc(2026, 12, 28))


# --- Cells ---------------------------------------------------------------------


def test_zero_denominator_is_na_not_zero_percent():
    cell = qs.pct(0, 0)
    assert cell["value"] is None and cell["den"] == 0
    assert qs.render_cell(cell, "pct") == "n/a (0/0)"
    assert qs.render_cell(qs.pct(3, 24, 2), "pct") == "12.5% (3/24)[2]"
    assert qs.render_cell(qs.med([]), "minutes") == "n/a (n=0)"
    assert qs.render_cell(qs.med([1, 2, 30]), "minutes") == "2 (n=3)"
    assert qs.render_cell(qs.count(0), "count") == "0"


def test_notes_dedupe():
    n = qs.Notes()
    assert n.add("a") == 1 and n.add("b") == 2 and n.add("a") == 1
    assert n.items == ["a", "b"]


# --- SK-3503 classifier and hands-off --------------------------------------------


@pytest.mark.parametrize("code,detail,shared", [
    ("waiting_for_build", "fix not on integ yet", True),
    ("needs_client_token", "", True),
    ("blocked_environment", "Okta session expired; sign in again", True),
    ("blocked_environment", "build unverifiable: no source for UAT_TEST_ENV", True),
    ("missing_fixture", "no envelopes on the account", True),
    ("blocked_environment", "simulator not booted (idb companion)", False),
    ("no_runner_profile", "backend_http with no runner profile", False),
    ("not_automatable", "", False),
])
def test_shared_env_classifier(code, detail, shared):
    assert qs.is_shared_env(qs.not_run_category(code, detail)) is shared


def test_hands_off_needs_auto_trigger_and_no_hand_marks():
    run = {"trigger": "sweep", "created_at": utc(2026, 12, 10, 18)}
    assert qs.hands_off(run, None, [])
    assert not qs.hands_off({**run, "trigger": "command"}, None, [])
    mark = {"created_at": utc(2026, 12, 10, 19)}
    assert not qs.hands_off(run, None, [mark])
    # A mark after the ticket's next run belongs to that run, not this one.
    assert qs.hands_off(run, utc(2026, 12, 10, 18, 30), [mark])
    # A mark long before the run doesn't count.
    assert qs.hands_off(run, None, [{"created_at": utc(2026, 12, 9)}])


# --- Whole card against an in-memory Mongo ---------------------------------------


@pytest.fixture
def db(monkeypatch):
    client = AsyncMongoMockClient()
    database = client["testplan_test"]
    monkeypatch.setattr(db_mongo, "_client", client)
    monkeypatch.setattr(db_mongo, "_db", database)
    monkeypatch.setattr(settings, "quality_scorecard_workflows", [])
    return database


async def _seed(db):
    await db.uat_runs.insert_many([
        # Oct 31 23:30 PDT: an October run, hands-off, one pass one Not Run (shared env).
        {"_id": 1, "ticket_key": "SK-1", "progress_key": "SK-1:v1", "trigger": "sweep", "status": "awaiting_review",
         "created_at": utc(2026, 11, 1, 6, 30), "finished_at": utc(2026, 11, 1, 6, 40), "dry_run": False,
         "legs": {"web": {"repos": ["org/web"], "case_ids": ["happy_path:0", "edge_cases:0"]}}},
        # November: command run, a failed case, signed off as fail in December.
        {"_id": 2, "ticket_key": "SK-2", "progress_key": "SK-2:v1", "trigger": "command", "status": "approved",
         "created_at": utc(2026, 11, 20, 18), "finished_at": utc(2026, 11, 20, 18, 20), "dry_run": False,
         "review": {"decision": "approved", "at": "2026-12-02T18:00:00+00:00",
                    "signoff": {"source": "pass-ticket", "outcome": "fail"}},
         "legs": {"ios": {"repos": ["org/ios"], "case_ids": ["happy_path:0"]}}},
        # December: sweep run but a hand runner_mark beside it -> not hands-off. Signed off pass.
        {"_id": 3, "ticket_key": "SK-3", "progress_key": "SK-3:v2", "trigger": "sweep", "status": "approved",
         "created_at": utc(2026, 12, 3, 18), "finished_at": utc(2026, 12, 3, 18, 10), "dry_run": False,
         "review": {"decision": "approved", "at": "2026-12-03T20:00:00+00:00",
                    "signoff": {"source": "pass-ticket", "outcome": "pass"}}},
        {"_id": 4, "ticket_key": "SK-4", "trigger": "sweep", "status": "cancelled",
         "created_at": utc(2026, 12, 4, 18), "dry_run": False},
        {"_id": 5, "ticket_key": "SK-5", "trigger": "sweep", "status": "awaiting_review",
         "created_at": utc(2026, 12, 5, 18), "dry_run": True},
    ])
    await db.case_results.insert_many([
        {"_id": 1, "run_id": 1, "case_id": "happy_path:0", "status": "not_run", "created_at": utc(2026, 11, 1, 6, 31),
         "not_run": {"code": "blocked_environment", "detail": "simulator not booted"}},
        {"_id": 2, "run_id": 1, "case_id": "happy_path:0", "status": "passed", "created_at": utc(2026, 11, 1, 6, 35)},
        {"_id": 3, "run_id": 1, "case_id": "edge_cases:0", "status": "not_run", "created_at": utc(2026, 11, 1, 6, 35),
         "not_run": {"code": "needs_client_token", "detail": ""}},
        {"_id": 4, "run_id": 2, "case_id": "happy_path:0", "status": "failed", "created_at": utc(2026, 11, 20, 18, 5)},
        {"_id": 5, "run_id": 3, "case_id": "happy_path:0", "status": "not_run", "created_at": utc(2026, 12, 3, 18, 5),
         "not_run": {"code": "no_runner_profile", "detail": ""}},
        {"_id": 6, "run_id": None, "case_id": "happy_path:0", "status": "passed", "source": "runner_mark",
         "progress_key": "SK-3:v2", "created_at": utc(2026, 12, 3, 19)},
    ])
    await db.runs.insert_many([
        {"_id": 10, "run_type": "test_plan", "status": "ok", "created_at": utc(2026, 10, 20), "ticket_keys": ["SK-1"]},
        {"_id": 11, "run_type": "test_plan", "status": "error", "created_at": utc(2026, 11, 2), "ticket_keys": ["SK-2"]},
        {"_id": 12, "run_type": "bug_lens", "status": "ok", "created_at": utc(2026, 11, 2), "ticket_keys": ["SK-9"]},
    ])
    await db.escaped_bug_runs.insert_one({
        "_id": "R1", "project": "SK", "since": "2026-10-01", "until": None, "created_at": utc(2026, 12, 10, 17),
        "params": {"exclude_handoffs": {"labels": []}}, "excluded_tickets": [{"key": "SK-99"}],
        "summary": {"signed_off_tickets": 3, "escaped_bugs": 1},
        "tickets": [
            {"key": "SK-1", "first_signoff": "2026-10-10T18:00:00+00:00",
             "signoffs": [{"at": "2026-10-10T18:00:00+00:00"}]},
            # Signed off in September, then again in November: N4 counts the November one.
            {"key": "SK-2", "first_signoff": "2026-09-20T18:00:00+00:00",
             "signoffs": [{"at": "2026-09-20T18:00:00+00:00"}, {"at": "2026-11-05T18:00:00+00:00"}]},
            {"key": "SK-3", "first_signoff": "2026-11-06T18:00:00+00:00",
             "signoffs": [{"at": "2026-11-06T18:00:00+00:00"}]},
        ]})
    await db.escaped_bug_links.insert_many([
        {"_id": "R1|SK-50|SK-3", "run_id": "R1", "bug_key": "SK-50", "ticket_key": "SK-3", "confidence": "high",
         "signoff_at": "2026-11-06T18:00:00+00:00", "bug_created": "2026-11-12T18:00:00+00:00", "days_to_escape": 6},
        {"_id": "R1|SK-51|SK-1", "run_id": "R1", "bug_key": "SK-51", "ticket_key": "SK-1", "confidence": "low",
         "signoff_at": "2026-10-10T18:00:00+00:00", "bug_created": "2026-10-20T18:00:00+00:00"},
    ])


def _cells(card, section, metric):
    for r in card["sections"][section]["rows"]:
        if r["metric"] == metric:
            return r["months"]
    raise KeyError(metric)


WINDOW = qs.window_for_dates(date(2026, 10, 1), date(2026, 12, 28))


@pytest.mark.asyncio
async def test_offline_card_from_mongo_only(db):
    await _seed(db)

    def boom():
        raise AssertionError("no network when offline")

    card = await svc.build(db=db, window=WINDOW, project="SK", use_jira=False, use_github=False,
                           workflows=[qs.parse_workflow("org/web:smoke.yml")], jira_factory=boom,
                           github_factory=boom, now=utc(2026, 12, 28, 17))
    notes = card["notes"]
    # Jira-backed rows are n/a with a reason, never zeros.
    bugs = _cells(card, "escaped", "SK bugs filed (Jira)")
    assert all(c["value"] is None for c in bugs.values())
    assert "skipped (--no-jira)" in notes[bugs["2026-10"]["note"] - 1]
    # CI rows are n/a with the --no-github reason.
    wf = card["sections"]["ci"]["workflows"][0]
    assert not wf["available"]
    assert "--no-github" in notes[wf["rows"][0]["months"]["2026-11"]["note"] - 1]

    # N4: re-signed-off SK-2 buckets in November; low-confidence links don't count.
    assert {k: c["value"] for k, c in _cells(card, "escaped", "Tickets signed off").items()} == \
        {"2026-10": 1, "2026-11": 2, "2026-12": 0}
    assert _cells(card, "escaped", "Escaped bugs traced to them")["2026-11"]["value"] == 1
    rate = _cells(card, "escaped", "Escape rate (tickets with an escape / signed off)")
    assert (rate["2026-11"]["num"], rate["2026-11"]["den"]) == (1, 2)
    # December: no signed-off tickets yet in the run -> n/a, not 0%.
    assert rate["2026-12"]["value"] is None and rate["2026-12"]["den"] == 0

    # Run 1 (Oct 31 23:30 PDT) is October's; the dry run is ignored; the cancelled run counts only as created.
    created = _cells(card, "uat", "UAT runs created")
    assert {k: c["value"] for k, c in created.items()} == {"2026-10": 1, "2026-11": 1, "2026-12": 2}
    assert _cells(card, "uat", "UAT runs cancelled")["2026-12"]["value"] == 1
    # Latest result per case: run 1 has 1 pass + 1 Not Run (shared env: client token).
    pass_pct = _cells(card, "uat", "Case pass %")["2026-10"]
    assert (pass_pct["num"], pass_pct["den"]) == (1, 2)
    env = _cells(card, "uat", "Shared-env share of Not Run (SK-3503)")
    assert (env["2026-10"]["num"], env["2026-10"]["den"]) == (1, 1)
    assert (env["2026-11"]["num"], env["2026-11"]["den"]) == (0, 0) and env["2026-11"]["value"] is None
    hands = _cells(card, "uat", "Hands-off runs (of non-cancelled runs)")
    assert [(hands[k]["num"], hands[k]["den"]) for k in ("2026-10", "2026-11", "2026-12")] == [(1, 1), (0, 1), (0, 1)]
    plans = _cells(card, "uat", "Test plans generated")
    assert {k: c["value"] for k, c in plans.items()} == {"2026-10": 1, "2026-11": 0, "2026-12": 0}

    # Sign-offs: months before the first stored sign-off are n/a with a footnote.
    fb = _cells(card, "bounce", "Fail-back rate (fail / sign-offs)")
    assert fb["2026-10"]["value"] is None and "predates the source" in notes[fb["2026-10"]["note"] - 1]
    assert (fb["2026-12"]["num"], fb["2026-12"]["den"]) == (1, 2)
    assert card["sections"]["bounce"]["top_repos"]["failed_signoffs"] == [("org/ios", 1)]
    assert card["sections"]["bounce"]["top_repos"]["bounced_tickets"] is None

    md = qs.to_markdown(card, WINDOW)
    for heading in ("## 1. Escaped defects", "## 2. QA bounce / fail-back rate",
                    "## 3. UAT automation and shared-env friction", "## 4. CI / smoke stability", "## Notes"):
        assert heading in md
    assert "| Metric | Oct 2026 | Nov 2026 | Dec 2026 (partial) |" in md
    assert "50.0% (1/2)" in md and "n/a (0/0)" in md
    # JSON round-trips and keeps the month keys on every row.
    data = json.loads(json.dumps(card, default=str))
    assert [m["key"] for m in data["meta"]["months"]] == ["2026-10", "2026-11", "2026-12"]
    for sec in ("escaped", "bounce", "uat"):
        for r in data["sections"][sec]["rows"]:
            assert set(r["months"]) == {"2026-10", "2026-11", "2026-12"}


@pytest.mark.asyncio
async def test_no_n4_run_is_na(db):
    card = await svc.build(db=db, window=WINDOW, project="SK", use_jira=False, use_github=False,
                           now=utc(2026, 12, 28))
    cell = _cells(card, "escaped", "Tickets signed off")["2026-11"]
    assert cell["value"] is None and "No saved escaped-bugs" in card["notes"][cell["note"] - 1]


# --- Stubbed Jira and GitHub -----------------------------------------------------------


def _jira_stub(calls):
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.url.path.endswith("/myself"):
            return httpx.Response(200, json={"timeZone": "America/Los_Angeles"},
                                  headers={"x-aaccountid": "abc"})
        if request.url.path.endswith("/search/jql"):
            jql = json.loads(request.content)["jql"]
            if "issuetype" in jql and "created >=" in jql:
                n = 12 if "2026-12-01" in jql.split("created >=")[1][:20] else 1
                issues = [{"key": f"SK-{100 + i}", "fields": {"reporter": {"displayName": "Bulk" if i < 10 else "X"}}}
                          for i in range(n)]
            elif "resolved" in jql:
                issues = [{"key": "SK-7"}]
            elif "CHANGED TO" in jql:
                issues = [{"key": "SK-1"}, {"key": "SK-2"}, {"key": "SK-3"}, {"key": "SK-4"}]
            elif "CHANGED FROM" in jql and '"2026-11-01' in jql:
                issues = [{"key": "SK-2"}]
            else:
                issues = []
            return httpx.Response(200, json={"issues": issues, "isLast": True}, headers={"x-aaccountid": "abc"})
        if request.url.path.endswith("/changelog"):
            hist = [{"created": "2026-11-03T10:00:00.000-0800",
                     "items": [{"field": "status", "fromString": "In Testing", "toString": "In Progress"}]},
                    {"created": "2026-12-03T10:00:00.000-0800",
                     "items": [{"field": "status", "fromString": "Ready for UAT", "toString": "To Do"}]}]
            return httpx.Response(200, json={"values": hist, "isLast": True})
        return httpx.Response(404)
    return lambda: httpx.Client(base_url="https://jira.example", transport=httpx.MockTransport(handler))


def _github_stub(remaining=4000, missing=()):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/rate_limit":
            return httpx.Response(200, json={"resources": {"core": {"remaining": remaining}}})
        if any(m in request.url.path for m in missing):
            return httpx.Response(404, json={"message": "Not Found"})
        runs = [
            {"status": "completed", "conclusion": "success", "created_at": "2026-11-01T06:59:00Z", "run_attempt": 1},
            {"status": "completed", "conclusion": "failure", "created_at": "2026-11-01T07:00:00Z", "run_attempt": 1},
            {"status": "completed", "conclusion": "success", "created_at": "2026-11-15T07:00:00Z", "run_attempt": 2},
            {"status": "completed", "conclusion": "cancelled", "created_at": "2026-11-16T07:00:00Z", "run_attempt": 1},
            {"status": "in_progress", "conclusion": None, "created_at": "2026-12-28T07:00:00Z", "run_attempt": 1},
        ]
        return httpx.Response(200, json={"total_count": len(runs), "workflow_runs": runs})
    return lambda: httpx.Client(base_url="https://api.github.example", transport=httpx.MockTransport(handler))


@pytest.mark.asyncio
async def test_jira_and_github_stubbed(db):
    await _seed(db)
    calls = []
    card = await svc.build(db=db, window=WINDOW, project="SK", jira_factory=_jira_stub(calls),
                           github_factory=_github_stub(),
                           workflows=[qs.parse_workflow("org/web:smoke.yml"),
                                      qs.parse_workflow("org/app:.github/workflows/daily.yml|dispatch only")],
                           now=utc(2026, 12, 28))
    filed = _cells(card, "escaped", "SK bugs filed (Jira)")
    assert {k: c["value"] for k, c in filed.items()} == {"2026-10": 1, "2026-11": 1, "2026-12": 12}
    assert "10 of the 12 SK bugs were filed by one reporter (Bulk)" in card["notes"][filed["2026-12"]["note"] - 1]
    rate = _cells(card, "bounce", "Bounce rate (bounced / entered)")
    assert (rate["2026-11"]["num"], rate["2026-11"]["den"]) == (1, 4)
    assert rate["2026-10"]["value"] == 0.0
    repeat = _cells(card, "bounce", "Repeat-bounce tickets (2nd+ bounce in the window)")
    assert {k: c["value"] for k, c in repeat.items()} == {"2026-10": 0, "2026-11": 0, "2026-12": 1}
    assert card["sections"]["bounce"]["repeat_bounce_tickets"][0]["key"] == "SK-2"
    assert card["sections"]["bounce"]["top_repos"]["bounced_tickets"] == [("org/ios", 1)]

    ci = card["sections"]["ci"]["workflows"]
    assert [w["workflow"] for w in ci] == ["org/web:smoke.yml", "org/app:daily.yml"]
    rows = {r["metric"]: r["months"] for r in ci[0]["rows"]}
    # 2026-11-01T06:59Z is Oct 31 PDT.
    assert rows["Completed runs"]["2026-10"]["value"] == 1
    assert (rows["Pass rate"]["2026-11"]["num"], rows["Pass rate"]["2026-11"]["den"]) == (1, 2)
    assert rows["Passed on re-run (flake)"]["2026-11"]["value"] == 1
    assert rows["Cancelled / skipped"]["2026-11"]["value"] == 1
    assert rows["Pass rate"]["2026-12"]["value"] is None  # only an in-progress run
    note = {r["metric"]: r["months"] for r in ci[1]["rows"]}["Completed runs"]["2026-11"]["note"]
    assert "dispatch only" in card["notes"][note - 1]


@pytest.mark.asyncio
async def test_github_low_quota_and_missing_workflow_are_na(db):
    card = await svc.build(db=db, window=WINDOW, project="SK", use_jira=False,
                           github_factory=_github_stub(remaining=100),
                           workflows=[qs.parse_workflow("org/web:smoke.yml")], now=utc(2026, 12, 28))
    wf = card["sections"]["ci"]["workflows"][0]
    assert not wf["available"]
    assert "quota is low (100" in card["notes"][wf["rows"][1]["months"]["2026-10"]["note"] - 1]

    card = await svc.build(db=db, window=WINDOW, project="SK", use_jira=False,
                           github_factory=_github_stub(missing=("gone",)),
                           workflows=[qs.parse_workflow("org/web:smoke.yml"), qs.parse_workflow("org/gone:x.yml")],
                           now=utc(2026, 12, 28))
    a, b = card["sections"]["ci"]["workflows"]
    assert a["available"] and not b["available"]
    assert "not found or not readable" in card["notes"][b["rows"][0]["months"]["2026-11"]["note"] - 1]


@pytest.mark.asyncio
async def test_jira_failure_is_na_not_zero(db):
    def handler(request):
        return httpx.Response(500)
    card = await svc.build(db=db, window=WINDOW, project="SK", use_github=False,
                           jira_factory=lambda: httpx.Client(base_url="https://j", transport=httpx.MockTransport(handler)),
                           now=utc(2026, 12, 28))
    cell = _cells(card, "bounce", "Bounce rate (bounced / entered)")["2026-11"]
    assert cell["value"] is None and "read failed" in card["notes"][cell["note"] - 1]


def test_parse_workflow():
    assert qs.parse_workflow("o/r:.github/workflows/a.yml|n") == {"repo": "o/r", "file": "a.yml", "note": "n"}
    with pytest.raises(ValueError):
        qs.parse_workflow("nope")


# --- CLI ----------------------------------------------------------------------------------


def test_cli_offline_json_and_markdown(db, tmp_path):
    from src.cli.main import app

    out = tmp_path / "card.json"
    r = CliRunner().invoke(app, ["quality-scorecard", "--since", "2026-10-01", "--until", "2026-12-28",
                                 "--no-jira", "--no-github", "--format", "json", "--out", str(out)])
    assert r.exit_code == 0, r.output
    data = json.loads(out.read_text())
    assert set(data["sections"]) == {"escaped", "bounce", "uat", "ci"}
    assert data["meta"]["window"] == {**data["meta"]["window"], "first_day": "2026-10-01", "last_day": "2026-12-28"}

    md = tmp_path / "card.md"
    r = CliRunner().invoke(app, ["quality-scorecard", "--months", "2", "--no-jira", "--no-github", "--out", str(md)])
    assert r.exit_code == 0, r.output
    assert md.read_text().startswith("# Quality scorecard: SK")

    r = CliRunner().invoke(app, ["quality-scorecard", "--since", "2026-10-01", "--no-jira", "--no-github"])
    assert r.exit_code != 0
    r = CliRunner().invoke(app, ["quality-scorecard", "--format", "csv", "--no-jira", "--no-github"])
    assert r.exit_code != 0


# --- n64: Backlog is a send-back target -------------------------------------------


def test_send_back_to_backlog_counts_as_a_bounce():
    """Skunks turned the Backlog status on 2026-12-22; a "not now" rejection
    out of testing lands there and must count, by default, like To Do."""
    assert qs.DEFAULT_BOUNCE_TO == ("In Progress", "To Do", "Backlog")

    class FakeCounts:
        def __init__(self):
            self.jqls = []

        def time_zone(self):
            return "America/Los_Angeles"

        def issues(self, jql, fields=()):
            return []

        def keys(self, jql):
            self.jqls.append(jql)
            return ["SK-5"] if 'TO "Backlog"' in jql else []

        def status_moves(self, key):
            return [(utc(2026, 11, 10, 18), "In Testing", "Backlog"),
                    (utc(2026, 11, 11, 18), "Backlog", "To Do")]

    jc = FakeCounts()
    _, bounce = svc.read_jira(jc, WINDOW, project="SK", testing_status="In Testing",
                              bounce_from=list(qs.DEFAULT_BOUNCE_FROM),
                              bounce_to=list(qs.DEFAULT_BOUNCE_TO), bug_types=["Bug"], max_changelogs=10)
    assert any('status CHANGED FROM "In Testing" TO "Backlog"' in j for j in jc.jqls)
    assert bounce["bounced"]["2026-11"] == 1
    assert len(bounce["bounces"]["SK-5"]) == 1, "the later Backlog → To Do triage is not a bounce"


def test_cli_bounce_defaults_include_backlog():
    import inspect

    from src.cli.commands.quality_scorecard_cmd import quality_scorecard
    params = inspect.signature(quality_scorecard).parameters
    assert params["bounce_to"].default == "In Progress,To Do,Backlog"
    assert params["bounce_from"].default == "In Testing,Ready for UAT"
