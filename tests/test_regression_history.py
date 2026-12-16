"""Regression history: earlier tickets' failures on the files this ticket changes.

Plans used to be written fresh: a ticket changing ``DatePicker.tsx`` was
planned with no idea that an earlier DatePicker case had failed, or that a bug
escaped after an earlier DatePicker change. ``services/regression_history``
finds those in Mongo and hands the generator a bounded, cited block. These
tests pin the matching, the ranking (failures first), the budget, the
exclusions (own ticket, batch plans, other repos, history after ``as_of``)
and the prompt wiring.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from mongomock_motor import AsyncMongoMockClient

from src.app.config import settings
from src.app.db import mongo as db_mongo
from src.app.llm_client import LLMClient
from src.app.regression_call_paths import _CHAIN_RE
from src.app.services import plan_service
from src.app.services import regression_history as rh

NOW = datetime(2026, 12, 16, tzinfo=timezone.utc)
REPO = "acme/calculator"


def _dev(*paths, repo=REPO):
    return {"pull_requests": [{"repository": repo, "files_changed": [{"filename": p} for p in paths]}]}


def _files(*paths):
    return rh.changed_files(_dev(*paths))


# --- matching ---------------------------------------------------------------------


def test_stem_ignores_test_and_spec_suffixes():
    assert rh.file_stem("src/forms/DatePicker.test.tsx") == "datepicker"
    assert rh.file_stem("src/forms/DatePicker.tsx") == "datepicker"
    assert rh.file_stem("Sources/LoanViewModelTests.swift") == "loanviewmodel"


def test_lockfiles_assets_and_docs_are_not_changed_files():
    files = _files("package-lock.json", "ios/App.xcodeproj/project.pbxproj", "docs/x.md",
                   "icon.png", "src/forms/DatePicker.tsx")
    assert [f.path for f in files] == ["src/forms/DatePicker.tsx"]


def test_overlap_strengths():
    files = _files("apps/web/src/forms/DatePicker.tsx")
    assert rh.overlap(["src/forms/DatePicker.tsx:12"], files)[0] == 3  # path suffix
    assert rh.overlap(["DatePicker.tsx"], files)[0] == 3  # distinctive basename
    assert rh.overlap(["apps/web/src/forms/DatePicker.test.tsx"], files)[0] == 2  # same stem
    assert rh.overlap(["apps/web/src/forms/TimePicker.tsx"], files)[0] == 0  # same dir only


def test_generic_names_never_tie_plans_together():
    """Every PR touches an ``index.ts``; matching on it would link every plan."""
    files = _files("src/components/index.ts", "src/utils.ts")
    assert rh.overlap(["lib/index.ts", "other/utils.ts"], files)[0] == 0


def test_mentions_finds_a_stem_named_in_prose():
    files = _files("apps/web/src/estimate/ClosingCostsDialog.tsx")
    assert rh.mentions("Open the closing costs dialog (ClosingCostsDialog) and check widths", files)
    assert not rh.mentions("Open the loan details tab", files)


def test_a_one_word_stem_is_not_matched_in_prose():
    """``ui/dialog.tsx`` must not match "the print dialog opens"."""
    files = _files("apps/web/src/components/ui/dialog.tsx", "apps/web/src/calculation/unlink-file-dialog.tsx")
    assert not rh.mentions("Click Print: the print dialog opens", files)
    assert rh.mentions("Open the unlink-file-dialog and confirm", files)
    assert rh.mentions("cited components/ui/dialog.tsx:40", files)


# --- text -------------------------------------------------------------------------


def test_clean_line_drops_priority_markers_and_the_old_anchor():
    line = ("🔴 Precondition: Build check passed (top of plan). Unverified — assumption (no code "
            "shows this): Date picker title — at risk via src/forms/DatePicker.tsx:40 (Title). "
            "Chain: Form.tsx:10 → DatePicker.tsx:40. Steps: 1. Open a date field. "
            "Expected: the title sits between Cancel and Done. From history: SK-1 plan 2.")
    out = rh.clean_line(line)
    assert out.startswith("Date picker title")
    assert "at risk via" not in out and "Chain:" not in out
    assert "Steps: 1. Open a date field." in out
    assert "🔴" not in out and "Unverified" not in out and "From history" not in out


def test_clean_line_is_capped():
    assert len(rh.clean_line("x " * 500)) <= rh.MAX_ITEM_CHARS


# --- ranking and budget -----------------------------------------------------------


def _item(kind, key, text, *, hit=2, plan_overlap=3, age=0.0, plan_id=1):
    return rh.HistoryItem(kind=kind, ticket_key=key, text=text, plan_id=plan_id,
                          item_hit=hit, plan_overlap=plan_overlap, age_days=age)


def test_a_real_failure_outranks_a_plain_earlier_check():
    plain = _item("regression", "SK-1", "plain check on DatePicker")
    failed = _item("failed_case", "SK-2", "date picker title failed", hit=0, plan_overlap=2, age=200)
    escaped = _item("escaped_bug", "SK-3", "SK-9: title breaks mid-word", hit=0, plan_overlap=2)
    assert [i.kind for i in rh.rank([plain, failed, escaped])] == ["escaped_bug", "failed_case", "regression"]


def test_a_plain_check_must_name_a_changed_file_itself():
    """One shared file must not pull a big plan's unrelated lines in."""
    assert rh.rank([_item("regression", "SK-1", "unrelated settings screen check", hit=0)]) == []
    assert rh.rank([_item("bug_ticket", "SK-1", "a bug fix's check", hit=0)])


def test_budget_caps_items_per_ticket_and_characters():
    many = [_item("failed_case", f"SK-{i // 3}", f"check number {i} " + "y" * 40, plan_id=i) for i in range(30)]
    out = rh.rank(many)
    assert len(out) == rh.MAX_ITEMS
    per = {}
    for it in out:
        per[it.ticket_key] = per.get(it.ticket_key, 0) + 1
    assert max(per.values()) <= rh.MAX_PER_TICKET
    long = [_item("failed_case", f"SK-{i}", f"{i} " + "z" * 310, plan_id=i) for i in range(20)]
    out = rh.rank(long)
    assert sum(len(i.text) + 80 for i in out) <= rh.MAX_BLOCK_CHARS
    assert len(rh.render(out)) < rh.MAX_BLOCK_CHARS + 2000


def test_a_hub_file_is_weak_evidence():
    """APIService.swift: most earlier tickets touched it, so sharing it says little."""
    hits = {f"SK-{i}": ["Svc/APIService.swift"] for i in range(6)}
    hits["SK-9"] = ["Svc/APIService.swift", "Create/AddressForm.swift"]
    hub = rh.hubs(hits)
    assert hub == {"Svc/APIService.swift"}
    assert rh.hit_strength(["Svc/APIService.swift"], hub) == 1
    assert rh.hit_strength(["Svc/APIService.swift", "Create/AddressForm.swift"], hub) == 2
    via_hub = _item("bug_ticket", "SK-1", "401 handling on APIService", hit=1, plan_overlap=1)
    specific = _item("bug_ticket", "SK-9", "State picker on the address form", hit=2, plan_overlap=3)
    assert [i.ticket_key for i in rh.rank([via_hub, specific])] == ["SK-9", "SK-1"]
    # A plain check that only names a hub is not offered at all.
    assert rh.rank([_item("regression", "SK-2", "APIService retry", hit=1)]) == []


def test_duplicate_checks_are_offered_once():
    a = _item("failed_case", "SK-1", "Date picker title sits between Cancel and Done")
    b = _item("failed_case", "SK-2", "Date picker title sits between Cancel and Done.")
    assert len(rh.rank([a, b])) == 1


# --- prompt block -----------------------------------------------------------------


def test_render_cites_every_item_and_limits_reuse_to_regression():
    it = _item("failed_case", "SK-3167", "Date picker title sits between Cancel and Done", plan_id=870)
    it.overlap = ["apps/web/src/forms/DatePicker.tsx"]
    it.detail = "case regression_checklist:2 failed 2026-11-30"
    block = rh.render([it])
    assert "REGRESSION HISTORY" in block
    assert "H1. [failed in testing; case regression_checklist:2 failed 2026-11-30] SK-3167 plan 870" in block
    assert "shares DatePicker.tsx" in block
    assert "only in regression_checklist" in block
    assert "From history: <KEY> plan <id>." in block
    assert "Never take an earlier ticket's features" in block
    assert rh.render([]) == ""


def test_count_reused_reads_the_citation_back():
    lines = ["Date picker — at risk via a.tsx:1 (X). Chain: b.tsx:2 → a.tsx:1. Steps: … "
             "From history: SK-3167 plan 870.", "Plain line", "x From history: SK-9 Bug Lens 12."]
    assert rh.count_reused(lines) == [
        {"ticket_key": "SK-3167", "source": "plan", "id": 870},
        {"ticket_key": "SK-9", "source": "Bug Lens", "id": 12},
    ]


def test_rule_ao_chain_stops_before_the_history_citation():
    line = "Area — at risk via a.tsx:1 (X). Chain: b.tsx:2 → a.tsx:1. From history: SK-1 plan 2."
    assert _CHAIN_RE.search(line).group(1).strip() == "b.tsx:2 → a.tsx:1"


class _PromptOnlyClient(LLMClient):
    async def generate_test_plan(self, *a, **k): ...
    async def generate_multi_ticket_test_plan(self, *a, **k): ...
    async def generate_bug_analysis(self, *a, **k): ...
    async def generate_multi_bug_analysis(self, *a, **k): ...
    async def summarize_ticket(self, *a, **k): ...
    async def summarize_batch(self, *a, **k): ...
    async def summarize_bounce_reason(self, *a, **k): ...
    async def summarize_pr_changes(self, *a, **k): ...


def test_the_block_reaches_the_generator_prompt():
    block = rh.render([_item("failed_case", "SK-3167", "Date picker title check", plan_id=870)])
    prompt = _PromptOnlyClient()._build_prompt("SK-1", "A ticket", "body", {"regression_history": block}, None)
    assert "REGRESSION HISTORY" in prompt and "SK-3167 plan 870" in prompt
    assert "REGRESSION HISTORY" not in _PromptOnlyClient()._build_prompt("SK-1", "A ticket", "body", {}, None)


# --- retrieval against an in-memory Mongo -------------------------------------------


@pytest.fixture
def db(monkeypatch):
    client = AsyncMongoMockClient()
    database = client["testplan_test"]
    monkeypatch.setattr(db_mongo, "_client", client)
    monkeypatch.setattr(db_mongo, "_db", database)
    monkeypatch.setattr(db_mongo, "_supports_transactions", False)
    return database


def _body(key, regression, cases_cite="", changed=None, bounce=0, title="t"):
    prov = {"pull_requests": [{"repository": REPO}]}
    if changed:
        prov["changed_files"] = [{"repo": REPO, "path": p} for p in changed]
    if bounce:
        prov["bounce_count"] = bounce
    return json.dumps({
        "ticket_key": key,
        "happy_path": [{"title": title, "expected": cases_cite}],
        "edge_cases": [], "integration_tests": [],
        "regression_checklist": regression,
        "source_provenance": prov,
    })


async def _seed_plan(db, *, run_id, plan_id, keys, body, created, repo=REPO, status="ok"):
    await db.runs.insert_one({"_id": run_id, "status": status, "run_type": "test_plan", "ticket_keys": keys,
                              "created_at": created,
                              "source_provenance": {"pull_requests": [{"repository": repo}]}})
    await db.generated_plans.insert_one({"_id": plan_id, "run_id": run_id, "body": body, "created_at": created})


@pytest.mark.asyncio
async def test_retrieve_prefers_failures_and_excludes_own_batch_and_other_repo_plans(db):
    d = NOW - timedelta(days=20)
    # SK-10: a story whose DatePicker case failed.
    await _seed_plan(db, run_id=1, plan_id=101, keys=["SK-10"], created=d,
                     body=_body("SK-10", ["🟡 Settings toggle — at risk via Settings.tsx:3. Steps: open settings."],
                                cases_cite="verified against src/forms/DatePicker.tsx:40"))
    await db.case_results.insert_one({"_id": 1, "plan_id": 101, "case_id": "happy_path:0", "status": "failed",
                                      "case_title": "Date picker keeps its title between Cancel and Done",
                                      "created_at": d})
    # A cleared mark is a mistake undone, not a failure.
    await db.case_results.insert_one({"_id": 2, "plan_id": 101, "case_id": "happy_path:1", "status": "failed",
                                      "case_title": "Mistaken mark", "created_at": d})
    await db.case_results.insert_one({"_id": 3, "plan_id": 101, "case_id": "happy_path:1", "status": "cleared",
                                      "case_title": "Mistaken mark", "created_at": d + timedelta(hours=1)})
    # SK-11: a Bug ticket's plan whose regression line names DatePicker.
    await _seed_plan(db, run_id=2, plan_id=102, keys=["SK-11"], created=d,
                     body=_body("SK-11", ["🔴 Date picker on iPad — at risk via DatePicker.tsx:9. Steps: rotate."],
                                title="The fixed picker keeps Done visible", cases_cite="Done is visible"))
    await db.jira_tickets.insert_one({"_id": 1, "ticket_key": "SK-11", "issue_type": "Bug"})
    # SK-12: escaped bug after sign-off.
    await _seed_plan(db, run_id=3, plan_id=103, keys=["SK-12"], created=d,
                     body=_body("SK-12", [], changed=["src/forms/DatePicker.tsx"]))
    # Only the latest run per project counts: the older one still linked a bug
    # to a ticket the newer run excludes.
    await db.escaped_bug_runs.insert_one({"_id": "r0", "project": "SK", "created_at": d - timedelta(days=5)})
    await db.escaped_bug_links.insert_one({"_id": "old", "run_id": "r0", "ticket_key": "SK-10", "bug_key": "SK-98",
                                           "bug_summary": "Old-run link", "confidence": "high",
                                           "bug_created": d.isoformat()})
    await db.escaped_bug_runs.insert_one({"_id": "r1", "project": "SK", "created_at": d})
    # The ticket being planned can be the escaped bug itself: never offered.
    await db.escaped_bug_links.insert_one({"_id": "self", "run_id": "r1", "ticket_key": "SK-12", "bug_key": "SK-1",
                                           "bug_summary": "Own bug", "confidence": "high",
                                           "bug_created": d.isoformat()})
    await db.escaped_bug_links.insert_one({"_id": "x", "run_id": "r1", "ticket_key": "SK-12", "bug_key": "SK-99",
                                           "bug_summary": "Picker title breaks mid-word", "confidence": "high",
                                           "bug_created": (d + timedelta(days=2)).isoformat()})
    # Never offered: the ticket's own plan, a batch plan with it, another repo, a failed run.
    await _seed_plan(db, run_id=4, plan_id=104, keys=["SK-1"], created=d,
                     body=_body("SK-1", ["🔴 Own line DatePicker.tsx"]))
    await _seed_plan(db, run_id=5, plan_id=105, keys=["SK-1", "SK-13"], created=d,
                     body=_body("SK-13", ["🔴 Batch line DatePicker.tsx"]))
    await _seed_plan(db, run_id=6, plan_id=106, keys=["SK-14"], created=d, repo="acme/other",
                     body=_body("SK-14", ["🔴 Other repo DatePicker.tsx"]))
    await _seed_plan(db, run_id=7, plan_id=107, keys=["SK-15"], created=d, status="failed",
                     body=_body("SK-15", ["🔴 Failed run DatePicker.tsx"]))

    out = await rh.retrieve(db, ticket_key="SK-1", development_info=_dev("src/forms/DatePicker.tsx"), now=NOW)
    offered = [(i.kind, i.ticket_key, i.plan_id) for i in out["items"]]
    # SK-11 is a Bug: its own happy path (the fix check) is offered beside its regression line.
    assert offered == [("escaped_bug", "SK-12", 103), ("failed_case", "SK-10", 101),
                       ("bug_ticket", "SK-11", 102), ("bug_ticket", "SK-11", 102)]
    assert "The fixed picker keeps Done visible. Expected: Done is visible" in [i.text for i in out["items"]]
    texts = " ".join(i.text for i in out["items"])
    for absent in ("Own line", "Batch line", "Other repo", "Failed run", "Mistaken mark", "Settings toggle",
                   "Old-run link", "Own bug"):
        assert absent not in texts
    assert "SK-12 plan 103" in out["block"] and "SK-10 plan 101" in out["block"]
    assert out["summary"]["candidate_plans"] == 3
    assert [o["ticket_key"] for o in out["summary"]["offered"]] == ["SK-12", "SK-10", "SK-11", "SK-11"]


@pytest.mark.asyncio
async def test_as_of_hides_history_recorded_later(db):
    """The bounce replay rewinds a plan; it must not see failures from after."""
    d = NOW - timedelta(days=20)
    await _seed_plan(db, run_id=1, plan_id=101, keys=["SK-10"], created=d,
                     body=_body("SK-10", [], cases_cite="src/forms/DatePicker.tsx:4"))
    await db.case_results.insert_one({"_id": 1, "plan_id": 101, "case_id": "happy_path:0", "status": "failed",
                                      "case_title": "Picker title", "created_at": d + timedelta(days=5)})
    early = await rh.retrieve(db, ticket_key="SK-1", development_info=_dev("src/forms/DatePicker.tsx"),
                              as_of=(d + timedelta(days=1)).isoformat())
    assert early["items"] == []
    late = await rh.retrieve(db, ticket_key="SK-1", development_info=_dev("src/forms/DatePicker.tsx"), now=NOW)
    assert [i.kind for i in late["items"]] == ["failed_case"]


@pytest.mark.asyncio
async def test_bug_lens_tests_match_on_the_analysed_files(db):
    d = NOW - timedelta(days=3)
    await db.runs.insert_one({"_id": 50, "status": "ok", "run_type": "bug_analysis", "ticket_keys": ["SK-77"],
                              "created_at": d})
    await db.bug_analyses.insert_one({
        "_id": 9, "run_id": 50, "created_at": d, "bug_summary": "Stray scrollbar in tab bar",
        "scope_of_impact": ["apps/web/src/calculator/desktop-calculator.module.css: tab styles"],
        "fix_explanation": "", "affected_flow": [],
        "regression_tests": ["Open Buyer Home Estimate and check no scrollbar appears in the tab bar"],
    })
    dev = _dev("apps/web/src/calculator/desktop-calculator.module.css")
    out = await rh.retrieve(db, ticket_key="SK-1", development_info=dev, now=NOW)
    assert [(i.kind, i.citation()) for i in out["items"]] == [("bug_lens", "SK-77 Bug Lens 9")]
    # Already shown as a same-parent seed: not shown twice.
    out = await rh.retrieve(db, ticket_key="SK-1", development_info=dev, now=NOW, exclude_bug_lens_keys=["SK-77"])
    assert out["items"] == []


@pytest.mark.asyncio
async def test_no_distinctive_files_means_no_queries(db):
    out = await rh.retrieve(db, ticket_key="SK-1", development_info=_dev("yarn.lock", "package.json"), now=NOW)
    assert out["items"] == [] and out["summary"]["skipped"]


def test_record_changed_files_stores_repo_and_path():
    prov = {}
    rh.record_changed_files(prov, _dev("src/forms/DatePicker.tsx", "yarn.lock"))
    assert prov["changed_files"] == [{"repo": REPO, "path": "src/forms/DatePicker.tsx"}]


# --- plan_service wiring ----------------------------------------------------------


class _Req:
    ticket_key = "SK-1"
    development_info = _dev("src/forms/DatePicker.tsx")


@pytest.mark.asyncio
async def test_disabled_history_is_not_read(monkeypatch):
    monkeypatch.setattr(settings, "regression_history_enabled", False)
    assert await plan_service._load_regression_history(_Req(), []) is None


@pytest.mark.asyncio
async def test_a_failed_read_is_recorded_not_raised(monkeypatch):
    monkeypatch.setattr(settings, "regression_history_enabled", True)

    async def boom(*a, **k):
        raise RuntimeError("down")

    monkeypatch.setattr(rh, "retrieve", boom)
    out = await plan_service._load_regression_history(_Req(), [])
    assert out["block"] == "" and "could not be read" in out["summary"]["error"]
