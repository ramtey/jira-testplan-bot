"""Reviewable drafts for failed UAT results. Only file_bug writes to Jira."""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field
from datetime import timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from pymongo import ReturnDocument

from ..db.base import utcnow
from ..db.models.case_result import CaseResult
from ..jira_client import JiraClient
from ..repositories import bug_analysis_repository, uat_run_repository

logger = logging.getLogger(__name__)

COLLECTION = "uat_bug_drafts"
FILEABLE_STATUSES = ("awaiting_review", "approved")
_DUPLICATE_CACHE_AGE = timedelta(minutes=5)
_DUPLICATE_STOP_WORDS = frozenset("""
about after again appeared before build case could does doing error failed fails failure
from have into instead just more must none only other result returns same should
show shows some than that them then there these they this those through what when where
which while with would your
""".split())
_EVIDENCE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                   ".log": "text/plain", ".txt": "text/plain", ".mp4": "video/mp4"}
_PLATFORMS = {"mobile": "App", "ios": "iOS", "android": "Android", "web": "Web",
              "backend_http": "API", "cli": "CLI"}


def _evidence_path(evidence_dir: str | None, ref: str) -> Path | None:
    if not evidence_dir or not ref or "\x00" in ref:
        return None
    root = Path(evidence_dir).resolve()
    try:
        path = (root / ref).resolve()
    except (OSError, RuntimeError):
        return None
    if path.is_relative_to(root) and path.suffix.lower() in _EVIDENCE_TYPES:
        return path
    return None


def evidence_file(evidence_dir: str | None, ref: str) -> Path | None:
    """Only serve media and logs recorded inside this run's evidence folder."""
    path = _evidence_path(evidence_dir, ref)
    return path if path is not None and path.is_file() else None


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


def _details(run, case, result) -> dict:
    item = case.get("case")
    plan_case = item if isinstance(item, dict) else {}
    surface = (case.get("surface") or "").lower()
    platform = _PLATFORMS.get(surface, surface or "Platform not recorded")
    case_title = case.get("title") or result.case_id
    actual = "\n".join(dict.fromkeys(str(e["text"]).strip() for e in result.evidence if e.get("text")))
    symptom = " ".join(actual.split())[:160] or case_title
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
    expected = plan_case.get("expected")
    steps = plan_case.get("steps")
    steps = [step.strip() for step in steps if isinstance(step, str) and step.strip()] if isinstance(steps, list) else []
    preconditions = plan_case.get("preconditions")
    return {
        "title": f"[{run.ticket_key.split('-')[0]} · {platform}] {symptom}"[:255],
        "case_title": case_title,
        "where": where,
        "expected": expected.strip() if isinstance(expected, str) else "",
        "actual": actual.strip(),
        "steps": ([preconditions.strip()] if isinstance(preconditions, str) and preconditions.strip() and steps else []) + steps,
        "linked_ticket": run.ticket_key,
        "evidence": evidence,
    }


def _draft_view(draft: dict, run) -> dict:
    if draft.get("known_duplicate"):
        reason = "An open Jira bug already has this title."
    elif run.dry_run:
        reason = "Filing is disabled for dry runs."
    elif run.status not in FILEABLE_STATUSES:
        reason = "Filing is available once the run is ready for review or approved."
    else:
        reason = None
    state = draft["state"]
    return {
        **{k: v for k, v in draft.items() if k not in ("_id", "failure_keys", "duplicates_checked_at")},
        "result_id": draft["_id"],
        "can_file": state == "draft" and not reason,
        "filing_disabled_reason": reason if state == "draft" else None,
    }


@dataclass
class FailureGroup:
    keys: set[str] = field(default_factory=set)
    cases: list[tuple[CaseResult, dict]] = field(default_factory=list)

    @property
    def primary(self) -> tuple[CaseResult, dict] | None:
        return next(((result, details) for result, details in self.cases
                     if details["steps"] and details["expected"] and details["actual"]), None)


def _failure_keys(run, result) -> set[str]:
    keys = {f"result:{result.id}"}
    if result.failure_group and result.failure_group.strip() and result.source == "runner":
        # Explicit, run-scoped labels let a runner link different reproductions.
        keys.add(f"group:{result.failure_group.strip().casefold()}")
    for item in result.evidence:
        ref = item.get("ref")
        path = _evidence_path(run.evidence_dir, ref) if isinstance(ref, str) else None
        if path and item["kind"] == "screenshot" and "preflight" not in path.name.casefold():
            keys.add(f"frame:{path.relative_to(Path(run.evidence_dir).resolve())}")
        elif path and item["kind"] == "video_ts" and item.get("at_s") is not None:
            keys.add(f"video:{path.relative_to(Path(run.evidence_dir).resolve())}#{item['at_s']}")
    return keys


def _group_failures(run, cases: list[dict], results: list[CaseResult], previous: list[dict]) -> list[FailureGroup]:
    # A runner may replace early evidence with a clearer screenshot later.
    # Retain its consecutive failed attempts as links. A pass or a manual
    # override starts a new history for that case.
    histories = {}
    for r in results:
        if r.status != "failed":
            histories.pop(r.case_id, None)
            continue
        prior = histories.get(r.case_id, [])
        if (not prior or r.source != "runner" or prior[-1].source != "runner"
                or r.failure_group != prior[-1].failure_group):
            prior = []
        histories[r.case_id] = [*prior, r]

    existing_keys = [set(d.get("failure_keys") or []) for d in previous if d["state"] != "merged"]
    groups: list[FailureGroup] = []
    for case in cases:
        history = histories.get(case["id"])
        if not history:
            continue
        keys = set().union(*(_failure_keys(run, r) for r in history))
        latest = history[-1]
        details = _details(run, case, latest)
        for known in existing_keys:
            if known & keys:
                keys.update(known)
        matching = [group for group in groups if group.keys & keys]
        merged = FailureGroup(keys=keys, cases=[(latest, details)])
        for group in matching:
            merged.keys.update(group.keys)
            merged.cases.extend(group.cases)
            groups.remove(group)
        merged.cases.sort(key=lambda member: member[0].id)
        groups.append(merged)
    return groups


def _same_title(left: str, right: str) -> bool:
    return " ".join(left.casefold().split()) == " ".join(right.casefold().split())


def _duplicate_terms(value: str) -> set[str]:
    return {term for term in re.findall(r"[^\W_]+", value.casefold())
            if len(term) >= 4 and not term.isdecimal() and term not in _DUPLICATE_STOP_WORDS}


async def _duplicates(jira, details: dict) -> list[dict]:
    # Search the observed symptom and test case with lexical JQL terms.
    symptom = details["title"].partition("] ")[2]
    values = (symptom, details["case_title"])
    phrases = list(dict.fromkeys(" ".join(re.findall(r"[^\W_]+", value)[:12]) for value in values))
    matches = await jira.search_open_bug_candidates(details["linked_ticket"], [p for p in phrases if p])
    symptom_terms = _duplicate_terms(symptom)
    case_terms = _duplicate_terms(details["case_title"])
    ranked = []
    for match in matches:
        summary = match["summary"]
        # Ignore project/platform tags in summaries when scoring the actual bug.
        terms = _duplicate_terms(re.sub(r"^\[[^\]]+\]\s*", "", summary))
        symptom_overlap = terms & symptom_terms
        relevant_terms = terms & (symptom_terms | case_terms)
        exact = _same_title(summary, details["title"])
        if not exact and (not symptom_overlap or len(relevant_terms) < 2):
            continue
        strength = "strong" if exact or (len(symptom_overlap) >= 2 and len(relevant_terms) >= 3) else "possible"
        ranked.append(((exact, strength == "strong", len(symptom_overlap), len(relevant_terms)),
                       {**match, "strength": strength}))
    return [match for _, match in sorted(ranked, key=lambda item: item[0], reverse=True)]


async def _sync_group(db, run, group: FailureGroup, previous: list[dict], jira) -> dict | None:
    primary = group.primary
    if primary is None:
        return None
    result, details = primary
    # Reuse earlier drafts, including result-keyed records from before grouping.
    # A claimed or filed draft wins even if another case now supplies the details.
    matches = [d for d in previous if d["state"] != "merged"
               and (f"result:{d['_id']}" in group.keys or group.keys.intersection(d.get("failure_keys") or []))]
    current = min(matches, key=lambda d: (d["state"] not in ("filed", "filing", "filing_unknown"), d["_id"]),
                  default=None)
    collection = db[COLLECTION]
    draft_id = current["_id"] if current else result.id
    linked_cases = [{"id": member.case_id, "title": entry["case_title"]} for member, entry in group.cases]
    evidence = list(details["evidence"])
    labels = {item["label"] for item in evidence if item["url"]}
    for _, entry in group.cases:
        for item in entry["evidence"]:
            if item["url"] and item["label"] not in labels:
                evidence.append(item)
                labels.add(item["label"])
    details = {**details, "case_id": result.case_id, "cases": linked_cases,
               "evidence": evidence, "run_id": run.id}
    on_insert = {}
    checked_at = (current or {}).get("duplicates_checked_at")
    if checked_at and checked_at.tzinfo is None:
        checked_at = checked_at.replace(tzinfo=timezone.utc)
    cache_stale = not checked_at or utcnow() - checked_at > _DUPLICATE_CACHE_AGE
    if current is None or (current["state"] == "draft"
                           and (cache_stale or current.get("title") != details["title"])):
        try:
            candidates = await asyncio.wait_for(_duplicates(jira, details), timeout=8)
        except (httpx.HTTPError, ValueError, KeyError, TimeoutError) as exc:
            logger.warning("UAT run %s: duplicate search unavailable (%s)", run.id, type(exc).__name__)
            return {"result_id": draft_id, "title": details["title"], "cases": linked_cases,
                    "state": "duplicate_check_unavailable", "can_file": False}
        details["duplicates_checked_at"] = utcnow()
        details["candidates"] = candidates
        details["known_duplicate"] = next(
            (m["key"] for m in candidates if _same_title(m["summary"], details["title"])), None)
        if current is None:
            analysis = await bug_analysis_repository.find_latest_for_ticket(db, ticket_key=run.ticket_key)
            on_insert = {"state": "draft", "likely_cause": (analysis or {}).get("regression_introduced_by")}
    # Retain the evidence identities after an override removes one of the
    # member results. It cannot make a filed failure eligible again.
    update = {"$set": details, "$addToSet": {"failure_keys": {"$each": sorted(group.keys)}}}
    if on_insert:
        update["$setOnInsert"] = on_insert
    saved = await collection.find_one_and_update(
        {"_id": draft_id}, update, upsert=current is None, return_document=ReturnDocument.AFTER)
    merged_ids = [d["_id"] for d in matches if d["_id"] != draft_id and d["state"] == "draft"]
    if merged_ids:
        await collection.update_many({"_id": {"$in": merged_ids}, "state": "draft"},
                                     {"$set": {"state": "merged", "merged_into": draft_id}})
    return _draft_view(saved, run)


async def sync_run_drafts(db, run, cases: list[dict], results: list[CaseResult], *, jira=None) -> tuple[list[dict], dict]:
    if not any(r.status == "failed" for r in results):
        return [], {}
    previous = await db[COLLECTION].find({"run_id": run.id}).to_list(length=None)
    groups = _group_failures(run, cases, results, previous)
    client = jira if jira is not None else JiraClient()
    drafts = await asyncio.gather(*(_sync_group(db, run, group, previous, client) for group in groups))
    case_notes = {}
    for group, draft in zip(groups, drafts):
        for result, details in group.cases:
            missing = [label for key, label in (("steps", "reproduction steps"), ("expected", "expected result"),
                                                ("actual", "observed result")) if not details[key]]
            if missing:
                note = f"Needs details · Missing {', '.join(missing)}."
                if draft and draft["state"] != "duplicate_check_unavailable":
                    note += " This failure is included in the shared draft."
                case_notes[result.case_id] = note
    return [d for d in drafts if d], case_notes


def _description(draft: dict, jira_url: str) -> str:
    source = draft["linked_ticket"]
    steps = "\n".join(f"{i}. {step}" for i, step in enumerate(draft["steps"], 1))
    notes = [f"* Found while testing [{source}]({jira_url}/browse/{source})."]
    covered = draft.get("cases") or []
    if len(covered) > 1:
        notes.append("* Failed cases: " + "; ".join(case["title"] for case in covered))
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
    from .uat_runs import RunRefused, run_view

    collection = db[COLLECTION]
    draft = await collection.find_one({"_id": result_id, "run_id": run.id})
    if draft is None:
        raise RunRefused("draft_not_found", "No such draft in this run.", status=404)
    if draft["state"] == "filed":
        return
    client = jira if jira is not None else JiraClient()
    view = await run_view(db, run)
    results = await uat_run_repository.results_for_run(db, run.id)
    drafts, _ = await sync_run_drafts(db, run, view["cases"], results, jira=client)
    eligible = next((d for d in drafts if d["result_id"] == result_id and d["can_file"]), None)
    if eligible is None:
        raise RunRefused("draft_not_fileable", "This failure needs details or belongs to another draft. Reload the run.")
    draft = eligible
    try:
        matches = await asyncio.wait_for(_duplicates(client, draft), timeout=8)
    except (httpx.HTTPError, ValueError, KeyError, TimeoutError):
        raise RunRefused("duplicate_check_unavailable", "Could not check for open bugs in Jira.", status=503)
    known_duplicate = next((m["key"] for m in matches if _same_title(m["summary"], draft["title"])), None)
    latest_matches = {m["key"]: m for m in matches}
    shown_matches = {m["key"]: m for m in draft["candidates"]}
    if known_duplicate or latest_matches != shown_matches or set(latest_matches) != set(reviewed_candidates):
        await collection.update_one({"_id": result_id, "state": "draft"},
                                    {"$set": {"candidates": matches, "known_duplicate": known_duplicate,
                                              "duplicates_checked_at": utcnow()}})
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
