"""One QA pipeline (n34): the automatic run is the record; a hand worker fills its gaps.

Why this file exists
--------------------
The p3 re-measure (2026-12-14) found a hand-started qa-runner beside the
dispatcher's run on 12 of 15 tickets. Its passes went straight onto the
checklist, the ticket was passed from them, and the run's review was never
opened: 0 of 15 runs reviewed, so none counted toward p3.

These tests hold the merged pipeline:

* the gap lists only what the run left uncovered, and says which cases a
  worker cannot clear (unmerged PR, CI-only), and fills a wrong_build case
  only from a build proven to contain the fix;
* a gap worker's results land on the same run, under the same evidence rules,
  and never on a case the run covered;
* they are proposals until the run is reviewed, like any agent result;
* a ticket sign-off closes the run awaiting review as reviewed by the app's
  person, posts nothing, and the bot refuses to post that run afterwards.
"""

from __future__ import annotations

import pytest

from src.app.config import settings
from src.app.repositories import uat_run_repository
from src.app.services import uat_gap, uat_review, uat_runs
from src.app.services.uat_runs import RunRefused
from tests.test_uat_review import TrackerJira, _checked, _finished_run, _transition
from tests.test_uat_runs import _live_plan, _pass, _start, api, db  # noqa: F401


@pytest.fixture
def named_tester(monkeypatch):
    monkeypatch.setattr(settings, "qa_actor_email", "ram@example.com")


async def _run_with_ci_case(db, monkeypatch):
    """A reviewable run: happy_path:0 passed by its leg, happy_path:1 deferred to CI."""
    await _live_plan(db)
    run = await _start(db, monkeypatch)
    await uat_runs.record_result(db, run, leg="mobile", payload=_pass("happy_path:0", attempt_id=run.legs["mobile"]["attempt_id"]))
    await uat_runs.record_result(db, run, leg="api", payload={"attempt_id": run.legs["api"]["attempt_id"],
        "case_id": "happy_path:1", "status": "not_run",
        "not_run": {"code": "deferred_to_ci", "detail": "contract test in CI"}})
    from tests.test_uat_review import _finish_rounds
    return await _finish_rounds(db, run)


@pytest.mark.asyncio
async def test_gap_lists_only_uncovered_cases_and_which_a_worker_can_test(db, monkeypatch):
    run = await _run_with_ci_case(db, monkeypatch)
    assert run.status == "awaiting_review"

    out = await uat_gap.gap(db, run)

    ids = {g["id"]: g for g in out["gap"]}
    assert "happy_path:0" not in ids  # the leg passed it
    assert out["open"] is True and out["covered"] == 1 and out["total_cases"] == 5
    assert ids["happy_path:1"]["code"] == "deferred_to_ci"
    assert ids["happy_path:1"]["worker_can_try"] is False and "CI" in ids["happy_path:1"]["why_not"]
    # Unfinished by the leg: a worker with more access can try it. Routed
    # manual-only: a person's (manual_case_ids), still recordable, never a worker's.
    assert ids["edge_cases:0"]["code"] == "run_aborted" and ids["edge_cases:0"]["worker_can_try"]
    assert ids["edge_cases:1"]["code"] == "not_automatable" and ids["edge_cases:1"]["worker_can_try"]
    assert ids["edge_cases:1"]["capabilities"] == ["manual-only"]
    assert ids["edge_cases:0"]["case"]["title"] == "Rejects an empty basket"  # steps for the worker
    assert out["blocked_case_ids"] == ["happy_path:1"]
    assert set(out["worker_case_ids"]) == {"edge_cases:0", "regression_checklist:0"}
    assert out["manual_case_ids"] == ["edge_cases:1"]
    assert "edge_cases:1" not in out["read_only_case_ids"]
    assert out["capability_buckets"]["manual-only"] == ["edge_cases:1"]


@pytest.mark.asyncio
async def test_a_pass_from_elsewhere_is_not_a_gap(db, monkeypatch, api, named_tester):
    run = await _run_with_ci_case(db, monkeypatch)
    async with api as c:
        r = await c.post(f"/plans/{run.plan_id}/results", json={"case_id": "edge_cases:0", "status": "passed"})
        assert r.status_code == 200, r.text
    out = await uat_gap.gap(db, run)
    assert "edge_cases:0" not in {g["id"] for g in out["gap"]}


@pytest.mark.asyncio
async def test_gap_results_land_on_the_same_run_and_count_once_reviewed(db, monkeypatch):
    run = await _run_with_ci_case(db, monkeypatch)

    got = await uat_gap.record_gap_result(db, run, payload=_pass("edge_cases:0", client_id="g-1"),
                                          worker="W → QA · SK-1")
    assert got["recorded"] and got["counts"]["passed"] == 2

    rows = [r for r in await uat_run_repository.results_for_run(db, run.id) if r.case_id == "edge_cases:0"]
    assert rows[-1].leg == "gap" and rows[-1].source == "gap_runner"
    assert rows[-1].actor == {"kind": "agent", "name": "W → QA · SK-1", "leg": "gap", "run_id": run.id}
    assert (await uat_run_repository.get(db, run.id)).counts["passed"] == 2
    assert "edge_cases:0" not in {g["id"] for g in (await uat_gap.gap(db, run))["gap"]}
    # Replaying the same result writes nothing new.
    again = await uat_gap.record_gap_result(db, run, payload=_pass("edge_cases:0", client_id="g-1"))
    assert again == {"recorded": False, "duplicate": True, "result_id": got["result_id"]}
    # A proposal until the run is reviewed, like any agent result.
    assert "edge_cases:0" not in await _checked(db, run)

    run = await uat_run_repository.get(db, run.id)
    run = await uat_review.approve(db, run, next_step=None, notes=None, jira=TrackerJira(),
                                   transition=_transition([]))
    assert run.tracker["outcome"] == "posted"
    assert {"happy_path:0", "edge_cases:0"} <= await _checked(db, run)


@pytest.mark.asyncio
@pytest.mark.parametrize("case_id,payload,code", [
    ("happy_path:0", {}, "case_covered"),
    ("happy_path:1", {}, "not_worker_fixable"),
    ("nope:9", {}, "unknown_case_id"),
    ("edge_cases:0", {"evidence": []}, "evidence_required"),
    ("edge_cases:1", {"status": "not_run", "evidence": [], "not_run": {"code": "made_up", "detail": "x"}},
     "reason_required"),
])
async def test_gap_results_are_refused_off_the_gap_or_without_evidence(db, monkeypatch, case_id, payload, code):
    run = await _run_with_ci_case(db, monkeypatch)
    with pytest.raises(RunRefused) as e:
        await uat_gap.record_gap_result(db, run, payload={**_pass(case_id), **payload})
    assert e.value.code == code
    rows = await uat_run_repository.results_for_run(db, run.id)
    assert not any(r.source == "gap_runner" for r in rows)


@pytest.mark.asyncio
async def test_gap_is_closed_while_the_run_runs_and_after_review(db, monkeypatch):
    await _live_plan(db)
    running = await _start(db, monkeypatch)
    assert running.status == "running"
    with pytest.raises(RunRefused) as e:
        await uat_gap.record_gap_result(db, running, payload=_pass("edge_cases:0"))
    assert e.value.code == "not_awaiting_review"
    assert (await uat_gap.gap(db, running))["open"] is False


@pytest.mark.asyncio
async def test_signoff_closes_the_run_as_reviewed_and_never_posts(db, monkeypatch, named_tester):
    run = await _finished_run(db, monkeypatch)
    assert run.status == "awaiting_review"

    preview = await uat_gap.close_for_signoff(db, ticket_key="sk-1", outcome="pass", dry_run=True)
    assert [r["run_id"] for r in preview["closed"]] == [run.id]
    untouched = await uat_run_repository.get(db, run.id)
    assert untouched.status == "awaiting_review" and untouched.review is None

    out = await uat_gap.close_for_signoff(db, ticket_key="SK-1", outcome="pass", notes="passed from pass-ticket")
    assert out["reviewer"]["email"] == "ram@example.com" and out["closed"][0]["counts"]["passed"] == 1

    run = await uat_run_repository.get(db, run.id)
    assert run.status == "approved"
    assert run.review["decision"] == "approved" and run.review["actor"]["email"] == "ram@example.com"
    assert run.review["signoff"]["source"] == "pass-ticket" and run.review["signoff"]["outcome"] == "pass"
    assert run.tracker == {"outcome": "signed_off", "posted_by": "pass-ticket",
                           "posted_at": run.tracker["posted_at"]}
    assert "happy_path:0" in await _checked(db, run)  # the reviewed agent pass now counts

    jira = TrackerJira()
    for call in (uat_review.approve(db, run, next_step=None, notes=None, jira=jira),
                 uat_review.repost(db, run, jira=jira)):
        with pytest.raises(RunRefused) as e:
            await call
        assert e.value.code == "signed_off"
    assert jira.comments == [] and jira.uploads == []
    # A second sign-off finds nothing open.
    assert (await uat_gap.close_for_signoff(db, ticket_key="SK-1", outcome="pass"))["closed"] == []


@pytest.mark.asyncio
async def test_signoff_leaves_an_active_run_alone_and_refuses_a_bad_outcome(db, monkeypatch):
    await _live_plan(db)
    running = await _start(db, monkeypatch)
    out = await uat_gap.close_for_signoff(db, ticket_key="SK-1", outcome="fail")
    assert out["closed"] == [] and out["left_active"] == [{"run_id": running.id, "status": "running"}]
    assert (await uat_run_repository.get(db, running.id)).status == "running"
    with pytest.raises(RunRefused) as e:
        await uat_gap.close_for_signoff(db, ticket_key="SK-1", outcome="maybe")
    assert e.value.code == "bad_outcome"


@pytest.mark.asyncio
async def test_routes_gap_gap_result_and_signoff(db, monkeypatch, api, named_tester):
    run = await _run_with_ci_case(db, monkeypatch)
    async with api as c:
        r = await c.get("/tickets/SK-404/uat-gap")
        assert r.status_code == 404 and r.json()["detail"]["error"] == "no_run"
        r = await c.get("/tickets/sk-1/uat-gap")
        assert r.status_code == 200 and r.json()["run_id"] == run.id
        assert (await c.get(f"/uat-runs/{run.id}/gap")).json()["blocked_case_ids"] == ["happy_path:1"]

        r = await c.post(f"/uat-runs/{run.id}/gap/results", json={**_pass("happy_path:0"), "worker": "w"})
        assert r.status_code == 409 and r.json()["detail"]["error"] == "case_covered"
        r = await c.post(f"/uat-runs/{run.id}/gap/results", json={**_pass("edge_cases:1"), "worker": "w"})
        assert r.status_code == 200 and r.json()["recorded"] is True

        r = await c.post("/tickets/SK-1/uat-runs/signoff", json={"outcome": "pass", "dry_run": True})
        assert r.status_code == 200 and r.json()["closed"][0]["run_id"] == run.id
        assert (await uat_run_repository.get(db, run.id)).status == "awaiting_review"
        r = await c.post("/tickets/SK-1/uat-runs/signoff", json={"outcome": "fail"})
        assert r.status_code == 200 and r.json()["closed"][0]["counts"]["passed"] == 2
        r = await c.post("/tickets/SK-1/uat-runs/signoff", json={"outcome": "nope"})
        assert r.status_code == 422
    closed = await uat_run_repository.get(db, run.id)
    assert closed.status == "approved" and closed.review["signoff"]["outcome"] == "fail"


# --- wrong_build: fillable with a proven build (SK-3280 run 246) ------------------
#
# The leg's simulator had a stale app, so 15 cases were Not Run wrong_build. A
# worker built the app from main (holding the fix) and tested by hand; the gap
# refused it as not_worker_fixable. Now a worker clears wrong_build only with
# tested_build naming a commit GitHub shows contains every fix commit.

FIX = "aaaaaaa1"  # TARGETS' MOBILE merge commit in tests.test_uat_runs


def _compare(answers):
    """A fake GitHub compare: ``answers[(fix, head)]`` is the status, or None (failed)."""
    calls = []

    async def compare(repo, base, head):
        calls.append((repo, base, head))
        status = answers.get((base, head), "missing")
        if status is None:
            return None
        if isinstance(status, Exception):
            raise status
        return {"status": status, "ahead_by": 0, "behind_by": 3 if status == "behind" else 0}
    compare.calls = calls
    return compare


async def _run_with_wrong_build(db, monkeypatch, *, waiting=False):
    """happy_path:0 passed; happy_path:1 deferred to CI; edge_cases:0 Not Run wrong_build."""
    from tests.test_uat_runs import API, MOBILE

    await _live_plan(db)
    builds = [{"repo": MOBILE, "status": "included", "detail": None, "merge_commit": FIX},
              {"repo": API, "status": "unverified", "detail": None, "merge_commit": "bbbbbbb2"}]
    run = await _start(db, monkeypatch, builds=builds)
    await uat_runs.record_result(db, run, leg="mobile", payload=_pass("happy_path:0", attempt_id=run.legs["mobile"]["attempt_id"]))
    await uat_runs.record_result(db, run, leg="api", payload={"attempt_id": run.legs["api"]["attempt_id"],
        "case_id": "happy_path:1", "status": "not_run",
        "not_run": {"code": "deferred_to_ci", "detail": "contract test in CI"}})
    if waiting:
        from src.app.db.base import utcnow
        await uat_runs.record_result(db, run, leg="mobile", payload={
            "attempt_id": run.legs["mobile"]["attempt_id"], "case_id": "regression_checklist:0",
            "status": "not_run", "not_run": {"code": "deferred_to_ci", "detail": "contract test"}})
        run.waiting_since = utcnow()
        await uat_run_repository.save(db, run)
    leg = run.routing["edge_cases:0"]["leg"]
    await uat_runs.record_result(db, run, leg=leg, payload={"attempt_id": run.legs[leg]["attempt_id"],
        "case_id": "edge_cases:0", "status": "not_run",
        "not_run": {"code": "waiting_for_build" if waiting else "wrong_build", "detail": "the simulator app predates the fix"}})
    from tests.test_uat_review import _finish_rounds
    run = await _finish_rounds(db, run)
    assert run.status == "awaiting_review"
    return run


def _wb_entry(out):
    return next(g for g in out["gap"] if g["id"] == "edge_cases:0")


@pytest.mark.asyncio
async def test_wrong_build_is_listed_as_fillable_with_the_fix_commits(db, monkeypatch):
    run = await _run_with_wrong_build(db, monkeypatch)
    out = await uat_gap.gap(db, run)
    g = _wb_entry(out)
    assert g["code"] == "wrong_build" and g["worker_can_try"] is True and g["why_not"] is None
    assert {f["commit"] for f in g["needs_build"]["fix_commits"]} == {FIX}
    assert "with a build containing" in g["needs_build"]["how"] and FIX in g["needs_build"]["how"]
    assert "edge_cases:0" in out["worker_case_ids"] and out["build_proof_case_ids"] == ["edge_cases:0"]
    assert out["blocked_case_ids"] == ["happy_path:1"]  # deferred_to_ci stays blocked


@pytest.mark.asyncio
async def test_wrong_build_with_a_proven_build_is_recorded_with_its_proof(db, monkeypatch):
    run = await _run_with_wrong_build(db, monkeypatch)
    compare = _compare({(FIX, "03e2983c"): "ahead"})
    payload = _pass("edge_cases:0", client_id="wb-1",
                    tested_build={"commit": "03E2983C", "source": "PilotDev built from origin/main"})
    got = await uat_gap.record_gap_result(db, run, payload=payload, worker="W → QA · SK-3280",
                                          compare=compare)
    assert got["recorded"]
    assert compare.calls and all(c[1:] == (FIX, "03e2983c") for c in compare.calls)
    row = [r for r in await uat_run_repository.results_for_run(db, run.id) if r.case_id == "edge_cases:0"][-1]
    assert row.status == "passed" and row.leg == "gap" and row.observed_build == "03e2983c"
    assert row.actor["cleared"] == "wrong_build" and row.actor["name"] == "W → QA · SK-3280"
    proof = row.build_proof
    assert proof["cleared_code"] == "wrong_build" and "predates the fix" in proof["cleared_detail"]
    assert proof["tested"] == [{"repo": None, "commit": "03e2983c", "source": "PilotDev built from origin/main"}]
    assert all(c["contains"] is True for c in proof["checks"])
    # The review shows it.
    view = await uat_review.review_view(db, await uat_run_repository.get(db, run.id))
    case = next(c for c in view["cases"] if c["id"] == "edge_cases:0")
    assert case["result"]["build_proof"]["cleared_code"] == "wrong_build"
    assert case["result"]["observed_build"] == "03e2983c"


@pytest.mark.asyncio
async def test_a_bare_sha_in_observed_build_counts_as_the_proof(db, monkeypatch):
    run = await _run_with_wrong_build(db, monkeypatch)
    got = await uat_gap.record_gap_result(
        db, run, payload=_pass("edge_cases:0", observed_build="03e2983c"),
        compare=_compare({(FIX, "03e2983c"): "identical"}))
    assert got["recorded"]


@pytest.mark.asyncio
@pytest.mark.parametrize("extra,answers,code,words", [
    ({}, {}, "build_unproven", "mark-gap.sh --build"),
    ({"observed_build": "Pilot (Dev) v1.0.0 (1)"}, {}, "build_unproven", "tested_build"),
    ({"tested_build": {"commit": "3327c45"}}, {(FIX, "3327c45"): "behind"}, "build_lacks_fix", "behind"),
    ({"tested_build": {"commit": "3327c45"}}, {(FIX, "3327c45"): "diverged"}, "build_lacks_fix", "diverged"),
    ({"tested_build": {"commit": "03e2983c"}}, {(FIX, "03e2983c"): None}, "build_unproven", "GitHub compare failed"),
    ({"tested_build": {"commit": "03e2983c"}}, {(FIX, "03e2983c"): RuntimeError("boom")}, "build_unproven", "boom"),
    ({"tested_build": {"commit": "03e2983c", "repo": "acme/other"}}, {}, "build_unproven", "no tested commit"),
    ({"tested_build": {"commit": "not-a-sha"}}, {}, "bad_tested_build", "hex sha"),
])
async def test_wrong_build_is_refused_without_a_proven_build(db, monkeypatch, extra, answers, code, words):
    run = await _run_with_wrong_build(db, monkeypatch)
    with pytest.raises(RunRefused) as e:
        await uat_gap.record_gap_result(db, run, payload={**_pass("edge_cases:0"), **extra},
                                        compare=_compare(answers))
    assert e.value.code == code and words in e.value.message
    rows = await uat_run_repository.results_for_run(db, run.id)
    assert not any(r.source == "gap_runner" for r in rows)  # fail closed: nothing recorded


@pytest.mark.asyncio
async def test_no_github_access_fails_closed(db, monkeypatch):
    run = await _run_with_wrong_build(db, monkeypatch)

    async def no_token(repo, base, head):
        return None
    monkeypatch.setattr("src.app.github_client.GitHubClient.compare_commits",
                        lambda self, *a: no_token(*a))
    with pytest.raises(RunRefused) as e:
        await uat_gap.record_gap_result(db, run, payload={
            **_pass("edge_cases:0"), "tested_build": {"commit": "03e2983c"}})
    assert e.value.code == "build_unproven"


@pytest.mark.asyncio
async def test_a_proof_never_overwrites_a_covered_case_or_clears_other_codes(db, monkeypatch):
    run = await _run_with_wrong_build(db, monkeypatch)
    ok = _compare({(FIX, "03e2983c"): "ahead", ("bbbbbbb2", "03e2983c"): "ahead"})
    proof = {"tested_build": {"commit": "03e2983c"}}
    with pytest.raises(RunRefused) as e:
        await uat_gap.record_gap_result(db, run, payload={**_pass("happy_path:0"), **proof}, compare=ok)
    assert e.value.code == "case_covered"
    with pytest.raises(RunRefused) as e:
        await uat_gap.record_gap_result(db, run, payload={**_pass("happy_path:1"), **proof}, compare=ok)
    assert e.value.code == "not_worker_fixable"
    assert ok.calls == []  # neither reached the build check


def test_wrong_build_with_no_fix_commit_stays_blocked():
    g = uat_gap._gap_entry({"id": "x:0", "builds": [{"repo": "a/b", "merge_commit": None}],
                            "result": {"status": "not_run", "not_run": {"code": "wrong_build", "detail": "d"}}})
    assert g["worker_can_try"] is False and "no fix commit" in g["why_not"] and g["needs_build"] is None


@pytest.mark.asyncio
async def test_route_takes_tested_build(db, monkeypatch, api):
    run = await _run_with_wrong_build(db, monkeypatch)
    async with api as c:
        r = await c.post(f"/uat-runs/{run.id}/gap/results", json={**_pass("edge_cases:0"), "worker": "w"})
        assert r.status_code == 409 and r.json()["detail"]["error"] == "build_unproven"
        assert "--build" in r.json()["detail"]["message"]
        g = (await c.get(f"/uat-runs/{run.id}/gap")).json()
        assert g["build_proof_case_ids"] == ["edge_cases:0"]


# --- waiting_for_build: fillable from a worker's own proven build (n61, SK-3488) ---
#
# The bot marks a case waiting_for_build while the environment lacks the fix,
# and that refused every gap result as not_worker_fixable, even from a worker
# that had built and tested a commit holding the fix. Now a result carrying
# tested_build goes through the same fail-closed proof as wrong_build; one
# without it is still refused.

async def _run_waiting_for_build(db, monkeypatch):
    """happy_path:0 passed; happy_path:1 deferred to CI; edge_cases:0 Not Run
    waiting_for_build, as a run left after the build wait ran out."""
    # The wait expires during the run. A finished leg cannot append a result.
    monkeypatch.setattr(uat_runs.settings, "uat_build_wait_hours", 0)
    run = await _run_with_wrong_build(db, monkeypatch, waiting=True)
    assert run.status == "awaiting_review"
    return run


@pytest.mark.asyncio
async def test_waiting_for_build_is_blocked_but_offers_the_build_override(db, monkeypatch):
    run = await _run_waiting_for_build(db, monkeypatch)
    out = await uat_gap.gap(db, run)
    g = _wb_entry(out)
    assert g["code"] == "waiting_for_build" and g["worker_can_try"] is False
    assert {f["commit"] for f in g["build_override"]["fix_commits"]} == {FIX}
    assert "edge_cases:0" in out["blocked_case_ids"] and "edge_cases:0" not in out["worker_case_ids"]
    assert out["build_override_case_ids"] == ["edge_cases:0"]


@pytest.mark.asyncio
async def test_waiting_for_build_with_a_build_holding_the_fix_is_recorded(db, monkeypatch):
    run = await _run_waiting_for_build(db, monkeypatch)
    compare = _compare({(FIX, "03e2983c"): "ahead"})
    payload = _pass("edge_cases:0", client_id="wfb-1",
                    tested_build={"commit": "03e2983c", "source": "PilotDev built from origin/main"})
    got = await uat_gap.record_gap_result(db, run, payload=payload, worker="W → QA · SK-3488",
                                          compare=compare)
    assert got["recorded"]
    assert compare.calls and all(c[1:] == (FIX, "03e2983c") for c in compare.calls)
    row = [r for r in await uat_run_repository.results_for_run(db, run.id) if r.case_id == "edge_cases:0"][-1]
    assert row.status == "passed" and row.leg == "gap" and row.observed_build == "03e2983c"
    assert row.actor["cleared"] == "waiting_for_build"
    assert row.build_proof["cleared_code"] == "waiting_for_build"
    assert all(c["contains"] is True for c in row.build_proof["checks"])


@pytest.mark.asyncio
async def test_waiting_for_build_with_a_build_lacking_the_fix_is_refused(db, monkeypatch):
    run = await _run_waiting_for_build(db, monkeypatch)
    with pytest.raises(RunRefused) as e:
        await uat_gap.record_gap_result(
            db, run, payload={**_pass("edge_cases:0"), "tested_build": {"commit": "3327c45"}},
            compare=_compare({(FIX, "3327c45"): "behind"}))
    assert e.value.code == "build_lacks_fix"
    rows = await uat_run_repository.results_for_run(db, run.id)
    assert not any(r.source == "gap_runner" for r in rows)


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", [{}, {"observed_build": "03e2983c"}])
async def test_waiting_for_build_without_tested_build_stays_not_worker_fixable(db, monkeypatch, extra):
    run = await _run_waiting_for_build(db, monkeypatch)
    compare = _compare({(FIX, "03e2983c"): "ahead"})
    with pytest.raises(RunRefused) as e:
        await uat_gap.record_gap_result(db, run, payload={**_pass("edge_cases:0"), **extra},
                                        compare=compare)
    assert e.value.code == "not_worker_fixable" and "waiting for a deploy" in e.value.message
    assert "--build" in e.value.message  # says how to fill it
    assert compare.calls == []


def test_waiting_for_build_with_no_fix_commit_has_no_override():
    g = uat_gap._gap_entry({"id": "x:0", "builds": [{"repo": "a/b", "merge_commit": None}],
                            "result": {"status": "not_run",
                                       "not_run": {"code": "waiting_for_build", "detail": "d"}}})
    assert g["worker_can_try"] is False and g["build_override"] is None
