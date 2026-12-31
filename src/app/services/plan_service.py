"""Entry-point-agnostic test-plan generation.

Why this module exists
----------------------
The full pipeline — deliverable classifier, generation, the four
post-generation critics, AC coverage, run persistence — used to live
inline in the ``/generate-test-plan`` route handler, and the *caller*
was responsible for assembling the ticket payload. The web frontend did
that in ``useTestPlan.js``'s ``buildTicketPayload``; the MCP server and
the CLI each hand-rolled their own version and then called
``llm_client.generate_test_plan`` directly. That meant a plan generated
outside the browser silently skipped every critic, computed no AC
coverage, seeded no prior regressions, and persisted no run — the same
ticket produced a materially worse plan depending on which door you
came in through.

Everything now goes through here, so a plan is the same plan whatever
asked for it: the UI, the CLI, the MCP server, or a background watcher.

Two layers, deliberately separate:

* ``generate_single`` / ``generate_multi`` take an already-assembled
  payload. The HTTP routes call these, so the browser keeps working
  exactly as before (it already holds the ticket data it fetched).
* ``generate_for_ticket`` / ``generate_for_tickets`` take just Jira
  keys, fetch the context server-side, and delegate to the above.
  This is the door every non-browser caller should use.

Nothing in here raises ``HTTPException`` — that would make the module
unusable from the CLI, the MCP server, and any scheduled job. Domain
failures surface as ``NonTestableIssueError`` or as the underlying
``LLMError`` / ``Jira*Error``; mapping those onto status codes is the
route layer's job.
"""
from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import asdict
from datetime import datetime, timezone

from ..config import NON_TESTABLE_ISSUE_TYPES, settings
from ..copy_only import audit_plan_shape
from .. import sibling_borrow
from ..db.models.plan import PlanFormat
from ..db.models.run import RunType
from ..db.mongo import get_db
from . import llm_usage
from ..deploy_state import read_deploy_state
from ..evidence_checks import (
    check_note_usage,
    extract_requirements,
    gather_repo_evidence,
    note_texts,
    primary_notes,
)
from ..flag_state import LaunchDarklyReader, read_flag_state
from ..code_exploration import explore, repair_dropped_findings, summary_line
from ..compound_ac_split import split_collapsed_cases
from ..deliverable_classifier import (
    aggregate_deliverables_for_critique,
    format_deliverable_hint,
)
from ..description_analyzer import extract_acceptance_criteria
from ..jira_client import JiraClient
from ..llm_client import LLMError, get_llm_client
from ..models import GenerateTestPlanRequest, TicketInput
from ..repositories import (
    bug_analysis_repository,
    plan_repository,
    test_plan_progress_repository,
)
from ..second_review import run_second_review
from ..scope_checks import run_platform_critic, run_scope_checks
from ..case_disposition import OUT_OF_UAT_KEYS, PLAN_SHAPE, route_out_of_uat
from ..error_variants import require_error_body_variants
from ..reachability_checks import flag_ci_claims, run_reachability_critic, summarize as summarize_reachability
from ..surface_inputs import run_surface_input_critic, summarize as summarize_surface_inputs
from ..navigation_routes import run_navigation_route_critic, summarize as summarize_navigation_routes
from ..seam_extractor import build_seam_catalog, classify_multi_ticket_mode
from ..security_surfaces import audit_persona_split
from .. import security_exploratory
from ..slack_client import resolve_slack_messages_in_text
from ..source_grounding import (
    build_provenance,
    filter_development_info,
    has_grounding_source,
    merge_provenance,
    no_source_result,
    scope_to_ticket,
    spec_only_notice,
)
from . import plan_revision, regression_history, run_tracker
from . import progress_key as progress_key_service
from .batch_plan_host import choose_batch_host_for_tickets
from .test_plan_generator import (
    classify_deliverable,
    compute_ac_coverage,
    derive_context_flags,
    flatten_cases_for_persistence,
    normalize_grounding_warnings,
    quarantine_ungrounded_cases,
    run_code_grounding_critic,
    run_evidence_checks,
    run_fix_scope_critic,
    run_grounding_critic,
    run_regression_grounding_critic,
    run_surface_mismatch_critic,
)
from src.app.citation_integrity import flag_unconfirmed_citations
from src.app.data_provisioning import flag_unactionable_data_asks
from src.app.step_grounding import check_step_grounding, readable_code_paths
from src.app.code_ticket_disagreements import check_code_ticket_disagreements
from src.app.source_facts import build_source_facts, read_source_index
from src.app.grounding_verification import run_grounding_verification, shown_lines
from src.app.plan_recheck import recheck_before_routing, recheck_before_save
from src.app.plan_recheck import summarize as summarize_recheck
from src.app.video_walkthrough import walkthrough_from_plan_body

logger = logging.getLogger(__name__)

# Jira caps how many attachment images we ship to the model. Kept at the
# historical value so prompts (and cost) don't shift with this refactor.
MAX_PROMPT_IMAGES = 3


class SourceLookupUnavailableError(Exception):
    """Raised when we can't tell whether a ticket has an implementation.

    `require_source_grounding` refuses to write a plan with no PR behind it,
    and says so in words — "No implementation was found for this ticket …
    link a pull request". That sentence is only true if the lookup actually
    ran. When Jira's dev-status endpoint times out or rate-limits, the honest
    answer is that we don't know, so this fails the run as the transient
    error it is instead of publishing a confident falsehood about someone's
    ticket. The watcher retries on its next sweep; the UI says to try again.
    """

    def __init__(self, ticket_key: str):
        self.ticket_key = ticket_key
        super().__init__(
            f"Could not reach Jira's dev-status API for {ticket_key}, so whether "
            "it has a linked pull request is unknown. No plan was generated — "
            "this is a temporary Jira failure, not a missing implementation. "
            "Try again in a moment."
        )


class NonTestableIssueError(Exception):
    """Raised for issue types the bot deliberately won't plan for (Epic).

    Carries the offending type and key so the route layer can build the
    same 400 message it always did.
    """

    def __init__(self, issue_type: str, ticket_key: str | None = None):
        self.issue_type = issue_type
        self.ticket_key = ticket_key
        if ticket_key:
            message = (
                f"Test plans are not generated for {issue_type} issues ({ticket_key})."
            )
        else:
            message = (
                f"Test plans are not generated for {issue_type} issues. "
                f"Only Story, Task, and Bug issues are supported."
            )
        super().__init__(message)


# --------------------------------------------------------------------------
# Jira issue → payload serialization
#
# One serializer, two shapes. ``serialize_issue`` is what the UI reads
# from ``GET /issue/{key}``; ``prompt_payload`` narrows that to the
# fields generation actually consumes. Keeping the second derived from
# the first is what guarantees a server-side generate sees exactly the
# context a browser-side generate did.
# --------------------------------------------------------------------------


def development_info_to_dict(info) -> dict | None:
    """A ``DevelopmentInfo`` in the generate-request shape."""
    if not info:
        return None
    return {
        "commits": [asdict(commit) for commit in info.commits],
        "pull_requests": [asdict(pr) for pr in info.pull_requests],
        "branches": info.branches,
        "repository_context": (
            asdict(info.repository_context) if info.repository_context else None
        ),
        "figma_context": (
            asdict(info.figma_context) if info.figma_context else None
        ),
    }


def serialize_issue(issue) -> dict:
    """Serialize a ``JiraClient.get_issue()`` result into the ticket dict the
    frontend consumes. Extracted from the ``GET /issue/{key}`` handler so the
    server can rebuild a generate payload without a browser round-trip.
    """
    development_info_dict = development_info_to_dict(issue.development_info)

    attachments_list = None
    if issue.attachments:
        attachments_list = [asdict(attachment) for attachment in issue.attachments]

    comments_list = None
    if issue.comments:
        comments_list = [asdict(comment) for comment in issue.comments]

    parent_info_dict = None
    if issue.parent:
        parent_info_dict = {
            "key": issue.parent.key,
            "summary": issue.parent.summary,
            "description": issue.parent.description,
            "issue_type": issue.parent.issue_type,
            "labels": issue.parent.labels,
        }
        if issue.parent.attachments:
            parent_info_dict["attachments"] = [
                asdict(att) for att in issue.parent.attachments
            ]
        if issue.parent.figma_context:
            parent_info_dict["figma_context"] = asdict(issue.parent.figma_context)

    # Direct sub-tasks / Epic children. Their presence switches the prompt
    # into parent/integration-test mode.
    children_list = None
    if issue.children:
        children_list = [asdict(child) for child in issue.children]

    linked_info_dict = None
    if issue.linked_issues:
        linked_info_dict = {}
        if issue.linked_issues.blocks:
            linked_info_dict["blocks"] = [
                asdict(link) for link in issue.linked_issues.blocks
            ]
        if issue.linked_issues.blocked_by:
            linked_info_dict["blocked_by"] = [
                asdict(link) for link in issue.linked_issues.blocked_by
            ]
        if issue.linked_issues.causes:
            linked_info_dict["causes"] = [
                asdict(link) for link in issue.linked_issues.causes
            ]
        if issue.linked_issues.caused_by:
            linked_info_dict["caused_by"] = [
                asdict(link) for link in issue.linked_issues.caused_by
            ]

    bounce_history_list = None
    if issue.bounce_history:
        bounce_history_list = [asdict(b) for b in issue.bounce_history]

    return {
        "key": issue.key,
        "summary": issue.summary,
        "description": issue.description,
        "labels": issue.labels,
        "issue_type": issue.issue_type,
        "assignee": issue.assignee,
        "assignee_account_id": issue.assignee_account_id,
        "assignee_history": issue.assignee_history,
        "assignee_history_account_ids": issue.assignee_history_account_ids,
        "description_quality": {
            "has_description": issue.description_analysis.has_description,
            "gaps": issue.description_analysis.gaps,
            "char_count": issue.description_analysis.char_count,
            "word_count": issue.description_analysis.word_count,
        },
        "development_info": development_info_dict,
        "dev_status_unavailable": getattr(issue, "dev_status_unavailable", False),
        "figma_unavailable": getattr(issue, "figma_unavailable", False),
        "figma_status": getattr(issue, "figma_status", None),
        "comments_unavailable": getattr(issue, "comments_unavailable", False),
        "attachments": attachments_list,
        "comments": comments_list,
        "parent": parent_info_dict,
        "children": children_list,
        "linked_issues": linked_info_dict,
        # Every issue-link key, any type. Not part of the generate payload
        # (prompt_payload leaves it out): the watcher groups related tickets on it.
        "link_keys": list(getattr(issue, "link_keys", None) or []),
        "status": issue.status,
        "status_category": issue.status_category,
        "bounce_history": bounce_history_list,
        "story_points": issue.story_points,
    }


def prompt_payload(serialized: dict) -> dict:
    """Narrow a ``serialize_issue`` dict to the generate-request shape.

    Mirrors ``buildTicketPayload`` in ``frontend/src/hooks/useTestPlan.js``
    field for field — that parity is the point, since it's what makes a
    server-side generate produce the same plan the UI would.
    """
    attachments = serialized.get("attachments") or []
    return {
        "ticket_key": serialized["key"],
        "summary": serialized["summary"],
        "description": serialized.get("description"),
        "issue_type": serialized["issue_type"],
        "testing_context": {},
        "development_info": serialized.get("development_info"),
        "dev_status_unavailable": bool(serialized.get("dev_status_unavailable")),
        "figma_unavailable": bool(serialized.get("figma_unavailable")),
        "figma_status": serialized.get("figma_status") or None,
        "comments_unavailable": bool(serialized.get("comments_unavailable")),
        "image_urls": [a["url"] for a in attachments if a.get("url")] or None,
        "comments": serialized.get("comments") or None,
        # Rule AT names a prod remediation's owner: the PR author, else this.
        "assignee": serialized.get("assignee") or None,
        "parent_info": serialized.get("parent") or None,
        "child_info": serialized.get("children") or None,
        "linked_info": serialized.get("linked_issues") or None,
        "bounce_history": serialized.get("bounce_history") or None,
    }


async def fetch_ticket_payload(ticket_key: str, *, jira: JiraClient | None = None) -> dict:
    """Fetch `ticket_key` from Jira and return its generate-request payload.

    Propagates the ``Jira*Error`` family untouched so callers can decide
    whether a missing ticket is a 404, a CLI error message, or a skipped
    row in a batch.
    """
    client = jira or JiraClient()
    issue = await client.get_issue(ticket_key)
    return prompt_payload(serialize_issue(issue))


# --------------------------------------------------------------------------
# Generation
# --------------------------------------------------------------------------


async def _download_images(
    image_urls: list[str] | None, *, jira: JiraClient | None = None
) -> list | None:
    """Download up to ``MAX_PROMPT_IMAGES`` attachments as base64 for the prompt.

    Returns None (not an empty list) when nothing downloadable was found,
    matching what the LLM clients expect for "no images".
    """
    if not image_urls:
        return None
    client = jira or JiraClient()
    images: list = []
    for image_url in image_urls[:MAX_PROMPT_IMAGES]:
        image_data = await client.download_image_as_base64(image_url)
        if image_data:
            images.append(image_data)
    return images or None


async def _load_previous_plan(ticket_key: str) -> tuple[dict | None, str | None]:
    """The stored single-ticket plan for ``ticket_key`` that QA's marks are on.

    Returns ``(previous, gap)``. ``previous`` is ``{plan_id, body,
    progress_key, checked_ids}``, or None when the ticket has no earlier plan.
    Of the ticket's own plans, newest first, it takes the first with recorded
    marks, else the first posted to Jira, else the newest. Picking the newest
    alone would map from an unposted draft that nobody tested: SK-2822's v2
    (plan 622) would have become the "previous" plan, and the nine passes on
    plan 620 would have dropped out of the report. A batch plan that included
    the ticket is skipped, because its key and ids belong to the batch. ``gap``
    says why nothing could be read when the lookup failed. Without the previous
    plan a regeneration cannot keep ids stable or report what it moved, and the
    plan must say so rather than look like a first version.
    """
    try:
        db = get_db()
        candidates = []
        for plan, tickets in await plan_repository.find_plans_for_tickets(
            db, ticket_keys=[ticket_key], limit=10
        ):
            if [t.upper() for t in tickets] != [ticket_key.upper()]:
                continue
            key = progress_key_service.build_progress_key(tickets, plan.body)
            row = await test_plan_progress_repository.get_progress(db, progress_key=key)
            try:
                checked = json.loads(row.checked_ids or "[]") if row is not None else []
            except (ValueError, TypeError):
                checked = []
            candidates.append({
                "plan_id": plan.id,
                "body": plan.body,
                "progress_key": key,
                "checked_ids": [c for c in checked if isinstance(c, str)],
                "_posted": bool(getattr(plan, "jira_comment_id", None)),
            })
        chosen = (
            next((c for c in candidates if c["checked_ids"]), None)
            or next((c for c in candidates if c["_posted"]), None)
            or (candidates[0] if candidates else None)
        )
        if chosen is None:
            return None, None
        chosen.pop("_posted")
        return chosen, None
    except Exception as exc:  # noqa: BLE001 — degrade the remap, not the plan
        logger.exception("previous plan lookup failed for %s", ticket_key)
        return None, f"the previous plan could not be read ({type(exc).__name__})"


async def _load_seed_regressions(ticket_key: str, parent_key: str) -> list[dict]:
    """Prior Bug Lens regression tests from sibling tickets under the same parent.

    Best-effort: a DB hiccup here degrades the plan's seeding, not the plan.
    """
    try:
        db = get_db()
        seeds = await bug_analysis_repository.find_seed_regression_tests(
            db,
            ticket_key=ticket_key,
            parent_key=parent_key,
            limit=5,
        )
        seed_count = sum(len(s.get("regression_tests") or []) for s in seeds)
        logger.info(
            "seed_regressions: ticket=%s parent=%s sources=%d total_tests=%d",
            ticket_key,
            parent_key,
            len(seeds),
            seed_count,
        )
        return seeds
    except Exception:
        logger.exception("find_seed_regression_tests failed; continuing without seeds")
        return []


async def _load_regression_history(request, seed_regressions: list[dict]) -> dict | None:
    """Earlier tickets' "this broke here before" checks on the same files.

    Mongo reads only, run beside the other pre-plan reads. Best-effort: a
    failed read leaves the plan as it would have been without history, and
    the plan records why (``summary.error``) instead of looking like a ticket
    with no history.
    """
    if not settings.regression_history_enabled:
        return None
    try:
        return await regression_history.retrieve(
            get_db(),
            ticket_key=request.ticket_key,
            development_info=request.development_info,
            exclude_bug_lens_keys=[
                k for s in seed_regressions or [] for k in (s.get("source_ticket_keys") or [])],
            as_of=settings.regression_history_as_of,
        )
    except Exception as exc:  # noqa: BLE001 — degrade the hint, not the plan
        logger.exception("regression history lookup failed for %s", request.ticket_key)
        return {"items": [], "block": "",
                "summary": {"offered": [], "error": f"history could not be read ({type(exc).__name__})"}}


async def _borrow_sibling_sources(ticket_key: str, parent_key: str | None,
                                  summary: str = "", description: str | None = None) -> dict:
    """PRs from the other children of ``parent_key`` that are relevant to this
    ticket, each tagged with the sibling it belongs to and why it was
    borrowed (``sibling_borrow``), plus every PR considered and left out.

    ``lookup_failed`` is kept apart from "no sibling has a PR": the plan
    tells the tester which one happened, and only the second is a finding.
    """
    out: dict = {
        "pull_requests": [],
        "borrowed_from": [],
        "dev_status_unavailable": [],
        "lookup_failed": False,
        "siblings_considered": 0,
        "prs_considered": 0,
        "prs_dropped": [],
    }
    if not parent_key:
        return out
    try:
        result = await sibling_borrow.borrow(
            JiraClient(), ticket_key, summary, description, parent_key
        )
    except Exception:
        logger.exception(
            "sibling source lookup failed for %s under %s", ticket_key, parent_key
        )
        out["lookup_failed"] = True
        return out
    out["dev_status_unavailable"] = result["dev_status_unavailable"]
    out["siblings_considered"] = result["siblings_considered"]
    out["prs_considered"] = result["prs_considered"]
    out["prs_dropped"] = list(result["prs_dropped"])
    for key, pr, reason in result["selected"]:
        # GitHub, read only now, is the authority on state: a PR Jira still
        # lists as open may have been closed unmerged.
        filtered, _ = filter_development_info({"pull_requests": [asdict(pr)]})
        prs = (filtered or {}).get("pull_requests") or []
        if not prs:
            out["prs_dropped"].append({
                "key": key, "title": pr.title, "url": pr.url,
                "reason": "closed without merging (GitHub)",
            })
            continue
        if key not in out["borrowed_from"]:
            out["borrowed_from"].append(key)
        out["pull_requests"].extend(
            {**p, "borrowed_from": key, "borrow_reason": reason} for p in prs
        )
    return out


def _doc_only_links(request: GenerateTestPlanRequest, original_dev_info: dict | None) -> list[str]:
    """n57: the linked doc when this ticket is doc-only, else [].

    Only a ticket with no PR at all (not even a declined one) whose comments
    were read; the watcher's links (which may include remote links) win, and
    a browser payload derives them from the summary, description and comments.
    """
    from ..doc_deliverable import doc_only_links

    if request.comments_unavailable:
        return []
    if [p for p in ((original_dev_info or {}).get("pull_requests") or []) if isinstance(p, dict)]:
        return []
    if request.doc_links:
        return list(request.doc_links)
    return doc_only_links(issue_type=request.issue_type, summary=request.summary,
                          texts=[request.description, request.comments or []])


async def _write_from_acs(
    request: GenerateTestPlanRequest,
    original_dev_info: dict | None,
    provenance: dict,
    *,
    ac_count: int,
    parent_key: str | None,
    doc_links: list[str] | None = None,
) -> tuple[GenerateTestPlanRequest, dict, dict]:
    """Switch a PR-less ticket with ACs into spec-only mode.

    A doc-only ticket (n57, ``doc_links``) borrows no sibling PRs: its
    deliverable is the linked doc, and code from a sibling would turn a doc
    review into an app test.

    Returns the request (with any borrowed sibling PRs in its
    development_info), the provenance (with those PRs recorded against the
    sibling they came from), and the ``spec_only`` record that the prompt and
    the rendered plan both read.
    """
    if doc_links:
        borrowed = {"borrowed_from": [], "lookup_failed": False,
                    "dev_status_unavailable": False, "siblings_considered": 0,
                    "prs_considered": 0, "pull_requests": [], "prs_dropped": []}
    else:
        borrowed = await _borrow_sibling_sources(
            request.ticket_key, parent_key, request.summary, request.description
        )
    spec_only = {
        "ac_count": ac_count,
        # A Spike with no PR is planned even without ACs (n50): its outcome,
        # as the description and comments state it, is the spec.
        "spike": (request.issue_type or "").strip().lower() == "spike",
        # n57: the deliverable is this doc; the plan reviews it.
        "doc_links": list(doc_links or []),
        "parent_key": parent_key,
        "borrowed_from": borrowed["borrowed_from"],
        "sibling_lookup_failed": borrowed["lookup_failed"],
        "siblings_dev_status_unavailable": borrowed["dev_status_unavailable"],
        "siblings_considered": borrowed["siblings_considered"],
        "sibling_prs_considered": borrowed["prs_considered"],
        "borrowed_prs": [
            {"key": pr["borrowed_from"], "title": pr.get("title"), "url": pr.get("url"),
             "reason": pr["borrow_reason"]}
            for pr in borrowed["pull_requests"]
        ],
        "sibling_prs_dropped": borrowed["prs_dropped"],
    }
    dev = dict(request.development_info or {})
    if borrowed["pull_requests"]:
        dev["pull_requests"] = list(dev.get("pull_requests") or []) + borrowed[
            "pull_requests"
        ]
        own_prs = list((original_dev_info or {}).get("pull_requests") or [])
        provenance = build_provenance(
            {
                **(original_dev_info or {}),
                "pull_requests": own_prs + borrowed["pull_requests"],
            }
        )
        own_count = sum(1 for pr in own_prs if isinstance(pr, dict))
        for entry, pr in zip(
            provenance["pull_requests"][own_count:], borrowed["pull_requests"]
        ):
            entry["ticket_key"] = pr["borrowed_from"]
            entry["borrowed"] = True
            entry["borrow_reason"] = pr["borrow_reason"]
    dev["spec_only"] = spec_only
    provenance["spec_only"] = spec_only_notice(spec_only)
    logger.info(
        "spec_only: %s has no PR of its own; writing from %d AC(s), borrowing "
        "%d of %d sibling PR(s) from %s%s",
        request.ticket_key,
        ac_count,
        len(borrowed["pull_requests"]),
        borrowed["prs_considered"],
        borrowed["borrowed_from"] or "no sibling",
        " (sibling lookup failed)" if borrowed["lookup_failed"] else "",
    )
    return request.model_copy(update={"development_info": dev}), provenance, spec_only


async def _discover_deployments(development_info: dict | None) -> dict:
    """Deploy sources and CI pipelines recorded in deployments repos.

    See ``build_targets.discover_deployments``. Never raises: a failed
    discovery returns nothing found plus the error, so the plan says the
    deployments repo was not read instead of saying there is no CI.
    """
    prs = [p for p in ((development_info or {}).get("pull_requests") or []) if isinstance(p, dict)]
    empty = {"deployments_repos": [], "deploy_sources": {}, "pipelines": {}, "errors": []}
    if not prs:
        return empty
    from ..build_targets import discover_deployments
    from ..github_client import GitHubClient

    try:
        return await discover_deployments(
            GitHubClient(), prs, configured_sources=settings.deploy_state_sources,
            deployments_repos=settings.deployments_repos,
        )
    except Exception as e:
        logger.warning("deployments discovery failed: %s", e)
        return {**empty, "errors": [f"deployments repos could not be read ({type(e).__name__})"]}


async def _read_build_evidence(development_info: dict | None, mentioned: str,
                               ticket_keys: dict[int, list[str]] | list[str] | None = None,
                               ) -> tuple[dict, list[dict], list[dict]]:
    """``(deployments, deploy_state, repo_evidence)``: discovery first, since
    both reads use what it finds, then the two reads side by side.

    ``ticket_keys`` first marks which PRs name the ticket (the build gate,
    ``build_targets.annotate_ticket_match``), so files are read and checks
    written at the implementing PR's commit, not at an unrelated one's.
    """
    await _annotate_ticket_match(development_info, ticket_keys)
    deployments = await _discover_deployments(development_info)
    deploy_state, repo_evidence = await asyncio.gather(
        _read_deploy_state(development_info, deployments),
        _read_repo_evidence(development_info, mentioned, deployments),
    )
    return deployments, deploy_state, repo_evidence


async def _annotate_ticket_match(development_info: dict | None, ticket_keys) -> None:
    """Set ``ticket_match`` on each PR. ``ticket_keys`` is the key list for every
    PR, or ``{id(pr): [key]}`` when a batch's PRs belong to different tickets.
    Never raises: an unannotated PR gates the build as before."""
    prs = [p for p in ((development_info or {}).get("pull_requests") or []) if isinstance(p, dict)]
    if not prs or not ticket_keys:
        return
    from ..build_targets import annotate_ticket_match
    from ..github_client import GitHubClient

    try:
        github = GitHubClient()
        if isinstance(ticket_keys, dict):
            for pr in prs:
                await annotate_ticket_match(github, [pr], ticket_keys.get(id(pr)) or [])
        else:
            await annotate_ticket_match(github, prs, ticket_keys)
    except Exception as e:
        logger.warning("ticket-key match for the build gate failed: %s", e)


async def _scope_sources_to_ticket(development_info: dict | None, provenance: dict,
                                   ticket_key: str | None) -> tuple[dict | None, dict]:
    """Match every linked PR against the ticket key, then keep only the
    ticket's own PRs as sources once it has one (``source_grounding.scope_to_ticket``).
    Runs before the spec-only check, the prompt, the critics and the build
    evidence, so cases, deploy warnings and build checks all read the same
    PR set. Never raises: if matching fails the PRs stay as they were."""
    await _annotate_ticket_match(development_info, [ticket_key] if ticket_key else None)
    try:
        return scope_to_ticket(development_info, provenance, ticket_key)
    except Exception as e:
        logger.warning("scoping %s's PRs to the ticket failed: %s", ticket_key, e)
        return development_info, provenance


async def _read_deploy_state(development_info: dict | None, deployments: dict | None = None) -> list[dict]:
    """Deployment state for the ticket's PRs; [] when no source is configured
    or was found in a deployments repo."""
    sources = {**((deployments or {}).get("deploy_sources") or {}), **settings.deploy_state_sources}
    prs = (development_info or {}).get("pull_requests") or []
    if not sources or not prs:
        return []
    from ..github_client import GitHubClient
    try:
        return await read_deploy_state(GitHubClient(), prs, sources,
                                       services=(deployments or {}).get("deploy_services"))
    except Exception as e:
        logger.warning("deploy state unavailable: %s", e)
        return []


async def _read_repo_evidence(development_info: dict | None, mentioned: str,
                              deployments: dict | None = None) -> list[dict]:
    """Tests, CI config, Dockerfiles and lockfiles at the merge commit (rules C, D, F).

    Never raises: a repo that could not be read comes back with ``error`` set,
    which the plan reports instead of making claims about it.
    """
    prs = [p for p in ((development_info or {}).get("pull_requests") or []) if isinstance(p, dict)]
    if not prs:
        return []
    from ..github_client import GitHubClient

    try:
        return await gather_repo_evidence(GitHubClient(), prs, mentioned, deployments)
    except Exception as e:
        logger.warning("repo evidence read failed: %s", e)
        return [{"repo": r, "ref": None, "error": f"repo evidence read failed: {type(e).__name__}",
                 "test_sources": {}, "truncated": [], "build": None}
                for r in sorted({p.get("repository") for p in prs if p.get("repository")})]


async def _read_sources(development_info: dict | None):
    """Changed files read whole, locale resources and client auth configs
    (``source_facts.read_source_index``).

    None when there are no PRs to read; a string saying why when the read
    itself broke, so the plan reports the re-read as not run rather than as
    clean."""
    prs = [p for p in ((development_info or {}).get("pull_requests") or []) if isinstance(p, dict)]
    if not prs:
        return None
    from ..github_client import GitHubClient
    try:
        return await read_source_index(GitHubClient(), prs)
    except Exception as e:
        logger.warning("source read failed: %s", e)
        return f"the changed files could not be read whole ({type(e).__name__}), so no code claim was re-checked"


def _attach_source_facts(dev: dict, index, provenance: dict, context_gaps: list[str]) -> dict | None:
    """Put the source facts on ``dev`` for the prompt; record what was read."""
    if isinstance(index, str):
        context_gaps.append(index)
        return None
    if index is None:
        return None
    facts = build_source_facts(index, settings.runner_token_sources)
    dev["source_facts"] = facts
    provenance["source_facts"] = {
        "files_read": len(index.files), "ui_strings": len(facts["ui_strings"]),
        "rule_functions": len(facts["functions"]), "client_auth_configs": len(facts["client_auth"]),
        "unreadable": len(index.unreadable),
    }
    if index.unreadable:
        context_gaps.append(
            f"{len(index.unreadable)} changed file(s) could not be read whole, so labels and rules "
            "in them cannot be re-checked: " + ", ".join(p for _, p in list(index.unreadable)[:3]))
    return facts


async def _verify_grounding(test_plan, index, dev_infos: list, provenance: dict, *, multi: bool,
                            facts: dict | None, repo_evidence, exploration, label: str) -> None:
    """Re-read every code claim before the plan is saved (src/app/grounding_verification.py)."""
    from ..github_client import GitHubClient
    if index is None:
        return  # no pull requests: nothing cites code
    if isinstance(index, str):
        provenance["grounding_verification"] = {"error": index, "checked": 0, "downgraded": 0, "unchecked": 0}
        provenance.setdefault("critics_unavailable", []).append(index)
        return
    shown = shown_lines(
        dev_infos, multi=multi, facts=facts, repo_evidence=repo_evidence, exploration=exploration,
        full_file_budget=settings.full_file_budget_chars if settings.full_file_grounding else None,
    )
    report = await run_grounding_verification(
        test_plan, index, GitHubClient(),
        shown=shown, token_sources=settings.runner_token_sources,
    )
    provenance["grounding_verification"] = report
    if report.get("error"):
        provenance.setdefault("critics_unavailable", []).append(report["error"])
    logger.info(
        "grounding re-read for %s: %d checked, %d downgraded, %d unchecked, %d need a client token",
        label, report.get("checked", 0), report.get("downgraded", 0), report.get("unchecked", 0),
        len(report.get("needs_client_equivalent_token") or []),
    )


async def _read_flag_state(request) -> list[dict]:
    """What the flags this ticket touches serve per environment; [] when off."""
    sources = settings.ld_flag_sources
    token = settings.launchdarkly_api_token
    prs = ((request.development_info or {}).get("pull_requests")) or []
    if not sources or not token or not prs:
        return []
    ticket_text = [request.summary or "", request.description or ""]
    texts_by_repo: dict[str, list[str]] = {}
    for pr in prs:
        repo = pr.get("repository")
        if repo not in sources:
            continue
        texts = texts_by_repo.setdefault(repo, list(ticket_text))
        texts.append(pr.get("github_description") or "")
        for f in pr.get("files_changed") or []:
            texts += [f.get("patch") or "", f.get("full_content") or ""]
    if not texts_by_repo:
        return []
    try:
        return await read_flag_state(LaunchDarklyReader(token), texts_by_repo, sources)
    except Exception as e:
        logger.warning("flag state unavailable: %s", e)
        return [{"project": "*", "key": None, "name": None, "envs": {},
                 "error": f"flag state read failed: {type(e).__name__}"}]


async def _explore_code(request, llm) -> dict | None:
    """Findings about code outside the PR diffs; None when exploration is off."""
    if not settings.exploration_enabled or not hasattr(llm, "_post_messages"):
        return None
    prs = ((request.development_info or {}).get("pull_requests")) or []
    if not prs:
        return None
    from ..github_client import GitHubClient
    result = await explore(llm, GitHubClient(), summary=request.summary,
                           description=request.description, pull_requests=prs)
    logger.info("code exploration for %s: %s", request.ticket_key, summary_line(result))
    return result


async def generate_single(
    request: GenerateTestPlanRequest, *, llm=None, trigger: str | None = None
) -> dict:
    """Generate, critique, score and persist a single-ticket test plan.

    Raises ``NonTestableIssueError`` for an Epic and lets ``LLMError``
    propagate; both are recorded against the run before they escape.
    """
    if request.issue_type in NON_TESTABLE_ISSUE_TYPES:
        raise NonTestableIssueError(request.issue_type)

    # Count every Claude call from here on toward this run's tokens and cost.
    llm_usage.begin()

    # Resolve what this run is allowed to ground cases in, BEFORE anything
    # reads development_info. Closed-unmerged PRs are dropped here and never
    # reach the prompt or the critics; provenance keeps a record of them so
    # the plan can say what was skipped and why.
    original_dev_info = request.development_info
    filtered_dev_info, provenance = filter_development_info(original_dev_info)
    # Then keep only the ticket's own PRs once it has one: the dev panel and
    # the link scan also list other tickets' PRs that merely mention this key.
    filtered_dev_info, provenance = await _scope_sources_to_ticket(
        filtered_dev_info, provenance, request.ticket_key)
    request = request.model_copy(update={"development_info": filtered_dev_info})
    # Recorded so a later ticket's regression-history lookup matches this plan
    # on the files it changed, and prefers it when it bounced.
    regression_history.record_changed_files(provenance, filtered_dev_info)
    if request.bounce_history:
        provenance["bounce_count"] = len(request.bounce_history)

    parent_key =(request.parent_info or {}).get("key")
    parent_key_clean = (
        parent_key if isinstance(parent_key, str) and parent_key.strip() else None
    )

    # No PR of its own, but acceptance criteria: the ACs are the spec, so
    # write the plan from them. SK-2627 (a QA-only ticket whose email was
    # built under a sibling) got no plan at all here, and the two broken
    # email buttons its ACs described were never tested. Where the
    # implementation landed under a sibling, its PRs are borrowed so cases can
    # still be checked against code.
    spec_only: dict | None = None
    if (
        settings.require_source_grounding
        and not has_grounding_source(provenance)
        and not request.dev_status_unavailable
    ):
        own_acs = extract_acceptance_criteria(request.description)
        doc_links = _doc_only_links(request, original_dev_info)
        if own_acs or doc_links or (request.issue_type or "").strip().lower() == "spike":
            request, provenance, spec_only = await _write_from_acs(
                request,
                original_dev_info,
                provenance,
                ac_count=len(own_acs),
                parent_key=parent_key_clean,
                doc_links=doc_links,
            )

    # A design the ticket linked and we could not read. Recorded on the plan so
    # the tester sees it, and carried into development_info so the generator
    # writes "compare against the design — unavailable, ask for it" instead of
    # quietly omitting every visual check. figma_context already lives in
    # development_info, so its absence belongs there too. Done before the run
    # is recorded: it used to run after start_run, so not one run ever stored
    # provenance.figma_unavailable.
    if request.figma_unavailable:
        provenance["figma_unavailable"] = True
        dev_for_prompt = dict(request.development_info or {})
        dev_for_prompt["figma_unavailable"] = True
        request = request.model_copy(update={"development_info": dev_for_prompt})
        logger.warning(
            "figma unavailable for %s; the plan will say so rather than skip "
            "visual checks silently", request.ticket_key,
        )

    flags = derive_context_flags(request)
    run_ctx = await run_tracker.start_run(
        run_type=RunType.test_plan,
        ticket_keys=[request.ticket_key],
        model=settings.llm_model,
        llm_provider=settings.llm_provider,
        ticket_title=request.summary,
        ticket_issue_type=request.issue_type,
        ticket_parent_key=parent_key_clean,
        source_provenance=provenance,
        trigger=trigger,
        **flags,
    )

    # No merged and no open PR means there is nothing to write cases
    # against. Emitting a plan anyway is the SK-2609 failure: ten cases of
    # speculation that read as authoritative and cost a tester a cycle
    # each. Say what was searched instead, and ask for a PR or a spec.
    if (
        settings.require_source_grounding
        and not has_grounding_source(provenance)
        and spec_only is None
    ):
        if request.dev_status_unavailable:
            provenance["dev_status_unavailable"] = True
            logger.warning(
                "source lookup unavailable for %s; refusing to report it as "
                "having no implementation",
                request.ticket_key,
            )
            await run_tracker.fail(run_ctx, error_code="dev_status_unavailable")
            raise SourceLookupUnavailableError(request.ticket_key)
        logger.info(
            "no_source: %s has no merged or open PR (%d closed-unmerged skipped) "
            "and no acceptance criteria; returning a no-implementation result "
            "instead of a plan",
            request.ticket_key,
            provenance.get("excluded_pr_count", 0),
        )
        await run_tracker.skip(run_ctx, reason="no_source")
        return no_source_result(request.ticket_key, provenance)

    seed_regressions: list[dict] = []
    if parent_key_clean:
        seed_regressions = await _load_seed_regressions(
            request.ticket_key, parent_key_clean
        )

    try:
        llm = llm or get_llm_client()

        # Three independent legs, all of which have to finish before the
        # generator prompt can be built: Jira attachment downloads, Slack
        # link resolution, and the pre-plan deliverable classifier (an LLM
        # round-trip of its own when it is enabled). None of them reads
        # another's output, so running them in sequence only added their
        # latencies together — on a ticket with three attachments and a
        # Slack thread in the description, that was most of the wait before
        # the first token of the plan.
        #
        # The classifier names the deliverable + verification surface so the
        # generator can anchor cases to the right target and the post-plan
        # surface critic has something to check against. Gated by
        # settings.surface_classifier_enabled; off means it returns None
        # immediately and this gather costs nothing extra.
        # Rule E's checklist and the text the lockfile finding quotes from.
        requirements = extract_requirements(
            request.description, extract_acceptance_criteria(request.description)
        )
        mentioned = " ".join(
            [request.description or ""]
            + [f.get("patch") or "" for pr in ((request.development_info or {}).get("pull_requests") or [])
               if isinstance(pr, dict) for f in (pr.get("files_changed") or []) if isinstance(f, dict)]
        )
        images, (resolved_slack, slack_gaps), deliverable, (deployments, deploy_state, repo_evidence), flag_state, exploration, source_index, history = await asyncio.gather(
            llm_usage.timed("images", _download_images(request.image_urls)),
            llm_usage.timed("slack", resolve_slack_messages_in_text(request.description, request.comments)),
            llm_usage.timed("classify_deliverable", classify_deliverable(
                llm,
                ticket_key=request.ticket_key,
                summary=request.summary,
                description=request.description,
                issue_type=request.issue_type,
                development_info=request.development_info,
            )),
            llm_usage.timed("build_evidence", _read_build_evidence(request.development_info, mentioned, [request.ticket_key])),
            llm_usage.timed("flag_state", _read_flag_state(request)),
            llm_usage.timed("exploration", _explore_code(request, llm)),
            llm_usage.timed("read_sources", _read_sources(request.development_info)),
            llm_usage.timed("regression_history", _load_regression_history(request, seed_regressions)),
        )
        # Sources the ticket points at that we could not read. Recorded on the
        # plan and handed to the generator so it writes around nothing in
        # silence. Confluence gaps are added inside the client, which is where
        # those pages are fetched.
        context_gaps = list(slack_gaps) + list(deployments.get("errors") or [])
        _record_deployments(provenance, deployments)
        # Which test environment runs which of the ticket's PRs. Read at
        # generation time, because it is the one input that goes stale fastest.
        if deploy_state:
            dev_for_prompt = dict(request.development_info or {})
            dev_for_prompt["deploy_state"] = deploy_state
            request = request.model_copy(update={"development_info": dev_for_prompt})
            provenance["deploy_state"] = [
                {k: e.get(k) for k in ("env", "repo", "tag", "error", "role", "hosts", "service", "ships")} for e in deploy_state
            ]
            unread = sorted({f"{e['env']} ({e['repo']})" for e in deploy_state if e["error"]})
            if unread:
                context_gaps.append(
                    "the deployed build could not be checked for "
                    + ", ".join(unread)
                    + ", so the plan cannot say whether those environments run this change"
                )
        if repo_evidence or requirements:
            dev_for_prompt = dict(request.development_info or {})
            dev_for_prompt["repo_evidence"] = repo_evidence
            dev_for_prompt["requirements"] = requirements
            request = request.model_copy(update={"development_info": dev_for_prompt})
            for e in repo_evidence:
                if e.get("error"):
                    context_gaps.append(
                        e["error"] + ", so no case can be counted as covered by a unit test "
                        "and the plan makes no claim about CI or what ships"
                    )
        if exploration:
            provenance["code_exploration"] = json.loads(summary_line(exploration))
            if exploration.get("findings"):
                dev_for_prompt = dict(request.development_info or {})
                dev_for_prompt["code_exploration"] = exploration
                request = request.model_copy(update={"development_info": dev_for_prompt})
            if exploration.get("error"):
                context_gaps.append(
                    "code outside the pull requests could not be fully explored "
                    f"({exploration['error']}), so sibling routes and callers may be missing"
                )
        # Labels, rules and client token scopes read from the whole changed
        # files, for the prompt and for the re-read before save.
        dev_for_prompt = dict(request.development_info or {})
        source_facts = _attach_source_facts(dev_for_prompt, source_index, provenance, context_gaps)
        if source_facts is not None:
            request = request.model_copy(update={"development_info": dev_for_prompt})
        if flag_state:
            dev_for_prompt = dict(request.development_info or {})
            dev_for_prompt["flag_state"] = flag_state
            request = request.model_copy(update={"development_info": dev_for_prompt})
            provenance["flag_state"] = [
                {k: e[k] for k in ("project", "key", "error")} for e in flag_state
            ]
            unread = sorted({e["key"] or e["project"] for e in flag_state if e["error"]})
            if unread:
                context_gaps.append(
                    "feature flag state could not be read from LaunchDarkly for "
                    + ", ".join(unread)
                    + ", so the plan cannot say what those flags serve in each environment"
                )
        # A read that failed is a gap, exactly like a Confluence page that
        # would not load. context_gaps is a list of strings precisely so a new
        # source needs no new plumbing to reach the prompt and the tester.
        unreadable_prs = [
            pr.get("url") or pr.get("title") or "a pull request"
            for pr in ((request.development_info or {}).get("pull_requests") or [])
            if isinstance(pr, dict) and pr.get("github_enrichment_failed")
        ]
        if unreadable_prs:
            context_gaps.append(
                f"{len(unreadable_prs)} linked pull request(s) could not be read "
                f"from GitHub, so their diffs are missing and cases cannot be "
                f"grounded in them: {', '.join(unreadable_prs[:3])}"
            )
        if request.comments_unavailable:
            context_gaps.append(
                "the ticket's comments could not be read, so anything reported "
                "in a comment — a bounce reason, a reproduction step — is "
                "missing from this plan"
            )
        if context_gaps:
            provenance["context_gaps"] = context_gaps
            logger.warning("context unavailable for %s: %s",
                           request.ticket_key, "; ".join(context_gaps))
        slack_messages_for_prompt = (
            [asdict(m) for m in resolved_slack] if resolved_slack else None
        )

        testing_context = dict(request.testing_context or {})
        if deliverable is not None and deliverable.artifact_type != "unknown":
            testing_context["deliverable_hint"] = format_deliverable_hint(deliverable)
        previous, previous_gap = (
            await _load_previous_plan(request.ticket_key)
            if settings.regenerate_in_place else (None, None)
        )
        if previous is not None:
            testing_context["previous_plan"] = plan_revision.render_previous_plan(
                plan_id=previous["plan_id"],
                progress_key=previous["progress_key"],
                body=previous["body"],
                checked_ids=previous["checked_ids"],
            )
        if history is not None:
            provenance["regression_history"] = history["summary"]
            if history["block"]:
                testing_context["regression_history"] = history["block"]

        test_plan = await llm_usage.timed("generate", llm.generate_test_plan(
            ticket_key=request.ticket_key,
            summary=request.summary,
            description=request.description,
            testing_context=testing_context,
            development_info=request.development_info,
            images=images,
            comments=request.comments,
            parent_info=request.parent_info,
            child_info=request.child_info,
            linked_info=request.linked_info,
            slack_messages=slack_messages_for_prompt,
            seed_regressions=seed_regressions or None,
            bounce_history=request.bounce_history,
            context_gaps=context_gaps or None,
        ))

        # Explorer findings the plan never mentions get cases from one separate
        # call, before the critics, so they are checked like any other case.
        exploration_data = (request.development_info or {}).get("code_exploration")
        if settings.exploration_repair_enabled and exploration_data and exploration_data.get("findings"):
            repair = await llm_usage.timed("exploration_repair", repair_dropped_findings(
                llm, test_plan, exploration_data, summary=request.summary))
            provenance.setdefault("code_exploration", {}).update(repair)
            if repair.get("repair_error"):
                context_gaps.append(
                    "cases could not be written for explorer findings the plan missed "
                    f"({repair['repair_error']})"
                )
                provenance["context_gaps"] = context_gaps

        # AC coverage for the single-ticket plan. Previously only the
        # multi-ticket endpoint computed this, so a plain Story (no children)
        # had no coverage safety net at all — the SK-2290 failure, where
        # dropped AC items shipped silently. Build the same per-ticket index
        # the multi-ticket path uses so compute_ac_coverage can flag both
        # fully-uncovered ACs and compound ACs whose sub-actions were dropped.
        single_ticket_data = [
            {
                "ticket_key": request.ticket_key,
                "acceptance_criteria": extract_acceptance_criteria(request.description),
            }
        ]
        single_ticket_dev_info = [
            {
                "ticket_key": request.ticket_key,
                "development_info": request.development_info,
            }
        ]
        # Passed-case titles from the previous plan. Passes that rewrite or
        # split a case leave these alone: a recorded result keeps describing
        # the case it was recorded on.
        passed_titles = (
            plan_revision.passed_titles(previous["body"], previous["checked_ids"])
            if previous is not None else frozenset()
        )
        # One case per action, before the critics so the split cases are
        # checked like any other: a case that walks through several actions of
        # a compound AC is rewritten as one case per action
        # (src/app/compound_ac_split.py). An incomplete split keeps the
        # original, and compute_ac_coverage reports it as collapsed.
        if settings.compound_ac_split_enabled:
            split = await llm_usage.timed("compound_ac_split", split_collapsed_cases(
                llm, test_plan, single_ticket_data, summary=request.summary,
                protected_titles=passed_titles,
            ))
            if split:
                provenance["compound_ac_split"] = split
            if split.get("split_error"):
                provenance.setdefault("critics_unavailable", []).append(
                    "cases that perform several actions of one acceptance criterion "
                    f"could not be split ({split['split_error']})"
                )
        # Rule AU, before the critic chain: a second, different model reviews
        # the plan against the generator's own sources. Its fixes and added
        # cases then go through every critic below; what it cannot fix is
        # marked on the case (src/app/second_review.py). Off by default.
        await llm_usage.timed("second_review", run_second_review(
            llm, test_plan, provenance, protected_titles=passed_titles, label=request.ticket_key))
        # Regression-grounding critic — the only pass that reads
        # `regression_checklist`. The four case critics below iterate exactly
        # happy_path / edge_cases / integration_tests and append to
        # `grounding_warnings`, so before this existed a checklist line naming
        # a control the app never had (SK-2342's "Text" share option, its seek
        # control) reached a tester unchecked. Narrows the wording of such a
        # line; never removes a line, so the section count — and therefore the
        # plan's progress-key fingerprint — is unaffected.
        #
        # Started here rather than awaited last because it touches a disjoint
        # part of the plan from all four case critics: nothing it reads is
        # written by them, and nothing it writes is read by them. Its latency
        # therefore overlaps the chain's instead of following it. The overlap
        # is in the LLM round-trips, not in the GitHub searches — those
        # serialize behind the process-wide code-search limiter either way,
        # and interleaving them means either critic can now be the one that
        # runs out of budget. Both report that in `critics_unavailable` rather
        # than reporting a clean check, which is the property that makes the
        # interleaving safe to accept.
        regression_critic = asyncio.create_task(
            llm_usage.timed("critic_regression", run_regression_grounding_critic(llm, test_plan, single_ticket_dev_info))
        )
        critic_gaps: list[str] = []
        try:
            # Grounding critic — catch cases that cite an AC by number but test
            # a behaviour that AC's text doesn't actually contain (e.g. a
            # "filter by date range" case tagged against an AC that only says
            # "viewable"). Runs before compute_ac_coverage so any badges added
            # here survive the covers_acs cleanup pass.
            critic_gaps += [g for g in [
                await llm_usage.timed("critic_ac_grounding", run_grounding_critic(llm, test_plan, single_ticket_data))
            ] if g]
            # Code-grounding recheck — for each just-added AC-critic warning,
            # look at the linked repo's source and downgrade the warning to
            # INFO when the behaviour under test is demonstrably implemented.
            # Runs immediately after the AC critic so fresh warnings can be
            # softened before the fix-scope critic keys off them.
            await llm_usage.timed("critic_code_grounding", run_code_grounding_critic(llm, test_plan, single_ticket_dev_info))
            # Fix-scope critic — catch reporter-drift cases that cite a real AC
            # but test behaviour the merged PR explicitly did NOT change.
            # Ordered after the grounding critic so already-badged cases skip
            # the second LLM call.
            critic_gaps += [g for g in [
                await llm_usage.timed("critic_fix_scope", run_fix_scope_critic(llm, test_plan, single_ticket_dev_info))
            ] if g]
            # Surface-mismatch critic — for tickets whose deliverable lives
            # OUTSIDE the running app (asset upload, config flip, doc edit),
            # badge cases whose steps target the app anyway. Skipped for
            # code_behavior / unknown / classifier-off (see should_run).
            critic_gaps += [g for g in [
                await llm_usage.timed("critic_surface_mismatch", run_surface_mismatch_critic(llm, test_plan, deliverable))
            ] if g]
        finally:
            # Awaited in a finally so a failure in the chain cannot leave the
            # regression pass running against a plan nobody will ship — an
            # orphaned task would carry on mutating `test_plan` and then log
            # its result into a request that already failed.
            critic_gaps += [g for g in [await regression_critic] if g]
        if critic_gaps:
            # The plan is still worth shipping — but a tester reading it must
            # know which safety nets were not in place when it was written.
            provenance.setdefault("critics_unavailable", []).extend(critic_gaps)
            logger.warning("critics unavailable for %s: %s",
                           request.ticket_key, "; ".join(critic_gaps))
        # Rule L, before the evidence checks: a UI case nothing in the app can
        # trigger is rewritten as unit coverage where a test asserts its
        # branch, and the rule C/D checks below then prove or revert that.
        await llm_usage.timed("reachability", _check_reachability(
            llm, test_plan, [request.development_info], provenance,
            repo_evidence=repo_evidence, exploration=exploration,
            protected_titles=passed_titles, label=request.ticket_key,
        ))
        # Rule P, after L (a case L converted to unit coverage is not a UI
        # case any more) and before route_out_of_uat, which moves a case no
        # surface can perform. A step the surface has no input for is
        # rewritten onto a surface that has one, or the case is split per
        # surface (src/app/surface_inputs.py).
        await llm_usage.timed("surface_inputs", _check_surface_inputs(
            llm, test_plan, [request.development_info], provenance,
            exploration=exploration, protected_titles=passed_titles, label=request.ticket_key,
        ))
        # Rule AQ, after P (it resolves the steps P disputed without a read
        # file) and before route_out_of_uat: every navigation step must take a
        # route the app offers, with its gating condition as test data, or the
        # case is rewritten to a reachable flow or leaves the checklist
        # (src/app/navigation_routes.py).
        await llm_usage.timed("navigation_routes", _check_navigation_routes(
            llm, test_plan, [request.development_info], provenance,
            exploration=exploration, protected_titles=passed_titles, label=request.ticket_key,
        ))
        # What the plan itself says a tester cannot grade — unreachable cases
        # (rule L), pre-existing behaviour (rule H), regression lines that cite
        # no changed code — leaves the numbered sections before the evidence
        # checks add build checks to it (src/app/case_disposition.py).
        # Rules U, Q, T, before route_out_of_uat: a graded case on untouched
        # code becomes a pre-existing note, and failure-path and "before this
        # change" claims are re-traced against the code (src/app/plan_recheck.py).
        await llm_usage.timed("recheck_before_routing", _recheck_before_routing(
            llm, test_plan, [request.development_info], provenance, index=source_index,
            repo_evidence=repo_evidence, exploration=exploration, label=request.ticket_key,
            protected_titles=passed_titles,
        ))
        out_of_uat = route_out_of_uat(
            test_plan, dev_infos=[request.development_info], exploration=exploration,
            protected_titles=passed_titles,
        )
        _record_out_of_uat(provenance, out_of_uat)
        # n38: outside the progress key; empty without the local authz targets file.
        if security_exploratory.attach(test_plan, [request.development_info]):
            provenance["security_exploratory"] = len(test_plan.security_exploratory)
        # Evidence rules B–F, after the critics and before the step check:
        # covered_by_unit_test claims are proven from the test code and CI or
        # reverted, and every case that needs a deployed environment gets a
        # deploy check first — before the step check counts steps.
        evidence = await llm_usage.timed("evidence_checks", run_evidence_checks(
            llm,
            test_plan,
            repo_evidence=repo_evidence,
            deploy_state=deploy_state,
            requirements=requirements,
            dev_info=request.development_info,
            when=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
            deployments=deployments,
            comments=request.comments,
        ))
        if evidence["critic_gap"]:
            provenance.setdefault("critics_unavailable", []).append(evidence["critic_gap"])
        if evidence["coverage_reverted"]:
            provenance["coverage_reverted"] = evidence["coverage_reverted"]
        if evidence["deploy_checks_added"]:
            provenance["deploy_checks_added"] = len(evidence["deploy_checks_added"])
        if evidence.get("build_targets"):
            provenance["build_targets"] = evidence["build_targets"]
        if evidence.get("platform_not_applicable"):
            provenance["platform_not_applicable"] = evidence["platform_not_applicable"]
        _record_deployment_targeting(provenance, evidence.get("deployment_targeting"))
        if evidence.get("lockfile_rechecked"):
            provenance["lockfile_rechecked"] = evidence["lockfile_rechecked"]
        if evidence.get("unit_test_gap_recheck"):
            # Rule AP findings join the plan's re-check report, listed one by one.
            provenance.setdefault("plan_recheck", {}).setdefault("findings", []).extend(
                evidence["unit_test_gap_recheck"])
        # A client's error handling is tested against empty and non-JSON
        # bodies too (src/app/error_variants.py). Adds a step, never a case.
        variants = require_error_body_variants(test_plan)
        if variants:
            provenance["error_body_variants_added"] = variants
        # Step check, after the critics and before quarantine: a step naming
        # a control, action or flag that only the ticket text backs is marked
        # where it stands and warned on, and a step-level one sets the
        # needs_manual_verification the model should have set — which is what
        # lets quarantine move a case whose expected result is a guess too
        # (SK-2579's "again using Connect"). See src/app/step_grounding.py.
        code_paths = readable_code_paths(
            single_ticket_dev_info, index=None if isinstance(source_index, str) else source_index,
            exploration=exploration)
        unbacked_steps = check_step_grounding(
            test_plan, code_paths, notes=note_texts(request.comments),
        )
        # Rule AV: a code-vs-ticket row must cite a file the generator read.
        _record_disagreements(provenance, check_code_ticket_disagreements(test_plan, code_paths))
        if unbacked_steps:
            provenance["unbacked_step_references"] = len(unbacked_steps)
            logger.info(
                "%d step reference(s) in %s name UI no code backs: %s",
                len(unbacked_steps), request.ticket_key,
                [w["missing_element"] for w in unbacked_steps],
            )
        # Scope rules G, H, J (src/app/scope_checks.py): marks, never moves,
        # so the section counts — the progress key — are untouched. Before
        # quarantine, so a case it moves to needs-spec keeps its marker.
        rewritten, platform_gap = await llm_usage.timed("critic_platform", run_platform_critic(
            llm, test_plan, [request.development_info]
        ))
        if rewritten:
            provenance["platform_rewritten"] = rewritten
        if platform_gap:
            provenance.setdefault("critics_unavailable", []).append(platform_gap)
        scope = run_scope_checks(test_plan, [request.development_info])
        _record_scope(provenance, scope, request.ticket_key)
        _record_ci_claims(provenance, flag_ci_claims(test_plan, repo_evidence))
        # Rules S, R, X, Y, Z: marks in place, before the grounding re-read so
        # a downgraded expected result counts in quarantine.
        # Rule AR: a setup block on a label, name, route, testID or enum value
        # is answered from the ticket's repos, never left blocked
        # (src/app/code_facts.py). Before rule AF's save-time check.
        await llm_usage.timed("code_facts", _resolve_code_facts(
            test_plan, [request.development_info], provenance, repo_evidence=repo_evidence,
            index=source_index, label=request.ticket_key,
        ))
        _recheck_before_save(test_plan, provenance, repo_evidence=repo_evidence, index=source_index,
                             label=request.ticket_key, deploy_context=evidence.get("deploy_context"),
                             ticket={"description": request.description, "comments": request.comments,
                                     "dev_infos": [request.development_info], "assignee": request.assignee})
        # Re-read every label, element, expected result and client token the
        # plan cites, after every pass that rewrites step text and before
        # quarantine, so a downgraded expected result counts there.
        await llm_usage.timed("grounding_reread", _verify_grounding(
            test_plan, source_index, [request.development_info], provenance, multi=False,
            facts=source_facts, repo_evidence=repo_evidence, exploration=exploration,
            label=request.ticket_key,
        ))
        # Quarantine last: the code-grounding critic un-badges cases whose
        # behaviour it found in the repo, and those rescues have to land
        # before we decide what is ungrounded.
        needs_spec_cases = quarantine_ungrounded_cases(
            test_plan,
            spec_is_source=spec_only is not None,
            protected_titles=passed_titles,
        )
        # Rule A, after quarantine so cases moved to needs-spec still count as
        # having used a note.
        notes = primary_notes(request.comments)
        evidence_notes = check_note_usage(
            test_plan,
            notes,
            (getattr(test_plan, "evidence_claims", None) or {}).get("note_disagreements"),
            comment_ids=[c.get("id") for c in (request.comments or []) if c.get("id")],
            extra_cases=needs_spec_cases,
        )
        if evidence_notes["unused"]:
            provenance["unused_testing_notes"] = [n["id"] for n in evidence_notes["unused"]]
            logger.warning("testing notes no case used on %s: %s", request.ticket_key,
                           provenance["unused_testing_notes"])
        # Audit the promise, after quarantining so both the cases that stayed
        # and the ones that moved are covered. This only marks a citation as
        # unconfirmed — it never changes expected_verified, because doing so
        # would re-trigger quarantining and move cases between sections, which
        # the progress key counts.
        unconfirmed = flag_unconfirmed_citations(test_plan)
        if unconfirmed:
            provenance["unconfirmed_citations"] = len(unconfirmed)
            logger.info(
                "%d case(s) claim a verified expected result with a citation "
                "that cannot be one", len(unconfirmed),
            )
        # Same shape as the citation audit: a case that defers its data to
        # someone else without naming a provisioning route is flagged where it
        # stands, never moved. Sending QA to hunt for a shape live data cannot
        # produce is the failure this catches (SK-2325).
        unactionable = flag_unactionable_data_asks(test_plan)
        if unactionable:
            provenance["unactionable_data_asks"] = len(unactionable)
            logger.info(
                "%d case(s) ask for test data without saying whether a real "
                "record can produce it", len(unactionable),
            )
        # Same report-only contract again: a security case that names two
        # principals reports one verdict for two independent controls, and
        # splitting it here would mean inventing the second case's expected
        # result. Flagged for the reviewer, never rewritten.
        collapsed_personas = audit_persona_split(test_plan)
        if collapsed_personas:
            provenance["collapsed_security_personas"] = collapsed_personas
            logger.warning(
                "%d security case(s) name more than one principal: %s",
                len(collapsed_personas),
                [c["case_id"] for c in collapsed_personas],
            )
        ac_coverage = compute_ac_coverage(test_plan, single_ticket_data)

        # Copy-only budget check, on the record. Only present when the model
        # was shown the COPY-ONLY TICKET RULE and agreed the diff was copy —
        # see src/app/copy_only.py for why nothing is cut here. An overrun is
        # reported, not corrected: the rule says to cut from the exclusion
        # list and never from rule 1, and a mechanical trim would cut whatever
        # sorted last, including the variant cases the rule protects.
        copy_only_audit = audit_plan_shape(test_plan)
        if copy_only_audit:
            provenance["copy_only"] = copy_only_audit
            if copy_only_audit["within_budget"] is False:
                logger.warning(
                    "copy-only budget exceeded for %s: %d manual cases against a "
                    "budget of %d (%d variants)",
                    request.ticket_key,
                    copy_only_audit["manual_cases"],
                    copy_only_audit["budget"],
                    copy_only_audit["variant_count"],
                )

        if provenance.get("regression_history", {}).get("offered"):
            # Which offered checks the plan kept, and which a later check moved
            # out (rule AO, the anchor check): history is a hint, not a pass.
            provenance["regression_history"]["reused"] = regression_history.count_reused(
                test_plan.regression_checklist)
            provenance["regression_history"]["reused_moved_out"] = regression_history.count_reused(
                out_of_uat.get("regression_low_confidence") or [])

        response = {
            "ticket_key": request.ticket_key,
            "happy_path": test_plan.happy_path,
            "edge_cases": test_plan.edge_cases,
            "regression_checklist": test_plan.regression_checklist,
            "integration_tests": test_plan.integration_tests or [],
            "security_negative_tests": (
                getattr(test_plan, "security_negative_tests", None) or []
            ),
            "needs_spec_cases": needs_spec_cases,
            # Plan shape v2 (docs/FEATURES.md): outside the checklist, the
            # case count and the progress key.
            **{k: out_of_uat[k] for k in OUT_OF_UAT_KEYS},
            # n38: outside the checklist and the progress key too.
            "security_exploratory": getattr(test_plan, "security_exploratory", None) or [],
            "plan_shape": PLAN_SHAPE,
            "ac_coverage": ac_coverage,
            "grounding_warnings": normalize_grounding_warnings(test_plan),
            "regression_grounding_notes": (
                test_plan.regression_grounding_notes or []
            ),
            "risks_and_gaps": test_plan.risks_and_gaps or [],
            # Rule AV: rendered as a table at the top; outside the progress key.
            "code_ticket_disagreements": getattr(test_plan, "code_ticket_disagreements", None) or [],
            # Evidence rules A–F: rendered at the top of the plan.
            "deployment_status": evidence["deployment_status"],
            "acceptance_gaps": evidence["acceptance_gaps"],
            "build_and_ci": evidence["build_and_ci"],
            # Rule Z: the build check once, and setup several cases share.
            "build_check": evidence.get("build_check"),
            "shared_preconditions": getattr(test_plan, "shared_preconditions", None) or [],
            # Rule AD: what sits in front of the service, per environment.
            "environment_topology": getattr(test_plan, "environment_topology", None) or [],
            "evidence_notes": evidence_notes,
            "uat_complexity": test_plan.uat_complexity,
            "how_to_see_it": test_plan.how_to_see_it,
            "source_provenance": provenance,
        }
        # Which happy-path cases the UAT screen recording covers, and where its
        # chapters fall. Built from the finished body, not test_plan.happy_path,
        # so its case ids are the body's own (validated against case_index). A
        # snapshot: readers rebuild it through walkthrough_from_plan_body.
        # Re-read the grounding PRs before save: one that merged while the
        # plan was generating (minutes) is refreshed now, and every blocker
        # naming a PR's merge state is checked against it (pr_state_recheck).
        # Rule AL, last of the re-checks: every pass above may have rewritten
        # text, so the finished body is what gets checked for tool-call markup.
        await llm_usage.timed("tool_markup_recheck", _recheck_tool_markup(llm, response, provenance))
        await llm_usage.timed("pr_state_recheck", _recheck_pr_states_before_save(response))
        response["video_walkthrough"] = walkthrough_from_plan_body(response)
        if spec_only is not None:
            response["source_notice"] = provenance["spec_only"]
        # What this regeneration does to recorded QA progress, from the final
        # body — the one the key is computed from. Saved with the plan and
        # returned, so the mapping is in front of whoever posts it.
        if previous is not None:
            response["progress_remap"] = plan_revision.build_progress_remap(
                ticket_keys=[request.ticket_key],
                old_plan_id=previous["plan_id"],
                old_body=previous["body"],
                new_body=response,
                checked_ids=previous["checked_ids"],
            )
            _log_remap(request.ticket_key, response["progress_remap"])
        elif previous_gap:
            provenance["previous_plan_unavailable"] = previous_gap

        saved = await run_tracker.complete_with_plan(
            run_ctx,
            plan_body=json.dumps(response),
            plan_format=PlanFormat.json,
            cases=flatten_cases_for_persistence(test_plan),
        )
        if saved:
            response["plan_id"] = saved["plan_id"]
            response["version"] = saved["version"]
        else:
            # The plan is good and is being returned, but nothing recorded it,
            # so it has no id and no progress key. Say so instead of returning a
            # response indistinguishable from a persisted one — an untracked
            # plan that gets posted to Jira is only recoverable by adopting it
            # back out of its own comment (``plan_adoption``).
            response["not_persisted"] = True
            response["persistence_error"] = run_ctx.failure
        return response

    except Exception as e:
        await run_tracker.fail(run_ctx, error_code=_error_code(e), stages=llm_usage.stage_summary())
        raise


async def _recheck_tool_markup(llm, response: dict, provenance: dict) -> None:
    """Rule AL (src/app/tool_markup.py): no tool-call markup is saved in a
    plan field; a field that was nothing but markup is re-asked for."""
    from ..llm_client import SUBMIT_TEST_PLAN_TOOL
    from ..tool_markup import recheck_tool_markup

    report = provenance.setdefault("plan_recheck", {})
    await recheck_tool_markup(llm, response, report, schema=_body_schema(SUBMIT_TEST_PLAN_TOOL))
    report.update(summarize_recheck(report))


def _body_schema(tool: dict) -> dict:
    """The generator's schema as it applies to the saved body: extended to
    keys holding the same shapes under other names (cases moved to
    needs-spec), without the keys the body rebuilds in its own shape
    (``deployment_status`` is evidence_checks' banner, ``copy_only`` lives in
    provenance)."""
    schema = tool["input_schema"]
    props = {k: v for k, v in (schema.get("properties") or {}).items()
             if k not in ("deployment_status", "copy_only")}
    props.setdefault("needs_spec_cases", props["edge_cases"])
    return {**schema, "properties": props}


async def _recheck_pr_states_before_save(response: dict) -> None:
    """The save-time PR state re-check. Never raises: a plan is still saved."""
    from src.app.pr_state_recheck import PHASE_SAVE, recheck_pr_states

    if not settings.pr_state_recheck_before_save:
        return
    try:
        report = await recheck_pr_states(response, phase=PHASE_SAVE)
    except Exception:
        logger.exception("PR state re-check before save failed")
        return
    if report["refuse"]:
        # Grounding moved during generation. The plan is saved (it is what was
        # generated), with the reason on it; posting it will be refused.
        response["pr_state_refresh"] = {**report, "modified": None}
        logger.warning("grounding moved while generating: %s", report["refuse"])


def _ticket_bases(repo_evidence) -> dict[str, dict]:
    """Rule T: repo -> {"sha", "pr"}, the merge base of the ticket's first PR."""
    return {e["repo"]: e["ticket_base"] for e in repo_evidence or []
            if isinstance(e, dict) and e.get("repo") and e.get("ticket_base")}


async def _recheck_before_routing(llm, test_plan, dev_infos: list, provenance: dict, *, index,
                                  repo_evidence, exploration, label: str,
                                  protected_titles: frozenset[str] = frozenset()) -> None:
    """Rules U, Q, T (src/app/plan_recheck.py), before route_out_of_uat moves cases."""
    from ..github_client import GitHubClient
    report = provenance.setdefault("plan_recheck", {})
    gaps = await recheck_before_routing(
        llm, GitHubClient(), test_plan, dev_infos, report, index=index, exploration=exploration,
        bases=_ticket_bases(repo_evidence), protected_titles=protected_titles,
    )
    for g in gaps:
        provenance.setdefault("critics_unavailable", []).append(g)


async def _resolve_code_facts(test_plan, dev_infos: list, provenance: dict, *, repo_evidence, index,
                              label: str) -> None:
    """Rule AR (src/app/code_facts.py): release setup blocks the repos answer."""
    from ..code_facts import resolve_code_fact_blocks, ticket_repos
    from ..github_client import GitHubClient

    idx = None if isinstance(index, str) else index
    report = provenance.setdefault("plan_recheck", {})
    try:
        summary = await resolve_code_fact_blocks(
            test_plan, report, repos=ticket_repos(dev_infos, repo_evidence, idx), github=GitHubClient(), index=idx)
    except Exception as e:  # the save-time guard (rule AF) still releases the blocks, marked unverified
        logger.warning("rule AR code-fact search failed for %s: %s", label, e, exc_info=True)
        provenance.setdefault("critics_unavailable", []).append(
            f"the repo search for labels behind setup blocks (rule AR) could not run ({type(e).__name__})")
        return
    if summary.get("released"):
        provenance["code_facts"] = {**summary, "ids_are": "raw body positions before quarantine"}
        logger.info("rule AR for %s: %d setup block(s) on code facts released (%d found, %d unverified)",
                    label, len(summary["released"]), summary["found"], summary["unverified"])


def _recheck_before_save(test_plan, provenance: dict, *, repo_evidence, index, label: str,
                         deploy_context: dict | None = None, ticket: dict | None = None) -> None:
    """Rules AT, S, R, X, Y, Z … (src/app/plan_recheck.py), before the grounding re-read."""
    report = provenance.setdefault("plan_recheck", {})
    recheck_before_save(test_plan, report, repo_evidence=repo_evidence,
                        index=None if isinstance(index, str) else index, deploy_context=deploy_context,
                        ticket=ticket)
    counts = summarize_recheck(report)
    report.update(counts)
    logger.info("plan re-check for %s: %d downgraded/marked, %d moved, %d fixed",
                label, counts["downgraded"], counts["moved"], counts["fixed"])


async def _check_reachability(llm, test_plan, dev_infos: list, provenance: dict, *,
                              repo_evidence, exploration, label: str,
                              protected_titles: frozenset[str] = frozenset()) -> None:
    from ..github_client import GitHubClient
    changes, gap = await run_reachability_critic(
        llm, GitHubClient(), test_plan, dev_infos, repo_evidence=repo_evidence,
        exploration=exploration, protected_titles=protected_titles,
    )
    if gap:
        provenance.setdefault("critics_unavailable", []).append(gap)
    if any(changes.get(k) for k in ("converted", "marked", "confirmed", "unsure")):
        # Every verdict, not only the changes: a case the critic called
        # reachable is the trail when that case later fails in UAT.
        provenance["reachability"] = {k: changes[k] for k in ("converted", "marked", "confirmed", "unsure")
                                      if changes.get(k)}
        # Raw positions in each section's body array at the time the critic
        # ran, NOT the case ids the UI prints (those skip unit-covered cases).
        provenance["reachability"]["ids_are"] = "raw body positions before quarantine"
    if changes.get("usage"):
        logger.info("reachability critic for %s: %s", label, summarize_reachability(changes))


async def _check_surface_inputs(llm, test_plan, dev_infos: list, provenance: dict, *,
                                exploration, label: str,
                                protected_titles: frozenset[str] = frozenset()) -> None:
    from ..github_client import GitHubClient
    changes, gap = await run_surface_input_critic(
        llm, GitHubClient(), test_plan, dev_infos, exploration=exploration,
        protected_titles=protected_titles,
    )
    if gap:
        provenance.setdefault("critics_unavailable", []).append(gap)
    keys = ("performable", "rewritten", "split", "routed_out", "marked", "unchecked", "reasons")
    if any(changes.get(k) for k in keys):
        # Every verdict, including "performable": the trail when a step later
        # turns out not to be possible in UAT.
        provenance["surface_inputs"] = {k: changes[k] for k in keys if changes.get(k)}
        provenance["surface_inputs"]["ids_are"] = "raw body positions before quarantine and before splits"
    if changes.get("usage"):
        logger.info("surface input critic for %s: %s", label, summarize_surface_inputs(changes))


async def _check_navigation_routes(llm, test_plan, dev_infos: list, provenance: dict, *,
                                   exploration, label: str,
                                   protected_titles: frozenset[str] = frozenset()) -> None:
    from ..github_client import GitHubClient
    changes, gap = await run_navigation_route_critic(
        llm, GitHubClient(), test_plan, dev_infos, exploration=exploration,
        protected_titles=protected_titles,
    )
    if gap:
        provenance.setdefault("critics_unavailable", []).append(gap)
    keys = ("confirmed", "preconditioned", "alternate_entry", "rewritten", "routed_out", "marked", "unverified")
    if any(changes.get(k) for k in keys):
        provenance["navigation_routes"] = {k: changes[k] for k in keys if changes.get(k)}
        provenance["navigation_routes"]["ids_are"] = "raw body positions before quarantine"
    if changes.get("findings"):
        # Listed one by one in the plan's "Grounding re-read" line with the other rules.
        provenance.setdefault("plan_recheck", {}).setdefault("findings", []).extend(changes["findings"])
    if changes.get("usage"):
        logger.info("navigation route critic for %s: %s", label, summarize_navigation_routes(changes))


def _record_out_of_uat(provenance: dict, out_of_uat: dict) -> None:
    if out_of_uat.get("moved"):
        provenance["moved_out_of_uat"] = {
            "ids": out_of_uat["moved"],
            "ids_are": "raw body positions before quarantine",
            **{k: len(out_of_uat[k]) for k in OUT_OF_UAT_KEYS if out_of_uat[k]},
        }


def _record_deployments(provenance: dict, deployments: dict) -> None:
    """What the deployments repos told us, by file, so a plan can show its source."""
    found = {
        "deployments_repos": deployments.get("deployments_repos") or [],
        "deploy_sources": deployments.get("deploy_sources") or {},
        "pipelines": {r: [p["source"] for p in ps] for r, ps in (deployments.get("pipelines") or {}).items()},
    }
    if any(found.values()) or deployments.get("errors"):
        provenance["deployments_discovered"] = {**found, "errors": deployments.get("errors") or []}


def _record_deployment_targeting(provenance: dict, targeting: dict | None) -> None:
    """Rule AJ: deployment roles, and log / build-check lines it marked.

    Its downgrades also go into ``plan_recheck`` findings, so the plan's
    "Grounding re-read" line lists them with the other rules.
    """
    if not targeting:
        return
    provenance["deployment_targeting"] = targeting
    report = provenance.setdefault("plan_recheck", {})
    for f in targeting.get("log_steps") or []:
        if f.get("action") == "marked":
            report.setdefault("findings", []).append({
                "section": f["section"], "title": f["title"], "rule": "AJ", "action": "marked",
                "reason": f"step {f['step']}: {f['reason']}"})
    for d in (targeting.get("build_check") or {}).get("downgraded") or []:
        report.setdefault("findings", []).append({
            "section": d["where"].split(":")[0].split(" ")[0], "title": d.get("title") or "Build check",
            "rule": "AJ", "action": "downgraded", "reason": d["reason"]})


def _record_disagreements(provenance: dict, dropped: list[dict]) -> None:
    """Rule AV: rows removed before save, and why.

    A row whose code source was not read also joins the ``plan_recheck``
    findings, so the plan's "Grounding re-read" line says a row was removed.
    """
    if not dropped:
        return
    provenance["code_ticket_disagreements_dropped"] = dropped
    report = provenance.setdefault("plan_recheck", {})
    for d in dropped:
        if d.get("reason") == "source_not_read":
            report.setdefault("findings", []).append({
                "section": "code_ticket_disagreements", "title": d.get("jira_says") or "Disagreement row",
                "rule": "AV", "action": "removed",
                "reason": f"cites {d.get('code_source')}, a file the generator did not read"})


def _record_ci_claims(provenance: dict, flagged: list[dict]) -> None:
    if flagged:
        provenance["ci_claims_flagged"] = flagged


def _record_scope(provenance: dict, scope: dict, label: str) -> None:
    if scope["pre_existing_labelled"]:
        provenance["pre_existing_labelled"] = scope["pre_existing_labelled"]
    for key in ("platform_unscoped", "out_of_scope_suspects"):
        if scope[key]:
            provenance[key] = scope[key]
            logger.info("%s: %d case(s) for %s: %s", key, len(scope[key]), label,
                        [f["location"] for f in scope[key]])


def _log_remap(ticket_key: str, remap: dict) -> None:
    if remap["misattached"]:
        logger.warning(
            "regenerating %s kept key %s but %d recorded mark(s) now name a "
            "different case: %s", ticket_key, remap["new_key"],
            len(remap["misattached"]), [m["id"] for m in remap["misattached"]],
        )
    elif remap["key_changed"] and remap["checked"]:
        logger.warning(
            "regenerating %s moved progress %s -> %s; %d recorded mark(s) need "
            "carrying over", ticket_key, remap["old_key"], remap["new_key"],
            len(remap["checked"]),
        )


async def generate_multi(
    tickets: list[TicketInput], *, llm=None, trigger: str | None = None
) -> dict:
    """Generate a unified plan across several related tickets.

    Two modes:

    * **single_repo** — all tickets touch the same repository (or carry no
      development info). One unified plan keyed off shared files.
    * **cross_project** — tickets span repositories. The seam extractor
      finds verified producer/consumer pairs across repos and feeds them
      into the prompt so the model writes integration tests against the
      seams rather than per-side behaviour.
    """
    llm_usage.begin()
    for ticket in tickets:
        if ticket.issue_type in NON_TESTABLE_ISSUE_TYPES:
            raise NonTestableIssueError(ticket.issue_type, ticket.ticket_key)

    # Same state filter the single-ticket path applies, per ticket, before
    # anything downstream reads development_info.
    per_ticket_provenance: list[tuple[str, dict]] = []
    filtered_tickets: list[TicketInput] = []
    for ticket in tickets:
        filtered_dev_info, prov = filter_development_info(ticket.development_info)
        filtered_dev_info, prov = await _scope_sources_to_ticket(
            filtered_dev_info, prov, ticket.ticket_key)
        per_ticket_provenance.append((ticket.ticket_key, prov))
        filtered_tickets.append(
            ticket.model_copy(update={"development_info": filtered_dev_info})
        )
    tickets = filtered_tickets
    provenance = merge_provenance(per_ticket_provenance)

    aggregated_flags = {
        "had_pr_diff": False,
        "had_figma": False,
        "figma_linked": False,
        "figma_missing_reason": None,
        "had_parent": False,
        "linked_ticket_count": 0,
        "pr_count": 0,
        "comment_count": 0,
    }
    for t in tickets:
        flags = derive_context_flags(t)
        aggregated_flags["had_pr_diff"] = (
            aggregated_flags["had_pr_diff"] or flags["had_pr_diff"]
        )
        aggregated_flags["had_figma"] = aggregated_flags["had_figma"] or flags["had_figma"]
        aggregated_flags["figma_linked"] = (
            aggregated_flags["figma_linked"] or flags["figma_linked"]
        )
        # First ticket whose linked design is missing names the reason.
        aggregated_flags["figma_missing_reason"] = (
            aggregated_flags["figma_missing_reason"] or flags["figma_missing_reason"]
        )
        aggregated_flags["had_parent"] = (
            aggregated_flags["had_parent"] or flags["had_parent"]
        )
        aggregated_flags["linked_ticket_count"] += flags["linked_ticket_count"]
        aggregated_flags["pr_count"] += flags["pr_count"]
        aggregated_flags["comment_count"] += flags["comment_count"]

    # Decide the host now, while the ticket payloads are in hand, and record it
    # on the run. Post time only reads it back: the branch counts behind the
    # choice keep growing, so recomputing later would eventually move the plan
    # to a different ticket and leave the copy on the old one behind.
    # Computed from the state-filtered tickets so it counts the same branches
    # the plan is actually grounded in.
    batch_host_key = (
        choose_batch_host_for_tickets(tickets) if len(tickets) > 1 else None
    )

    run_ctx = await run_tracker.start_run(
        run_type=RunType.test_plan,
        ticket_keys=[t.ticket_key for t in tickets],
        model=settings.llm_model,
        llm_provider=settings.llm_provider,
        source_provenance=provenance,
        batch_host_key=batch_host_key,
        trigger=trigger,
        **aggregated_flags,
    )

    # Nothing in the batch is grounded in code that exists. A unified plan
    # across several unimplemented tickets is the same speculation as a
    # single-ticket one, multiplied.
    if settings.require_source_grounding and not has_grounding_source(provenance):
        unknown = [t.ticket_key for t in tickets if t.dev_status_unavailable]
        if unknown:
            # One unchecked ticket is enough: the batch can't be called
            # unimplemented when we never found out about part of it.
            provenance["dev_status_unavailable"] = True
            logger.warning(
                "source lookup unavailable for %s; refusing to report the batch "
                "as having no implementation",
                unknown,
            )
            await run_tracker.fail(run_ctx, error_code="dev_status_unavailable")
            raise SourceLookupUnavailableError(", ".join(unknown))
        logger.info(
            "no_source: none of %s has a merged or open PR; "
            "returning a no-implementation result instead of a plan",
            [t.ticket_key for t in tickets],
        )
        await run_tracker.skip(run_ctx, reason="no_source")
        result = no_source_result(tickets[0].ticket_key, provenance)
        result["ticket_keys"] = [t.ticket_key for t in tickets]
        return result

    try:
        # Images are pooled across tickets and capped in total, not per
        # ticket — three from the first ticket means none from the rest.
        all_images: list | None = None
        jira = JiraClient()
        for ticket in tickets:
            if ticket.image_urls and (
                all_images is None or len(all_images) < MAX_PROMPT_IMAGES
            ):
                for url in ticket.image_urls:
                    if all_images is not None and len(all_images) >= MAX_PROMPT_IMAGES:
                        break
                    image_data = await jira.download_image_as_base64(url)
                    if image_data:
                        if all_images is None:
                            all_images = []
                        all_images.append(image_data)

        tickets_data = [
            {
                "ticket_key": t.ticket_key,
                "summary": t.summary,
                "description": t.description,
                "issue_type": t.issue_type,
                "testing_context": t.testing_context,
                "development_info": t.development_info,
                "comments": t.comments,
                "parent_info": t.parent_info,
                "child_info": t.child_info,
                "linked_info": t.linked_info,
                # Carried through so _build_multi_ticket_prompt can render the
                # bounce-back section. Omitting this key was why multi-ticket
                # plans never covered prior QA/UAT failure modes.
                "bounce_history": t.bounce_history,
                "assignee": t.assignee,
                "acceptance_criteria": extract_acceptance_criteria(t.description),
            }
            for t in tickets
        ]

        # Evidence rules B–F for the batch: requirements per ticket (ids
        # prefixed with the ticket key), and deployment and repo evidence read
        # once over every ticket's PRs.
        batch_requirements: list[dict] = []
        for t in tickets_data:
            for r in extract_requirements(t.get("description"), t["acceptance_criteria"]):
                batch_requirements.append({**r, "id": f"{t['ticket_key']}-{r['id']}",
                                           "source": f"{t['ticket_key']} {r['source']}"})
        batch_prs = [pr for t in tickets_data
                     for pr in ((t.get("development_info") or {}).get("pull_requests") or [])
                     if isinstance(pr, dict)]
        batch_dev_info = {"pull_requests": batch_prs}
        batch_mentioned = " ".join(
            [t.get("description") or "" for t in tickets_data]
            + [f.get("patch") or "" for pr in batch_prs for f in (pr.get("files_changed") or [])
               if isinstance(f, dict)]
        )
        (batch_deployments, batch_deploy_state, batch_repo_evidence), batch_index = await asyncio.gather(
            llm_usage.timed("build_evidence", _read_build_evidence(batch_dev_info, batch_mentioned,
                                 {id(pr): [t["ticket_key"]] for t in tickets_data
                                  for pr in ((t.get("development_info") or {}).get("pull_requests") or [])
                                  if isinstance(pr, dict)})),
            llm_usage.timed("read_sources", _read_sources(batch_dev_info)))
        _record_deployments(provenance, batch_deployments)
        batch_gaps: list[str] = []
        batch_facts = _attach_source_facts({}, batch_index, provenance, batch_gaps)
        if batch_gaps:
            provenance.setdefault("context_gaps", []).extend(batch_gaps)
        for t in tickets_data:
            dev = dict(t.get("development_info") or {})
            if batch_facts is not None:
                dev["source_facts"] = batch_facts
            dev["deploy_state"] = batch_deploy_state
            dev["repo_evidence"] = batch_repo_evidence
            dev["requirements"] = [r for r in batch_requirements
                                   if r["id"].startswith(t["ticket_key"] + "-")]
            t["development_info"] = dev
        if batch_deploy_state:
            provenance["deploy_state"] = [
                {k: e.get(k) for k in ("env", "repo", "tag", "error", "role", "hosts", "service", "ships")} for e in batch_deploy_state
            ]

        mode = classify_multi_ticket_mode(tickets_data)
        cross_project_payload: dict | None = None
        if mode == "cross_project":
            catalog = build_seam_catalog(tickets_data)
            if not catalog.is_empty:
                cross_project_payload = catalog.to_dict()

        llm = llm or get_llm_client()

        # Pre-plan classifier — one call per ticket in parallel. Each ticket's
        # non-code deliverable hint is attached into its own testing_context so
        # the multi prompt anchors that ticket's block without leaking hints
        # across sibling tickets in the batch. The aggregated deliverable is
        # then handed to the surface critic after generation (skipped when the
        # batch contains any code_behavior ticket — see
        # aggregate_deliverables_for_critique for why).
        classifier_results = await llm_usage.timed("classify_deliverable", asyncio.gather(
            *[
                classify_deliverable(
                    llm,
                    ticket_key=t["ticket_key"],
                    summary=t.get("summary") or "",
                    description=t.get("description") or "",
                    issue_type=t.get("issue_type"),
                    development_info=t.get("development_info"),
                )
                for t in tickets_data
            ],
            return_exceptions=False,
        ))
        per_ticket_deliverables: list[tuple[str, object]] = []
        for t, d in zip(tickets_data, classifier_results):
            per_ticket_deliverables.append((t["ticket_key"], d))
            if d is not None and getattr(d, "artifact_type", "unknown") != "unknown":
                tc = dict(t.get("testing_context") or {})
                tc["deliverable_hint"] = format_deliverable_hint(d)
                t["testing_context"] = tc
        aggregated_deliverable = aggregate_deliverables_for_critique(
            per_ticket_deliverables
        )

        test_plan = await llm_usage.timed("generate", llm.generate_multi_ticket_test_plan(
            tickets=tickets_data,
            images=all_images,
            cross_project=cross_project_payload,
        ))
        # See generate_single.
        if settings.compound_ac_split_enabled:
            split = await llm_usage.timed("compound_ac_split", split_collapsed_cases(
                llm, test_plan, tickets_data, summary="batch plan",
            ))
            if split:
                provenance["compound_ac_split"] = split
            if split.get("split_error"):
                provenance.setdefault("critics_unavailable", []).append(
                    "cases that perform several actions of one acceptance criterion "
                    f"could not be split ({split['split_error']})"
                )
        # Rule AU; see generate_single.
        await llm_usage.timed("second_review", run_second_review(
            llm, test_plan, provenance, label="batch plan"))

        multi_ticket_dev_info = [
            {
                "ticket_key": t.get("ticket_key"),
                "development_info": t.get("development_info"),
            }
            for t in tickets_data
        ]
        # Critics run in the same shape as the single-ticket path; see
        # generate_single for what each one catches, and for why the
        # regression pass overlaps the chain instead of following it.
        regression_critic = asyncio.create_task(
            llm_usage.timed("critic_regression", run_regression_grounding_critic(llm, test_plan, multi_ticket_dev_info))
        )
        multi_critic_gaps: list[str] = []
        try:
            multi_critic_gaps += [g for g in [
                await llm_usage.timed("critic_ac_grounding", run_grounding_critic(llm, test_plan, tickets_data))
            ] if g]
            await llm_usage.timed("critic_code_grounding", run_code_grounding_critic(llm, test_plan, multi_ticket_dev_info))
            multi_critic_gaps += [g for g in [
                await llm_usage.timed("critic_fix_scope", run_fix_scope_critic(llm, test_plan, multi_ticket_dev_info))
            ] if g]
            # Surface-mismatch critic — runs against the aggregated
            # deliverable. Skipped for pure-code batches or when the batch
            # mixes code with non-code work (see
            # aggregate_deliverables_for_critique). This matches the
            # single-ticket path so the two behave symmetrically.
            multi_critic_gaps += [g for g in [
                await llm_usage.timed("critic_surface_mismatch", run_surface_mismatch_critic(
                    llm, test_plan, aggregated_deliverable
                ))
            ] if g]
        finally:
            multi_critic_gaps += [g for g in [await regression_critic] if g]
        if multi_critic_gaps:
            provenance.setdefault("critics_unavailable", []).extend(multi_critic_gaps)
            logger.warning("critics unavailable: %s", "; ".join(multi_critic_gaps))
        # Rule L; see generate_single.
        await llm_usage.timed("reachability", _check_reachability(
            llm, test_plan, [d.get("development_info") for d in multi_ticket_dev_info], provenance,
            repo_evidence=batch_repo_evidence, exploration=None, label="batch",
        ))
        # Rule P; see generate_single.
        await llm_usage.timed("surface_inputs", _check_surface_inputs(
            llm, test_plan, [d.get("development_info") for d in multi_ticket_dev_info], provenance,
            exploration=None, label="batch",
        ))
        # Rule AQ; see generate_single.
        await llm_usage.timed("navigation_routes", _check_navigation_routes(
            llm, test_plan, [d.get("development_info") for d in multi_ticket_dev_info], provenance,
            exploration=None, label="batch",
        ))
        # Rules U, Q, T; see generate_single.
        await llm_usage.timed("recheck_before_routing", _recheck_before_routing(
            llm, test_plan, [d.get("development_info") for d in multi_ticket_dev_info], provenance,
            index=batch_index, repo_evidence=batch_repo_evidence, exploration=None, label="batch",
        ))
        # See generate_single.
        out_of_uat = route_out_of_uat(
            test_plan, dev_infos=[d.get("development_info") for d in multi_ticket_dev_info],
        )
        _record_out_of_uat(provenance, out_of_uat)
        if security_exploratory.attach(test_plan, [d.get("development_info") for d in multi_ticket_dev_info]):
            provenance["security_exploratory"] = len(test_plan.security_exploratory)
        # Evidence rules B–F; see generate_single.
        evidence = await llm_usage.timed("evidence_checks", run_evidence_checks(
            llm,
            test_plan,
            repo_evidence=batch_repo_evidence,
            deploy_state=batch_deploy_state,
            requirements=batch_requirements,
            dev_info=batch_dev_info,
            when=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
            deployments=batch_deployments,
            comments=[c for t in tickets_data for c in (t.get("comments") or [])],
        ))
        if evidence["critic_gap"]:
            provenance.setdefault("critics_unavailable", []).append(evidence["critic_gap"])
        if evidence["coverage_reverted"]:
            provenance["coverage_reverted"] = evidence["coverage_reverted"]
        if evidence["deploy_checks_added"]:
            provenance["deploy_checks_added"] = len(evidence["deploy_checks_added"])
        if evidence.get("build_targets"):
            provenance["build_targets"] = evidence["build_targets"]
        if evidence.get("platform_not_applicable"):
            provenance["platform_not_applicable"] = evidence["platform_not_applicable"]
        _record_deployment_targeting(provenance, evidence.get("deployment_targeting"))
        if evidence.get("lockfile_rechecked"):
            provenance["lockfile_rechecked"] = evidence["lockfile_rechecked"]
        if evidence.get("unit_test_gap_recheck"):
            # Rule AP findings join the plan's re-check report, listed one by one.
            provenance.setdefault("plan_recheck", {}).setdefault("findings", []).extend(
                evidence["unit_test_gap_recheck"])
        # A client's error handling is tested against empty and non-JSON
        # bodies too (src/app/error_variants.py). Adds a step, never a case.
        variants = require_error_body_variants(test_plan)
        if variants:
            provenance["error_body_variants_added"] = variants
        # Step check before quarantine; see generate_single.
        code_paths = readable_code_paths(
            multi_ticket_dev_info, index=None if isinstance(batch_index, str) else batch_index)
        unbacked_steps = check_step_grounding(
            test_plan, code_paths,
            notes=note_texts([c for t in tickets_data for c in (t.get("comments") or [])]),
        )
        _record_disagreements(provenance, check_code_ticket_disagreements(test_plan, code_paths))
        if unbacked_steps:
            provenance["unbacked_step_references"] = len(unbacked_steps)
            logger.info(
                "%d step reference(s) name UI no code backs: %s",
                len(unbacked_steps),
                [w["missing_element"] for w in unbacked_steps],
            )
        batch_dev_infos = [d.get("development_info") for d in multi_ticket_dev_info]
        rewritten, platform_gap = await llm_usage.timed("critic_platform", run_platform_critic(llm, test_plan, batch_dev_infos))
        if rewritten:
            provenance["platform_rewritten"] = rewritten
        if platform_gap:
            provenance.setdefault("critics_unavailable", []).append(platform_gap)
        scope = run_scope_checks(test_plan, batch_dev_infos)
        _record_scope(provenance, scope, "batch")
        _record_ci_claims(provenance, flag_ci_claims(test_plan, batch_repo_evidence))
        # Rule AR; see generate_single.
        await llm_usage.timed("code_facts", _resolve_code_facts(
            test_plan, batch_dev_infos, provenance, repo_evidence=batch_repo_evidence,
            index=batch_index, label="batch",
        ))
        _recheck_before_save(test_plan, provenance, repo_evidence=batch_repo_evidence, index=batch_index,
                             label="batch", deploy_context=evidence.get("deploy_context"),
                             ticket={"description": "\n\n".join(t.get("description") or "" for t in tickets_data),
                                     "comments": [c for t in tickets_data for c in (t.get("comments") or [])],
                                     "dev_infos": batch_dev_infos,
                                     "assignee": next((t.get("assignee") for t in tickets_data
                                                       if t.get("assignee")), None)})
        await llm_usage.timed("grounding_reread", _verify_grounding(
            test_plan, batch_index, [batch_dev_info], provenance, multi=True,
            facts=batch_facts, repo_evidence=batch_repo_evidence, exploration=None, label="batch",
        ))
        # See generate_single: quarantining runs after every critic so the
        # code-grounding recheck's rescues are respected.
        needs_spec_cases = quarantine_ungrounded_cases(test_plan)
        batch_comments = [c for t in tickets_data for c in (t.get("comments") or [])]
        evidence_notes = check_note_usage(
            test_plan,
            primary_notes(batch_comments),
            (getattr(test_plan, "evidence_claims", None) or {}).get("note_disagreements"),
            comment_ids=[c.get("id") for c in batch_comments if c.get("id")],
            extra_cases=needs_spec_cases,
        )
        if evidence_notes["unused"]:
            provenance["unused_testing_notes"] = [n["id"] for n in evidence_notes["unused"]]
        # Audit the promise, after quarantining so both the cases that stayed
        # and the ones that moved are covered. This only marks a citation as
        # unconfirmed — it never changes expected_verified, because doing so
        # would re-trigger quarantining and move cases between sections, which
        # the progress key counts.
        unconfirmed = flag_unconfirmed_citations(test_plan)
        if unconfirmed:
            provenance["unconfirmed_citations"] = len(unconfirmed)
            logger.info(
                "%d case(s) claim a verified expected result with a citation "
                "that cannot be one", len(unconfirmed),
            )
        # Same shape as the citation audit: a case that defers its data to
        # someone else without naming a provisioning route is flagged where it
        # stands, never moved. Sending QA to hunt for a shape live data cannot
        # produce is the failure this catches (SK-2325).
        unactionable = flag_unactionable_data_asks(test_plan)
        if unactionable:
            provenance["unactionable_data_asks"] = len(unactionable)
            logger.info(
                "%d case(s) ask for test data without saying whether a real "
                "record can produce it", len(unactionable),
            )
        # Same report-only contract again: a security case that names two
        # principals reports one verdict for two independent controls, and
        # splitting it here would mean inventing the second case's expected
        # result. Flagged for the reviewer, never rewritten.
        collapsed_personas = audit_persona_split(test_plan)
        if collapsed_personas:
            provenance["collapsed_security_personas"] = collapsed_personas
            logger.warning(
                "%d security case(s) name more than one principal: %s",
                len(collapsed_personas),
                [c["case_id"] for c in collapsed_personas],
            )
        ac_coverage = compute_ac_coverage(test_plan, tickets_data)
        valid_ac_ids = {
            f"{t['ticket_key']}-AC{i}"
            for t in tickets_data
            for i in range(1, len(t.get("acceptance_criteria") or []) + 1)
        }
        grounding_warnings = normalize_grounding_warnings(test_plan, valid_ac_ids)

        response = {
            "ticket_keys": [t.ticket_key for t in tickets],
            "happy_path": test_plan.happy_path,
            "edge_cases": test_plan.edge_cases,
            "regression_checklist": test_plan.regression_checklist,
            "integration_tests": test_plan.integration_tests or [],
            "security_negative_tests": (
                getattr(test_plan, "security_negative_tests", None) or []
            ),
            "needs_spec_cases": needs_spec_cases,
            # Plan shape v2 (docs/FEATURES.md): outside the checklist, the
            # case count and the progress key.
            **{k: out_of_uat[k] for k in OUT_OF_UAT_KEYS},
            # n38: outside the checklist and the progress key too.
            "security_exploratory": getattr(test_plan, "security_exploratory", None) or [],
            "plan_shape": PLAN_SHAPE,
            "ac_coverage": ac_coverage,
            "superseded_acs": ac_coverage.get("superseded_acs", []),
            "grounding_warnings": grounding_warnings,
            "regression_grounding_notes": (
                test_plan.regression_grounding_notes or []
            ),
            "risks_and_gaps": test_plan.risks_and_gaps or [],
            # Rule AV: rendered as a table at the top; outside the progress key.
            "code_ticket_disagreements": getattr(test_plan, "code_ticket_disagreements", None) or [],
            "deployment_status": evidence["deployment_status"],
            "acceptance_gaps": evidence["acceptance_gaps"],
            "build_and_ci": evidence["build_and_ci"],
            # Rule Z: the build check once, and setup several cases share.
            "build_check": evidence.get("build_check"),
            "shared_preconditions": getattr(test_plan, "shared_preconditions", None) or [],
            # Rule AD: what sits in front of the service, per environment.
            "environment_topology": getattr(test_plan, "environment_topology", None) or [],
            "evidence_notes": evidence_notes,
            "uat_complexity": test_plan.uat_complexity,
            "how_to_see_it": test_plan.how_to_see_it,
            "source_provenance": provenance,
            # Which ticket will carry the plan comment. Sent so the browser can
            # say where it is going before anyone posts, rather than the tester
            # finding out from the result.
            "batch_host_key": batch_host_key,
        }
        # Which happy-path cases the UAT screen recording covers, and where its
        # chapters fall. Built from the finished body, not test_plan.happy_path,
        # so its case ids are the body's own (validated against case_index). A
        # snapshot: readers rebuild it through walkthrough_from_plan_body.
        # Re-read the grounding PRs before save: one that merged while the
        # plan was generating (minutes) is refreshed now, and every blocker
        # naming a PR's merge state is checked against it (pr_state_recheck).
        # Rule AL, last of the re-checks: every pass above may have rewritten
        # text, so the finished body is what gets checked for tool-call markup.
        await llm_usage.timed("tool_markup_recheck", _recheck_tool_markup(llm, response, provenance))
        await llm_usage.timed("pr_state_recheck", _recheck_pr_states_before_save(response))
        response["video_walkthrough"] = walkthrough_from_plan_body(response)
        if cross_project_payload is not None:
            response["cross_project_summary"] = (
                test_plan.cross_project_summary or cross_project_payload
            )

        saved = await run_tracker.complete_with_plan(
            run_ctx,
            plan_body=json.dumps(response),
            plan_format=PlanFormat.json,
            cases=flatten_cases_for_persistence(test_plan),
        )
        if saved:
            response["plan_id"] = saved["plan_id"]
            response["version"] = saved["version"]
        else:
            # The plan is good and is being returned, but nothing recorded it,
            # so it has no id and no progress key. Say so instead of returning a
            # response indistinguishable from a persisted one — an untracked
            # plan that gets posted to Jira is only recoverable by adopting it
            # back out of its own comment (``plan_adoption``).
            response["not_persisted"] = True
            response["persistence_error"] = run_ctx.failure
        return response

    except Exception as e:
        await run_tracker.fail(run_ctx, error_code=_error_code(e), stages=llm_usage.stage_summary())
        raise


def _error_code(exc: Exception) -> str:
    """Format an exception for ``runs.error_code``.

    ``LLMError`` is recorded by name-and-message (it's the expected
    failure and the message is the useful part); anything else gets its
    type prefixed so unexpected classes are greppable in the runs table.
    """
    if isinstance(exc, LLMError):
        return f"LLMError: {exc}"
    # Where it was raised, too. SK-2822's run 1057 recorded only "AttributeError:
    # 'str' object has no attribute 'get'". The uvicorn log had gone to a
    # terminal, a rerun did not reproduce it, and nothing said which of the
    # pipeline's many .get calls met a string where the schema promised an object.
    frame = _innermost_app_frame(exc)
    return f"{type(exc).__name__}: {exc}" + (f" (at {frame})" if frame else "")


def _innermost_app_frame(exc: BaseException) -> str | None:
    import traceback

    frames = [f for f in traceback.extract_tb(exc.__traceback__) if "/src/app/" in f.filename]
    if not frames:
        return None
    f = frames[-1]
    return f"{f.filename.split('/src/app/', 1)[1]}:{f.lineno} in {f.name}"


# --------------------------------------------------------------------------
# Key-only entry points — the door for CLI / MCP / background callers
# --------------------------------------------------------------------------


async def generate_for_ticket(ticket_key: str, *, trigger: str | None = None) -> dict:
    """Fetch `ticket_key` from Jira and generate its plan, critics and all.

    The one-call equivalent of what the browser does across
    ``GET /issue/{key}`` + ``POST /generate-test-plan``.
    """
    payload = await fetch_ticket_payload(ticket_key)
    return await generate_single(GenerateTestPlanRequest(**payload), trigger=trigger)


async def generate_for_tickets(
    ticket_keys: list[str], *, trigger: str | None = None
) -> dict:
    """Fetch several tickets and generate one unified plan across them.

    A single key routes to the single-ticket pipeline so callers don't
    have to branch — the two produce differently shaped responses
    (``ticket_key`` vs ``ticket_keys``), which is the existing API
    contract and not something this function papers over.
    """
    if not ticket_keys:
        raise ValueError("generate_for_tickets requires at least one ticket key")
    if len(ticket_keys) == 1:
        return await generate_for_ticket(ticket_keys[0], trigger=trigger)

    jira = JiraClient()
    payloads = await asyncio.gather(
        *[fetch_ticket_payload(key, jira=jira) for key in ticket_keys]
    )
    return await generate_multi([TicketInput(**p) for p in payloads], trigger=trigger)
