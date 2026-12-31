"""One QA pipeline (n34): the automatic run is the record, a hand worker fills its gaps.

The p3 re-measure (2026-12-14) found a hand-started qa-runner testing beside
the dispatcher's run on 12 of 15 tickets, writing its passes straight onto the
checklist (``runner_mark``), and the ticket passed from those marks while the
run's review was never opened: 0 of 15 runs reviewed, so none counted.

Now there is one pipeline:

1. The dispatcher's UAT run is the source of truth.
2. ``gap`` lists the cases that run left uncovered (no pass or failure, and no
   counting pass from elsewhere), each with whether a hand worker can do
   anything about it. A worker is started for those cases only, and
   ``record_gap_result`` writes its results onto the same run (leg ``gap``),
   with the same evidence rules as a dispatcher leg. They are proposals like
   any agent result: they count once the run is reviewed.
3. ``close_for_signoff``: when the ticket is passed or failed (pass-ticket),
   the open ``awaiting_review`` run is closed as reviewed, by the person the
   app acts for, via the sign-off. The sign-off already wrote the QA note and
   moved the ticket, so nothing is posted and a later Approve or re-post of
   that run is refused (``signed_off``).
"""

from __future__ import annotations

import logging
import re
import uuid
from typing import Any

from motor.motor_asyncio import AsyncIOMotorDatabase

from ..db.base import utcnow
from ..db.models.uat_run import UatRun
from ..repositories import case_result_repository, uat_run_repository
from .uat_runs import (
    RunRefused, _record, _skips, case_backend_check, check_backend_evidence, counts, latest_by_case, run_view,
    validate_result,
)
from .. import backend_check, runner_capabilities

logger = logging.getLogger(__name__)

GAP_LEG = "gap"
GAP_SOURCE = "gap_runner"
DEFAULT_WORKER = "qa-runner (gap)"
# A gap worker records only while the run waits for its review: before that a
# dispatcher leg may still be running the case, and after it the decision is made.
GAP_OPEN_STATUSES = ("awaiting_review",)
SIGNOFF_OUTCOMES = ("pass", "fail")
SIGNOFF_TRACKER_OUTCOME = "signed_off"

# Not Run codes a hand worker cannot clear by testing: the code under test is
# not the fix yet, or the case is someone else's to run. Every other code (a
# missing simulator, OS setting, fixture, token, permission, or no result at
# all) is something a worker with more access than a headless leg can try.
WORKER_CANNOT_FIX: dict[str, str] = {
    "pr_not_merged": "the change is not merged",
    "waiting_for_build": "waiting for a deploy",
    "deferred_to_ci": "CI runs this; not a hand test",
    "plan_changed": "the plan changed after the run started; rerun on the live plan",
}

# Not Run codes a worker clears only with proof that it tested a build holding
# the fix (SK-3280 run 246: the leg's simulator had a stale app, a worker built
# one from main and tested it). The result must name the commit it tested
# (``tested_build``), and the server shows that commit contains every fix
# commit of the case's builds before it records anything. Fail-closed.
BUILD_PROOF_CODES = frozenset({"wrong_build"})

# Not Run codes in WORKER_CANNOT_FIX that a worker may still clear when it
# brings a build of its own (n61, SK-3488): the run waits for the environment
# to get the fix, but a worker that built and tested a commit holding it has
# what the wait was for. Only with ``tested_build`` in the result, and through
# the same fail-closed proof as wrong_build; without it the case stays
# not_worker_fixable.
BUILD_OVERRIDE_CODES = frozenset({"waiting_for_build"})

_SHA = re.compile(r"^[0-9a-fA-F]{7,40}$")


async def runs_touching(db: AsyncIOMotorDatabase, ticket_key: str, *, limit: int = 20) -> list[UatRun]:
    """Runs on `ticket_key`, or on a group plan that covers it, newest first."""
    from ..db import crud

    key = ticket_key.upper()
    return await crud.find_many(
        db, UatRun, {"$or": [{"ticket_key": key}, {"covered_keys": key}]},
        sort=[("_id", -1)], limit=limit)


async def run_for_gap(db: AsyncIOMotorDatabase, ticket_key: str) -> UatRun | None:
    """The ticket's newest run awaiting review, else its newest run of any status."""
    runs = await runs_touching(db, ticket_key)
    for run in runs:
        if run.status in GAP_OPEN_STATUSES:
            return run
    return runs[0] if runs else None


def _gap_entry(case: dict, shared: dict[str, str] | None = None) -> dict | None:
    """The case as a gap, or None when the run covered it."""
    if case.get("skipped"):
        return None  # a counting pass from elsewhere (a person, an approved run)
    result = case.get("result")
    if result and result.get("status") in ("passed", "failed"):
        return None
    not_run = (result or {}).get("not_run") or case.get("routed_not_run") or None
    code = (not_run or {}).get("code")
    cannot = WORKER_CANNOT_FIX.get(code or "")
    needs_build = build_override = None
    if code in BUILD_OVERRIDE_CODES:
        fixes = fix_commits_for(case)
        if fixes:
            build_override = {"fix_commits": fixes}
    if code in BUILD_PROOF_CODES:
        fixes = fix_commits_for(case)
        if fixes:
            want = ", ".join(f"{f['repo']}@{f['commit'][:9]}" for f in fixes)
            needs_build = {"fix_commits": fixes,
                           "how": f"with a build containing {want}: record with tested_build "
                                  f"(mark-gap.sh --build <sha>) naming the commit you tested"}
        else:
            cannot = ("the run's builds record no fix commit for this case, so no build can be "
                      "shown to contain the fix")
    labels = runner_capabilities.labels_for(case, shared=shared)
    return {
        "id": case["id"], "section": case.get("section"), "title": case.get("title"),
        "surface": case.get("surface"), "repos": case.get("repos") or [],
        # What a runner needs beyond a browser and the APIs (n73): needs-sim,
        # needs-card-host, needs-vault-caps, needs-sentry. ``capability_why``
        # says what in the stored plan gave each one.
        "capabilities": [lb["label"] for lb in labels],
        "capability_why": {lb["label"]: lb["why"] for lb in labels},
        "vault_paths": next((lb.get("vault_paths") for lb in labels if lb.get("vault_paths")), None),
        # n77: for a needs-sentry case, {command, ready, owner, note}: the
        # `testplan sentry-check` command, or who must get a token into Vault.
        "sentry": next((lb.get("sentry") for lb in labels if lb.get("sentry")), None),
        "dispatcher_leg": case.get("leg"),
        "code": code or "no_result",
        "detail": (not_run or {}).get("detail") or (
            "the pass this case was skipped for was withdrawn; nothing ran it"
            if case.get("skip_withdrawn") else "no result recorded"),
        "last_source": (result or {}).get("source"),
        "worker_can_try": cannot is None,
        "why_not": cannot,
        # Set for a wrong_build case: fillable only from a build holding these commits.
        "needs_build": needs_build,
        # Set for a waiting_for_build case with fix commits: a result carrying
        # tested_build is checked against these instead of refused (n61).
        "build_override": build_override,
        # Set when the case's Expected is a backend effect: a pass needs a
        # backend check (mark-gap.sh --backend-check, n63).
        "backend_check": case.get("backend_check"),
        "case": case.get("case"),
    }


def fix_commits_for(case: dict) -> list[dict]:
    """``[{"repo", "commit"}]``: the merged fix commit of each repo the case runs on."""
    out, seen = [], set()
    for b in case.get("builds") or []:
        repo, sha = b.get("repo"), b.get("merge_commit")
        if repo and sha and (repo, sha) not in seen:
            seen.add((repo, sha))
            out.append({"repo": repo, "commit": sha})
    return out


async def group_membership(db: AsyncIOMotorDatabase, ticket_key: str, run: UatRun) -> dict | None:
    """Why `run`, recorded on another ticket, is ``ticket_key``'s: a group plan.

    None when the run is the ticket's own. Otherwise ``{plan_id, host_key,
    role, message}`` with message "<KEY> is a group member of plan <ID> hosted
    by <HOST_KEY>" (SK-3478, plan 940 on SK-3480). The host is the one
    ``live_plan`` records for the run's plan, else the plan's run's
    ``batch_host_key``, else the ticket the run is recorded on (a group run is
    recorded on its host). Never raises: a failed read still explains the run.
    """
    key = ticket_key.upper()
    if (run.ticket_key or "").upper() == key:
        return None
    host = None
    try:
        from . import live_plan

        res = await live_plan.resolve(db, key)
        lp = next((lp for lp in res.live if lp.plan.id == run.plan_id), None)
        if lp is not None:
            host = lp.host_key
        if host is None:
            from ..db import crud
            from ..db.models.plan import GeneratedPlan
            from ..db.models.run import Run

            plan = await crud.find_one(db, GeneratedPlan, {"_id": run.plan_id})
            prun = await crud.find_one(db, Run, {"_id": plan.run_id}) if plan else None
            host = str(getattr(prun, "batch_host_key", None) or "").upper() or None
    except Exception as e:  # noqa: BLE001 — the run itself still names its host
        logger.warning("uat-gap: group plan host for %s (plan %s) unreadable: %s", key, run.plan_id, e)
    host = host or (run.ticket_key or "").upper()
    return {"ticket_key": key, "plan_id": run.plan_id, "host_key": host,
            "run_ticket_key": run.ticket_key,
            "message": f"{key} is a group member of plan {run.plan_id} hosted by {host}"}


async def gap(db: AsyncIOMotorDatabase, run: UatRun, *, ticket_key: str | None = None) -> dict:
    """What `run` left uncovered, and which of it a hand worker may test.

    ``worker_case_ids`` is the list to hand a gap worker. ``open`` says
    whether the run takes gap results now (it awaits review).
    ``ticket_key`` is the ticket asked about: when the run is recorded on
    another ticket (a group plan), ``group_member`` and ``message`` say so.
    Each gap carries ``capabilities``; ``capability_buckets`` groups the
    worker's and the manual cases by them and ``read_only_case_ids`` is what a
    worker with no simulator and no AI client can run (n73).
    ``manual_case_ids`` are open cases labelled ``manual-only``: a person runs
    them (they still take a gap result), so they are in neither
    ``worker_case_ids`` nor ``read_only_case_ids``.
    """
    view = await run_view(db, run)
    shared = view.get("shared_preconditions") or {}
    gaps = [g for g in (_gap_entry(c, shared) for c in view["cases"]) if g is not None]
    sets = case_sets(gaps)
    member = await group_membership(db, ticket_key, run) if ticket_key else None
    return {
        "requested_key": (ticket_key or run.ticket_key).upper(),
        # Set when the run is another ticket's group run (SK-3478 in plan 940).
        "group_member": member,
        "message": member["message"] if member else None,
        "run_id": run.id, "ticket_key": run.ticket_key, "covered_keys": run.covered_keys,
        "status": run.status, "open": run.status in GAP_OPEN_STATUSES,
        "plan_id": run.plan_id, "plan_version": run.plan_version,
        "progress_key": run.progress_key, "evidence_dir": run.evidence_dir,
        "counts": view["counts"], "total_cases": len(view["cases"]),
        "covered": len(view["cases"]) - len(gaps),
        "gap": gaps,
        **sets,
    }


def case_sets(gaps: list[dict]) -> dict:
    """The id lists of a gap payload, from its ``_gap_entry`` entries.

    A ``manual-only`` case is a person's: it stays recordable (``worker_can_try``)
    but is in ``manual_case_ids``, never ``worker_case_ids`` or
    ``read_only_case_ids`` (SK-3371 run 292 said "a read-only worker can run 5"
    of five manual cases).
    """
    manual = runner_capabilities.MANUAL_ONLY
    manual_ids = [g["id"] for g in gaps if g["worker_can_try"] and manual in (g.get("capabilities") or [])]
    worker_ids = [g["id"] for g in gaps if g["worker_can_try"] and manual not in (g.get("capabilities") or [])]
    return {
        "worker_case_ids": worker_ids,
        # Open cases a person runs (manual-only): not a worker's, still recordable.
        "manual_case_ids": manual_ids,
        "capability_buckets": runner_capabilities.buckets(gaps, worker_ids + manual_ids),
        "read_only_case_ids": runner_capabilities.read_only_runnable(gaps, worker_ids),
        "blocked_case_ids": [g["id"] for g in gaps if not g["worker_can_try"]],
        # The subset of worker_case_ids a worker fills only with a build proof.
        "build_proof_case_ids": [g["id"] for g in gaps if g["worker_can_try"] and g.get("needs_build")],
        # Blocked cases a worker may still fill with tested_build naming a
        # build proven to hold the fix (waiting_for_build, n61).
        "build_override_case_ids": [g["id"] for g in gaps if g.get("build_override")],
    }


def tested_builds(payload: dict) -> list[dict]:
    """``[{"repo", "commit", "source"}]`` the worker says it tested, or RunRefused.

    ``tested_build`` is one ``{commit, source?, repo?}`` or a list of them; a
    bare sha in ``observed_build`` counts as one with no repo. A commit with
    no repo stands for every repo of the case.
    """
    raw = payload.get("tested_build")
    items = raw if isinstance(raw, list) else [raw] if raw else []
    if not items and _SHA.match(str(payload.get("observed_build") or "").strip()):
        items = [{"commit": payload["observed_build"].strip(), "source": "observed_build"}]
    out = []
    for it in items:
        if isinstance(it, str):
            it = {"commit": it}
        commit = str((it or {}).get("commit") or "").strip() if isinstance(it, dict) else ""
        if not _SHA.match(commit):
            raise RunRefused("bad_tested_build",
                             f"tested_build commit must be a 7-40 character hex sha, got {commit!r}",
                             status=422)
        out.append({"repo": (it.get("repo") or "").strip() or None, "commit": commit.lower(),
                    "source": (str(it.get("source") or "").strip() or None)})
    return out


async def prove_build(fixes: list[dict], tested: list[dict], *, compare=None) -> dict:
    """Whether the tested build(s) contain every fix commit. Never raises.

    ``proven`` is True only when every fix was compared and found in the
    tested commit for its repo. ``missing`` lists fixes shown absent;
    ``unknown`` the ones nobody could tell (no tested commit for the repo, no
    GitHub access, a failed compare): both refuse.
    """
    from .. import mobile_build
    from ..db.base import utcnow

    if compare is None:
        try:
            from ..github_client import GitHubClient

            compare = GitHubClient().compare_commits
        except Exception as e:
            logger.warning("no GitHub client for the gap build proof: %s", e)
    if compare is not None:
        # A fix merged in a repo that moved (REPO_MOVES) is compared in the
        # repo it moved to, translated through the move's commit map (n60).
        from ..repo_moves import following_moves

        compare = following_moves(compare)
    checks, missing, unknown = [], [], []
    for f in fixes:
        repo, fix = f["repo"], f["commit"]
        head = next((t for t in tested if t["repo"] == repo), None) or next(
            (t for t in tested if t["repo"] is None), None)
        if head is None:
            why, ok = f"no tested commit named for {repo}", None
        else:
            try:
                ok, why = await mobile_build._contains_remote(compare, repo, fix, head["commit"])
            except Exception as e:
                ok, why = None, f"{type(e).__name__}: {e}"
        check = {"repo": repo, "fix": fix, "tested": head["commit"] if head else None,
                 "contains": ok, "why": why}
        checks.append(check)
        if ok is False:
            missing.append(check)
        elif ok is None:
            unknown.append(check)
    return {"proven": bool(fixes) and not missing and not unknown,
            "fix_commits": fixes, "tested": tested, "checks": checks,
            "missing": missing, "unknown": unknown, "checked_at": utcnow().isoformat()}


def _describe(check: dict) -> str:
    t = (check.get("tested") or "?")[:9]
    return (f"{check['repo']} {t} vs fix {check['fix'][:9]}"
            + (f": {check['why']}" if check.get("why") else ""))


async def _refresh_counts(db, run: UatRun) -> dict[str, int]:
    """Recount the run after a late result, without rewriting the rest of it."""
    results = await uat_run_repository.results_for_run(db, run.id)
    latest = latest_by_case(results)
    skipped, unresolved = await _skips(db, run, latest)
    tally = counts(results, skipped, unresolved)
    await db[UatRun.__collection__].update_one(
        {"_id": run.id}, {"$set": {"counts": tally, "updated_at": utcnow()}})
    return tally


async def record_gap_result(db: AsyncIOMotorDatabase, run: UatRun, *, payload: dict,
                            worker: str | None = None, compare=None) -> dict:
    """One gap worker result, written onto `run` as leg ``gap``.

    Idempotent on ``client_id``. Refused: a run not awaiting review, a case
    outside the run, a case the run already covered (``case_covered``) or one
    no worker can clear (``not_worker_fixable``; a ``waiting_for_build`` case
    sent with ``tested_build`` is instead checked like ``wrong_build``), and the
    same evidence and
    reason rules as a dispatcher leg. A ``wrong_build`` case is recorded only
    with ``tested_build`` naming a commit shown (GitHub compare) to contain
    every fix commit of the case: no proof or an unknown answer is
    ``build_unproven``, a commit without the fix ``build_lacks_fix``. The proof
    is kept on the result (``build_proof``) for the review.
    """
    client_id = payload.get("client_id")
    if client_id:
        dup = await uat_run_repository.result_by_client_id(db, client_id)
        if dup is not None:
            return {"recorded": False, "duplicate": True, "result_id": dup.id}
    if run.status not in GAP_OPEN_STATUSES:
        raise RunRefused("not_awaiting_review",
                         f"run {run.id} is {run.status}; gap results go on a run awaiting review")
    case_id = payload.get("case_id")
    if case_id not in run.routing:
        raise RunRefused("unknown_case_id", f"{case_id!r} names no case in run {run.id}",
                         status=422, known=sorted(run.routing))
    current = await gap(db, run)
    entry = next((g for g in current["gap"] if g["id"] == case_id), None)
    if entry is None:
        raise RunRefused("case_covered",
                         f"run {run.id} already has a pass or failure for {case_id}; "
                         "a gap worker tests only uncovered cases",
                         worker_case_ids=current["worker_case_ids"])
    needs_build = entry.get("needs_build")
    if not entry["worker_can_try"] and entry.get("build_override") and payload.get("tested_build"):
        needs_build = entry["build_override"]
    elif not entry["worker_can_try"]:
        hint = ("; if you built and tested a commit holding the fix, re-send with tested_build "
                "(mark-gap.sh --build <sha> --build-source \"<how built>\")"
                if entry.get("build_override") else "")
        raise RunRefused("not_worker_fixable",
                         f"{case_id} is Not Run {entry['code']}: {entry['why_not']}{hint}",
                         worker_case_ids=current["worker_case_ids"])
    payload = await _with_worker_backend_check(db, run, case_id, payload)
    status, evidence, not_run = validate_result(payload)
    try:
        await check_backend_evidence(db, run, case_id, status, evidence)
    except RunRefused as e:
        if e.code == "backend_check":
            e.message += (". A gap worker who saw the effect itself sends it as backend_check "
                          "{source, query, observed, observed_at} (mark-gap.sh --backend-check "
                          f"<{'|'.join(backend_check.WORKER_SOURCES)}> --backend-query … "
                          "--backend-observed … --backend-observed-at <RFC 3339>)")
        raise
    build_proof = None
    observed_build = payload.get("observed_build")
    if needs_build:
        build_proof = await _require_build_proof(run, case_id, {**entry, "needs_build": needs_build},
                                                 payload, compare=compare)
        observed_build = ", ".join(
            (f"{t['repo']}@" if t["repo"] else "") + t["commit"] for t in build_proof["tested"])
    name = (worker or "").strip() or DEFAULT_WORKER
    actor = {"kind": "agent", "name": name, "leg": GAP_LEG, "run_id": run.id}
    if build_proof:
        actor["cleared"] = entry["code"]
    try:
        row = await _record(
            db, run, case_id=case_id, status=status, actor=actor, source=GAP_SOURCE,
            not_run=not_run, evidence=evidence, leg=GAP_LEG, client_id=client_id,
            flaky=bool(payload.get("flaky")), attempts=int(payload.get("attempts") or 1),
            started_at=payload.get("started_at"), finished_at=payload.get("finished_at"),
            observed_environment=payload.get("observed_environment"),
            observed_build=observed_build,
            failure_group=payload.get("failure_group"),
            build_proof=build_proof,
        )
    except Exception as e:
        if client_id and type(e).__name__ == "DuplicateKeyError":
            dup = await uat_run_repository.result_by_client_id(db, client_id)
            return {"recorded": False, "duplicate": True, "result_id": dup.id if dup else None}
        raise
    tally = await _refresh_counts(db, run)
    return {"recorded": True, "duplicate": False, "result_id": row.id, "counts": tally}


async def _with_worker_backend_check(db, run: UatRun, case_id: str, payload: dict) -> dict:
    """``payload`` with the worker's backend check as an evidence item (n63), or RunRefused.

    A gap worker has no record_backend_check, so a bare ``backend_check``
    evidence item from it has nothing behind it: refused. Its own check comes
    in ``backend_check`` {source, query, observed, observed_at}, is held to
    ``backend_check.worker_evidence`` and becomes the same item a runner check
    gives, marked ``recorded_by: worker``. Sent for a case whose Expected is no
    backend effect, it is refused (``backend_check_not_needed``): a wrong case
    id is caught rather than recorded, and http / log evidence already carries
    a backend read on any other case.
    """
    evidence = payload.get("evidence")
    if isinstance(evidence, list) and backend_check.backend_items(evidence):
        raise RunRefused("backend_check_evidence",
                         "a gap result cannot carry a bare backend_check evidence item; send what you "
                         "observed as backend_check {source, query, observed, observed_at} "
                         "(mark-gap.sh --backend-check …)", status=422)
    raw = payload.get("backend_check")
    if raw is None:
        return payload
    if payload.get("status") not in ("passed", "failed"):
        raise RunRefused("backend_check_evidence",
                         "backend_check goes with a passed or failed result; a backend effect you could "
                         f"not check is not_run {backend_check.NOT_RUN_CODE} with the reason", status=422)
    if await case_backend_check(db, run, case_id) is None:
        raise RunRefused("backend_check_not_needed",
                         f"{case_id}'s Expected is not a backend effect, so it takes no backend_check: "
                         "check the case id, or attach what you read as --evidence http|log", status=422)
    item, why = backend_check.worker_evidence(raw, not_before=run.created_at)
    if why:
        raise RunRefused("backend_check_evidence", why, status=422)
    return {**payload, "evidence": [*(evidence if isinstance(evidence, list) else []), item]}


async def _require_build_proof(run: UatRun, case_id: str, entry: dict, payload: dict, *,
                               compare=None) -> dict:
    """The build proof for a wrong_build case, or RunRefused. Fail-closed."""
    fixes = entry["needs_build"]["fix_commits"]
    want = ", ".join(f"{f['repo']}@{f['commit'][:9]}" for f in fixes)
    how = (f"build the app from a commit containing {want}, test on it, and re-send with "
           f"tested_build {{commit, source}} (mark-gap.sh --build <sha> --build-source \"<how built>\")")
    tested = tested_builds(payload)
    if not tested:
        raise RunRefused("build_unproven",
                         f"{case_id} is Not Run {entry['code']}: a gap result needs proof you tested a "
                         f"build containing the fix. To fill it, {how}",
                         fix_commits=fixes)
    proof = await prove_build(fixes, tested, compare=compare)
    if proof["missing"]:
        raise RunRefused("build_lacks_fix",
                         f"{case_id}: the build you tested lacks the fix ("
                         + "; ".join(_describe(c) for c in proof["missing"]) + f"). To fill it, {how}",
                         fix_commits=fixes, checks=proof["checks"])
    if not proof["proven"]:
        raise RunRefused("build_unproven",
                         f"{case_id}: could not show the tested build contains the fix; checked "
                         + "; ".join(_describe(c) for c in proof["unknown"])
                         + ". Nothing recorded; retry once GitHub answers, or name the repo per commit "
                           "(--build owner/repo@sha)",
                         fix_commits=fixes, checks=proof["checks"])
    return {"cleared_code": entry["code"], "cleared_detail": entry.get("detail"),
            **{k: proof[k] for k in ("fix_commits", "tested", "checks", "checked_at")}}


def signed_off(run: UatRun) -> bool:
    """Whether a ticket sign-off closed this run's review (nothing for the bot to post)."""
    return run.status == "approved" and bool((run.review or {}).get("signoff"))


async def close_for_signoff(db: AsyncIOMotorDatabase, *, ticket_key: str, outcome: str,
                            source: str = "pass-ticket", notes: str | None = None,
                            dry_run: bool = False, allow_no_marks: bool = False,
                            expected_runs: dict[int, int] | None = None, action=None) -> dict:
    """Preview or reserve a review, then commit only after ticket verification.

    The standalone signoff endpoint records a move already verified by the
    caller. The pass-ticket command supplies the ticket action and the exact
    revisions it previewed. A pending action can only resume the same operation.
    """
    from ..db.mongo import transaction
    from . import results_slack, uat_review

    if outcome not in SIGNOFF_OUTCOMES:
        raise RunRefused("bad_outcome", f"outcome must be one of {', '.join(SIGNOFF_OUTCOMES)}",
                         status=422)
    source = (source or "").strip() or "pass-ticket"
    key = ticket_key.upper()
    runs = await runs_touching(db, key)
    # A run that already holds Jira receipts leads, even if a newer run landed
    # since: resuming under another run's empty receipts would post twice.
    runs.sort(key=lambda r: not (r.status == "signing_off" and (r.tracker or {}).get("receipts")))
    actor = await case_result_repository.human_actor(db)
    closed, active, pending = [], [], []
    for run in runs:
        if run.status in ("queued", "running", "waiting_for_build"):
            active.append({"run_id": run.id, "status": run.status})
            continue
        if run.status not in ("awaiting_review", "signing_off"):
            continue
        if not dry_run:
            await uat_run_repository.flush_result(db, run.id)
        view = await run_view(db, run)
        plan = await uat_review._plan_live(db, run)
        closed.append({"run_id": run.id, "revision": run.revision, "ticket_key": run.ticket_key,
                       "plan_version": run.plan_version, "plan_live": plan["live"], "counts": view["counts"]})
        pending.append(run)
    out = {"ticket_key": key, "outcome": outcome, "source": source, "dry_run": dry_run,
           "reviewer": {k: actor.get(k) for k in ("kind", "name", "email")},
           "closed": closed, "left_active": active}
    if dry_run:
        return out
    revisions = {r.id: r.revision for r in pending}
    if expected_runs is not None and revisions != expected_runs:
        raise RunRefused("run_changed", "review changed since preview; refresh before retrying")
    if not pending and action is None:
        return out
    if outcome == "pass" and not allow_no_marks:
        tally, _, _ = await results_slack.checklist_counts(
            db, key, approving=frozenset(r.id for r, e in zip(pending, closed) if e["plan_live"]))
        if not tally["passed"]:
            raise RunRefused("no_case_marks", "no cases would be marked passed on the live plan")

    request = action.identity() if action else None
    async with uat_review.posting_claim(db, key) as renew:
        # Until something reached Jira, a corrected request may replace the old one.
        reached_jira = any((r.tracker or {}).get("receipts") for r in pending if r.status == "signing_off")
        for run, entry in zip(pending, closed):
            previous = run.status
            if previous == "signing_off":
                prior = run.review["signoff"]
                if (prior["source"], prior["outcome"], prior["ticket_key"], run.tracker.get("request")) != (
                        source, outcome, key, request):
                    if reached_jira:
                        raise RunRefused("signoff_pending", f"resume the original sign-off for run {run.id}")
                else:
                    continue
            run.status = "signing_off"
            run.review = {
                "decision": "pending", "actor": actor, "at": utcnow().isoformat(), "next_step": None,
                "notes": (notes or "").strip() or None,
                "signoff": {"source": source, "outcome": outcome, "ticket_key": key,
                            "plan_live": entry["plan_live"], "counts": entry["counts"]},
            }
            run.tracker = {"outcome": "signoff_pending", "operation_id": uuid.uuid4().hex,
                           "request": request, "receipts": {}}
            await uat_run_repository.save(db, run, expected_status=previous)

        if action:
            tracker = pending[0].tracker if pending else {"receipts": {}}

            async def checkpoint(**receipt):
                tracker["receipts"].update(receipt)
                if pending:
                    await uat_run_repository.save(db, pending[0], expected_status="signing_off")
                await renew()

            async def check_plan():
                for run, entry in zip(pending, closed):
                    if entry["plan_live"]:
                        await uat_review._require_live(db, run)

            await check_plan()
            out["ticket_result"] = await action.execute(
                key, outcome, tracker.get("operation_id"), tracker["receipts"], checkpoint, check_plan)

        # On standalone Mongo the reservation survives either failed write.
        # Re-applying all flags is idempotent. Atlas commits both together.
        async with transaction() as session:
            for run in reversed(pending):
                await uat_review.approve_marks(db, run, session=session)
                now = utcnow().isoformat()
                run.status = "approved"
                run.review.update(decision="approved", at=now)
                run.status_reason = f"reviewed through {source} ({outcome})"
                receipts = run.tracker.get("receipts")
                run.tracker = {"outcome": SIGNOFF_TRACKER_OUTCOME, "posted_by": source, "posted_at": now}
                if receipts:
                    run.tracker["receipts"] = receipts
                await uat_run_repository.save(db, run, expected_status="signing_off", session=session)
    return out
