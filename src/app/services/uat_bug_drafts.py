"""Reviewable drafts for failed UAT results. Only file_bug writes to Jira."""

from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from pymongo import ReturnDocument

from ..db.base import utcnow
from ..jira_client import JiraClient
from ..repositories import bug_analysis_repository, uat_run_repository

logger = logging.getLogger(__name__)

COLLECTION = "uat_bug_drafts"
FILEABLE_STATUSES = ("awaiting_review", "approved")
_EVIDENCE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                   ".log": "text/plain", ".txt": "text/plain", ".mp4": "video/mp4"}
_PLATFORMS = {"mobile": "App", "ios": "iOS", "android": "Android", "web": "Web",
              "backend_http": "API", "cli": "CLI"}


def evidence_file(evidence_dir: str | None, ref: str) -> Path | None:
    """Only serve media and logs recorded inside this run's evidence folder."""
    if not evidence_dir or not ref or "\x00" in ref:
        return None
    root = Path(evidence_dir).resolve()
    try:
        path = (root / ref).resolve()
    except (OSError, RuntimeError):
        return None
    if path.is_relative_to(root) and path.suffix.lower() in _EVIDENCE_TYPES and path.is_file():
        return path
    return None


def evidence_type(path: Path) -> str:
    return _EVIDENCE_TYPES[path.suffix.lower()]


def _https_link(ref: str) -> str | None:
    try:
        url = urlsplit(ref)
        if url.scheme == "https" and url.hostname and not url.username and not url.password:
            return ref
    except ValueError:
        pass
    return None


def _evidence(run, result) -> list[dict]:
    items = []
    for index, item in enumerate(result.evidence):
        ref = str(item.get("ref") or "")
        path = evidence_file(run.evidence_dir, ref)
        url = (f"/uat-runs/{run.id}/bug-drafts/{result.id}/evidence/{index}"
               if path else _https_link(ref))
        items.append({"label": path.name if path else item["kind"], "url": url,
                      "text": str(item.get("text") or "")})
    return items


def _details(run, case, result, analysis) -> dict:
    item = case.get("case")
    plan_case = item if isinstance(item, dict) else {}
    surface = (case.get("surface") or "").lower()
    platform = _PLATFORMS.get(surface, surface or "Platform not recorded")
    case_title = case.get("title") or result.case_id
    actual = "\n".join(dict.fromkeys(str(e["text"]).strip() for e in result.evidence if e.get("text")))
    symptom = " ".join(actual.split())[:160] or f"{case_title} failed"
    evidence = _evidence(run, result)
    builds = case.get("builds") or []
    environments = sorted({b["env"] for b in builds if b.get("env")})
    environment = (result.observed_environment or ", ".join(environments)
                   or run.ticket_snapshot.get("environment") or "Environment not recorded")
    where = f"{platform} · {environment}"
    if result.observed_build:
        where += f" · Build {result.observed_build}"
    for build in builds:
        deployed = build.get("deployed_commit")
        where += f"\n{build['repo']} · {deployed or 'Deployed build not verified'}"
    expected = plan_case.get("expected") or "Expected result was not recorded in the plan."
    steps = plan_case.get("steps")
    steps = [str(step) for step in steps] if isinstance(steps, list) else []
    preconditions = plan_case.get("preconditions")
    return {
        "title": f"[{run.ticket_key.split('-')[0]} · {platform}] {symptom}"[:255],
        "case_title": case_title,
        "where": where,
        "expected": expected,
        "actual": actual or "The case failed. See the recorded evidence for the observed result.",
        "steps": ([preconditions] if preconditions else []) + steps,
        "linked_ticket": run.ticket_key,
        "likely_cause": (analysis or {}).get("regression_introduced_by"),
        "evidence": evidence,
    }


def _draft_view(draft: dict, run) -> dict:
    return {
        **{k: v for k, v in draft.items() if k != "_id"},
        "result_id": draft["_id"],
        "can_file": (draft["state"] == "draft" and run.status in FILEABLE_STATUSES
                     and not run.dry_run and bool(draft["steps"])
                     and not draft.get("known_duplicate")),
    }


def _same_title(left: str, right: str) -> bool:
    return " ".join(left.casefold().split()) == " ".join(right.casefold().split())


async def _duplicates(jira, details: dict) -> list[dict]:
    # Use the observed symptom as well as what the case covers. Keep terms
    # lexical so Jira's text-search operators can't come from runner evidence.
    symptom = details["title"].partition("] ")[2]
    phrases = []
    for value in (symptom, details["case_title"]):
        words = " ".join(re.findall(r"[^\W_]+", value)[:12])
        if words and words not in phrases:
            phrases.append(words)
    return await jira.search_open_bug_candidates(details["linked_ticket"], phrases)


async def ensure_draft(db, run, case: dict, result, *, jira=None) -> dict:
    """Find candidates before inserting once, keyed to the immutable result."""
    collection = db[COLLECTION]
    current = await collection.find_one({"_id": result.id})
    if current:
        return _draft_view(current, run)
    analysis = await bug_analysis_repository.find_latest_for_ticket(db, ticket_key=run.ticket_key)
    details = _details(run, case, result, analysis)
    client = jira if jira is not None else JiraClient()
    try:
        matches = await asyncio.wait_for(_duplicates(client, details), timeout=8)
    except (httpx.HTTPError, ValueError, KeyError, TimeoutError) as exc:
        logger.warning("UAT run %s: duplicate search unavailable (%s)", run.id, type(exc).__name__)
        return {"case_id": result.case_id, "result_id": result.id, "title": details["title"],
                "state": "duplicate_check_unavailable", "can_file": False}
    draft = {
        **details, "run_id": run.id, "case_id": result.case_id, "state": "draft",
        "candidates": matches,
        "known_duplicate": next((m["key"] for m in matches if _same_title(m["summary"], details["title"])), None),
    }
    current = await collection.find_one_and_update(
        {"_id": result.id}, {"$setOnInsert": draft}, upsert=True, return_document=ReturnDocument.AFTER)
    return _draft_view(current, run)


def _description(draft: dict, jira_url: str) -> str:
    source = draft["linked_ticket"]
    steps = "\n".join(f"{i}. {step}" for i, step in enumerate(draft["steps"], 1))
    notes = [f"* Found while testing [{source}]({jira_url}/browse/{source})."]
    if draft.get("likely_cause"):
        notes.append(f"* Possible cause from Bug Lens: {draft['likely_cause']}")
    for item in draft["evidence"]:
        url = item["url"]
        if url and url.startswith("https://"):
            notes.append(f"* Evidence: [{item['label']}]({url})")
        elif url:
            notes.append(f"* Run evidence: {item['label']}")
    return (f"**Where:** {draft['where']}\n\n**Goal:** {draft['expected']}\n\n"
            f"**Steps to reproduce**\n\n{steps}\n\n**Expected:** {draft['expected']}\n\n"
            f"**Actual:** {draft['actual']}\n\n**Notes**\n\n" + "\n".join(notes))


async def file_bug(db, run, result_id: int, *, reviewed_candidates: list[str], jira=None) -> None:
    """File exactly once per failure. An ambiguous Jira response needs human verification."""
    from .uat_runs import RunRefused, latest_by_case

    collection = db[COLLECTION]
    draft = await collection.find_one({"_id": result_id, "run_id": run.id})
    if draft is None:
        raise RunRefused("draft_not_found", "No such draft in this run.", status=404)
    if draft["state"] == "filed":
        return
    latest = latest_by_case(await uat_run_repository.results_for_run(db, run.id))
    result = latest.get(draft["case_id"])
    if not _draft_view(draft, run)["can_file"] or result is None or result.id != result_id:
        raise RunRefused("draft_not_fileable", "This draft is no longer available to file. Reload the run.")
    client = jira if jira is not None else JiraClient()
    try:
        matches = await asyncio.wait_for(_duplicates(client, draft), timeout=8)
    except (httpx.HTTPError, ValueError, KeyError, TimeoutError):
        raise RunRefused("duplicate_check_unavailable", "Could not check for open bugs in Jira.", status=503)
    known_duplicate = next((m["key"] for m in matches if _same_title(m["summary"], draft["title"])), None)
    if known_duplicate or {m["key"] for m in matches} != set(reviewed_candidates):
        await collection.update_one({"_id": result_id, "state": "draft"},
                                    {"$set": {"candidates": matches, "known_duplicate": known_duplicate}})
        raise RunRefused("duplicate_candidates_changed", "Reload and review the latest Jira matches.")

    claim = await collection.update_one(
        {"_id": result_id, "state": "draft"}, {"$set": {"state": "filing", "filing_at": utcnow().isoformat()}})
    if not claim.matched_count:
        raise RunRefused("draft_already_claimed", "Filing already started. Reload the run.")
    try:
        key = await client.create_uat_bug(run.ticket_key, draft["title"], _description(draft, client.base_url))
    except Exception as exc:
        refused = (isinstance(exc, httpx.HTTPStatusError)
                   and exc.response.status_code in (400, 401, 403, 404, 422, 429))
        state = "draft" if refused else "filing_unknown"
        await collection.update_one({"_id": result_id}, {"$set": {"state": state}})
        message = ("Jira declined the request. Check the project’s bug creation settings."
                   if refused else "Jira did not confirm creation. Check Jira before filing again.")
        logger.warning("UAT run %s: bug filing %s (%s)", run.id, state, type(exc).__name__)
        raise RunRefused("jira_bug_creation_failed", message, status=502)
    await collection.update_one({"_id": result_id}, {"$set": {"state": "filed", "jira_key": key}})
