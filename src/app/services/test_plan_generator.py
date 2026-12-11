"""Domain helpers for the /generate-test-plan pipeline.

Extracted from ``src/app/main.py`` so the route module stays a thin
FastAPI wrapper. Everything here is pure orchestration or
transformation: context-flag derivation, AC-coverage computation,
warning normalization, and the post-generation critics.

The critics catch distinct failure modes of the LLM's first pass:
    * ``_run_grounding_critic`` — case cites an AC whose text doesn't
      describe the behaviour the case tests (LLM paraphrased or
      hallucinated the citation).
    * ``_run_code_grounding_critic`` — grounding warning is still
      pointing at behaviour that IS in the merged code; downgrades WARN
      to INFO so QA doesn't chase a false-positive.
    * ``_run_fix_scope_critic`` — case tests something the merged PR
      explicitly did NOT change (reporter drift from the ticket body).
    * ``run_regression_grounding_critic`` — a *regression-checklist line*
      names a UI control the source does not have. The only pass that
      reads that section; the four above all iterate exactly
      happy_path/edge_cases/integration_tests, which is why SK-2342
      shipped two ungradeable checklist lines.

Each critic degrades gracefully on failure so the plan still ships.
"""
import json
import logging
import re

from ..code_grounding_critic import (
    apply_code_verdicts,
    build_code_verification_inputs,
    build_search_query,
    extract_repos,
    mark_recheck_unavailable,
    select_recheckable_warnings,
)
from ..github_client import GitHubSearchThrottled
from ..config import settings
# Matching lives with the split pass so the coverage check and the split
# agree on what "this case covers that action" means.
from ..compound_ac_split import case_text_blob, match_actions
from ..description_analyzer import (
    extract_ac_action_facets,
    extract_ac_action_groups,
    extract_ac_destination,
)
from ..fix_scope_critic import (
    apply_scope_verdicts,
    build_case_scope_inputs,
    build_fix_scope_summary,
)
from ..grounding_critic import (
    apply_verdicts,
    build_ac_index,
    build_case_verification_inputs,
)
from ..models import GenerateTestPlanRequest, TicketInput
from ..risk_profiles import profile_tag_is_known
from ..regression_grounding_critic import (
    apply_regression_verdicts,
    build_regression_grounding_inputs,
    build_search_query as build_regression_search_query,
    names_a_control,
)

logger = logging.getLogger(__name__)

_CROSS_PROJECT_AC_ID_RE = re.compile(r"^CROSS-\d+$")


_FIGMA_LINK_RE = re.compile(r"figma\.com/(?:file|design|proto)/", re.IGNORECASE)


def derive_figma_flags(request: GenerateTestPlanRequest | TicketInput) -> dict:
    """Three facts a run records about design context, kept apart.

    - ``figma_linked``: the ticket (or its parent, or the tester's notes)
      pointed at a Figma design.
    - ``had_figma``: design context actually reached the prompt — from the
      ticket's own link (development_info.figma_context) or the parent's
      (parent_info.figma_context).
    - ``figma_missing_reason``: linked but not included, and why
      (rate_limited, no_access, no_token, auth_failed, error, bad_url,
      not_fetched for a link only the tester's notes carry, unknown when the
      payload predates figma_status).

    Until 2026-12-11 ``had_figma`` was the only one, it ignored the parent's
    design, and a linked-but-unreadable design recorded the same False as a
    ticket with no design — 955 runs, 0 True, with no way to tell which.
    """
    dev_info = request.development_info or {}
    parent = request.parent_info or {}
    status = request.figma_status or {}
    included = bool(dev_info.get("figma_context")) or bool(parent.get("figma_context"))
    testing_ctx_str = json.dumps(request.testing_context or {})
    texts = " ".join(
        t for t in (request.description, parent.get("description"), testing_ctx_str)
        if isinstance(t, str)
    )
    linked = (
        included
        or bool(status.get("linked"))
        or bool(request.figma_unavailable)
        or bool(_FIGMA_LINK_RE.search(texts))
    )
    reason = None
    if linked and not included:
        reason = status.get("reason")
        if not reason:
            if request.figma_unavailable:
                reason = "unknown"
            elif _FIGMA_LINK_RE.search(testing_ctx_str) and not _FIGMA_LINK_RE.search(
                    " ".join(t for t in (request.description, parent.get("description"))
                             if isinstance(t, str))):
                reason = "not_fetched"
            else:
                reason = "unknown"
    return {
        "had_figma": included,
        "figma_linked": linked,
        "figma_missing_reason": reason,
    }


def derive_context_flags(request: GenerateTestPlanRequest | TicketInput) -> dict:
    dev_info = request.development_info or {}
    prs = dev_info.get("pull_requests") or []
    had_pr_diff = any(
        any((fc or {}).get("patch") for fc in (pr or {}).get("files_changed") or [])
        for pr in prs
    )
    linked = request.linked_info or {}
    linked_count = sum(
        len(v or []) for v in linked.values() if isinstance(v, list)
    )
    figma = derive_figma_flags(request)
    return {
        "had_pr_diff": had_pr_diff,
        **figma,
        "had_parent": bool(request.parent_info),
        "linked_ticket_count": linked_count,
        "pr_count": len(prs),
        "comment_count": len(request.comments or []),
    }


def normalize_grounding_warnings(
    test_plan, valid_ac_ids: set[str] | None = None
) -> list[dict]:
    """Sanitize the LLM-returned ``grounding_warnings`` so the UI can render
    them safely.

    The model is asked to flag every UI element it referenced in a test step
    but couldn't trace back to the PR diff, testID reference, or attached
    mockups. We validate the shape (dict with three non-empty string fields),
    strip whitespace, and dedupe entries that point at the same
    ``(ac_id, missing_element)``.

    For multi-ticket plans, ``valid_ac_ids`` should contain every legal
    ``<ticket>-AC<n>`` ID; entries with an unrecognized ``ac_id`` are
    discarded — they're almost always a sign the model paraphrased the AC
    instead of citing it. For single-ticket plans, leave ``valid_ac_ids`` as
    ``None`` to skip that check (there's no canonical ID format there).
    """
    raw = getattr(test_plan, "grounding_warnings", None) or []
    seen: set[tuple[str, str]] = set()
    out: list[dict] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        ac_id = (entry.get("ac_id") or "").strip()
        missing = (entry.get("missing_element") or "").strip()
        explanation = (entry.get("explanation") or "").strip()
        if not ac_id or not missing or not explanation:
            continue
        if (
            valid_ac_ids is not None
            and ac_id not in valid_ac_ids
            and not _CROSS_PROJECT_AC_ID_RE.match(ac_id)
        ):
            continue
        dedupe_key = (ac_id, missing.lower())
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        normalized: dict = {
            "ac_id": ac_id,
            "missing_element": missing,
            "explanation": explanation,
        }
        # Preserve provenance + severity + code-evidence when the critic
        # pipeline attached them. Older LLM-native warnings still land
        # here without these fields; the frontend defaults them.
        source = entry.get("source")
        if isinstance(source, str) and source.strip():
            normalized["source"] = source.strip()
        severity = entry.get("severity")
        if severity in ("warn", "info"):
            normalized["severity"] = severity
        code_evidence = entry.get("code_evidence")
        if isinstance(code_evidence, dict) and code_evidence:
            normalized["code_evidence"] = code_evidence
        out.append(normalized)
    return out


def compute_ac_coverage(test_plan, tickets_data: list[dict]) -> dict:
    """Compare AC IDs declared on each test case (`covers_acs`) against the
    flat AC index built from the request.

    Side effect: strips any AC IDs from each test case's ``covers_acs`` that
    aren't in the request's index. The LLM occasionally invents or mis-numbers
    IDs ("SK-2138-AC9" when only 8 ACs exist, or tagging an unrelated ticket's
    AC); leaving those in the response would inflate coverage in the UI and
    show fake tags on test cases. Invalid IDs are surfaced separately so the
    UI can flag the regression instead of hiding it.

    Multi-ticket only: if the LLM reported ``superseded_acs`` (older ACs
    overridden by a newer ticket's AC), those loser IDs are excluded from
    the per-ticket "uncovered" list — they're intentionally not tested,
    not gaps. They're surfaced as their own top-level array so the UI
    can show the override and the reason.

    Returns a structure the frontend can render directly:
        {
            "tickets": {
                "SK-2137": {
                    "covered": ["SK-2137-AC1", "SK-2137-AC2"],
                    "uncovered": [
                        {"id": "SK-2137-AC3", "text": "..."},
                    ],
                    "superseded": [
                        {"id": "SK-2138-AC3", "text": "...", "winner_id": "SK-2194-AC1"},
                    ],
                    "total": 4,
                },
                ...
            },
            "uncovered_total": 3,
            "invalid_ids": ["SK-2138-AC9"],  # IDs the LLM made up
            "superseded_acs": [
                {"loser_id": "SK-2138-AC3", "loser_text": "...",
                 "loser_ticket": "SK-2138", "winner_id": "SK-2194-AC1",
                 "winner_text": "...", "winner_ticket": "SK-2194",
                 "reason": "..."},
            ],
        }
    """
    per_ticket: dict[str, list[tuple[str, str]]] = {}
    for ticket in tickets_data:
        key = ticket["ticket_key"]
        acs = ticket.get("acceptance_criteria") or []
        per_ticket[key] = [(f"{key}-AC{i}", text) for i, text in enumerate(acs, 1)]

    valid_ids: set[str] = {ac_id for entries in per_ticket.values() for ac_id, _ in entries}
    id_to_text: dict[str, str] = {
        ac_id: text for entries in per_ticket.values() for ac_id, text in entries
    }

    def _ticket_of(ac_id: str) -> str:
        # "SK-2138-AC3" → "SK-2138"
        return ac_id.rsplit("-AC", 1)[0] if "-AC" in ac_id else ""

    # ── Validate superseded_acs from the LLM ─────────────────────────────
    raw_superseded = getattr(test_plan, "superseded_acs", None) or []
    superseded_pairs: list[dict] = []
    superseded_loser_ids: set[str] = set()
    seen_losers: set[str] = set()
    for entry in raw_superseded:
        if not isinstance(entry, dict):
            continue
        loser = (entry.get("loser_id") or "").strip()
        winner = (entry.get("winner_id") or "").strip()
        reason = (entry.get("reason") or "").strip()
        if not loser or not winner or loser == winner:
            continue
        if loser not in valid_ids or winner not in valid_ids:
            continue
        if loser in seen_losers:
            continue  # one supersede per loser; first one wins
        seen_losers.add(loser)
        loser_ticket = _ticket_of(loser)
        winner_ticket = _ticket_of(winner)
        # Sanity: winner must come from a strictly newer ticket than loser.
        # If the LLM got recency backwards, drop the entry — better to leave
        # the AC as "uncovered" than to silently honour a wrong override.
        from ..llm_client import _ticket_key_recency
        if _ticket_key_recency(winner_ticket) <= _ticket_key_recency(loser_ticket):
            continue
        superseded_loser_ids.add(loser)
        superseded_pairs.append({
            "loser_id": loser,
            "loser_text": id_to_text.get(loser, ""),
            "loser_ticket": loser_ticket,
            "winner_id": winner,
            "winner_text": id_to_text.get(winner, ""),
            "winner_ticket": winner_ticket,
            "reason": reason,
        })

    declared: set[str] = set()
    invalid_ids: set[str] = set()
    # ac_id → list of case-text blobs, so a compound AC can be checked PER
    # enumerated action against the cases that actually claim to cover it.
    cases_by_ac: dict[str, list[str]] = {}
    # ac_id → assertion types of the cases covering it, so a destination AC
    # can require a case that asserts the destination rather than access.
    assertion_types_by_ac: dict[str, set[str]] = {}
    for bucket in (
        test_plan.happy_path,
        test_plan.edge_cases,
        test_plan.integration_tests,
        # Security cases usually cite no AC at all — the diff is their
        # grounding, not the AC. They are scanned anyway so that on the rare
        # ticket whose AC *does* state a security requirement (SK-2702's
        # "anonymous callers and authenticated non-owners are denied" is
        # exactly that shape), the case covering it counts as coverage
        # instead of the AC being reported as dropped.
        getattr(test_plan, "security_negative_tests", None),
    ):
        for case in bucket or []:
            if not isinstance(case, dict):
                continue
            raw = case.get("covers_acs") or []
            if not isinstance(raw, list):
                continue
            kept: list[str] = []
            for ac_id in raw:
                if not isinstance(ac_id, str):
                    continue
                trimmed = ac_id.strip()
                if not trimmed:
                    continue
                if trimmed in valid_ids:
                    # Drop any test-case tag pointing at a superseded AC — the
                    # newer AC is the source of truth, and leaving the old ID
                    # here would mislead the UI into showing it as "covered".
                    if trimmed in superseded_loser_ids:
                        continue
                    declared.add(trimmed)
                    kept.append(trimmed)
                    cases_by_ac.setdefault(trimmed, []).append(case_text_blob(case))
                    assertion_types_by_ac.setdefault(trimmed, set()).add(
                        str(case.get("assertion_type") or "").strip().lower()
                    )
                else:
                    invalid_ids.add(trimmed)
            # Rewrite the case so the UI / persisted plan only show real IDs.
            case["covers_acs"] = kept

    result_tickets: dict[str, dict] = {}
    uncovered_total = 0
    under_covered_total = 0
    winner_by_loser = {p["loser_id"]: p["winner_id"] for p in superseded_pairs}
    for key, entries in per_ticket.items():
        covered: list[str] = []
        uncovered: list[dict] = []
        superseded: list[dict] = []
        under_covered: list[dict] = []
        for ac_id, text in entries:
            if ac_id in superseded_loser_ids:
                superseded.append({
                    "id": ac_id,
                    "text": text,
                    "winner_id": winner_by_loser[ac_id],
                })
            elif ac_id in declared:
                covered.append(ac_id)
                # The AC ID is tagged, but if the AC enumerates multiple
                # discrete actions (e.g. "created, updated, or deleted"),
                # confirm EACH action has a case of its own. A subset (only
                # created+updated) ships the rest untested; one case walking
                # through all three reports one verdict for three behaviours.
                # Both read as covered at the bullet level.
                facets = extract_ac_action_facets(text)
                missing: list[str] = []
                collapsed: list[str] = []
                if facets:
                    matched = match_actions(
                        extract_ac_action_groups(text), cases_by_ac.get(ac_id, [])
                    )
                    missing = matched["missing"]
                    collapsed = [c["action"] for c in matched["collapsed"]]
                # An AC that says where a control takes the user is covered
                # only by a case asserting that destination. A case proving
                # the user can reach the target some other way is an access
                # check — the SK-2627 sign-off that shipped two email buttons
                # pointing at the app root.
                destination = extract_ac_destination(text)
                missing_destination = (
                    destination
                    if destination
                    and "destination" not in assertion_types_by_ac.get(ac_id, set())
                    else None
                )
                if missing or collapsed or missing_destination:
                    entry = {
                        "id": ac_id,
                        "text": text,
                        "missing_actions": missing
                        + ([f"destination: {missing_destination}"] if missing_destination else []),
                        "actions": (facets or [])
                        + ([f"destination: {destination}"] if destination else []),
                    }
                    if collapsed:
                        # Exercised, but only inside a case that is already
                        # another action's case — no verdict of its own.
                        entry["collapsed_actions"] = collapsed
                    if missing_destination:
                        entry["missing_destination"] = missing_destination
                    under_covered.append(entry)
            else:
                uncovered.append({"id": ac_id, "text": text})
        uncovered_total += len(uncovered)
        under_covered_total += len(under_covered)
        result_tickets[key] = {
            "covered": covered,
            "uncovered": uncovered,
            "superseded": superseded,
            # ACs whose ID is tagged but whose enumerated sub-actions are not
            # all exercised. They count as "covered" for the X/Y ratio but are
            # surfaced so QA can see the partial coverage and push back.
            "under_covered": under_covered,
            # `total` excludes superseded ACs so the X/Y ratio in the UI
            # reflects what was actually expected to be tested.
            "total": len(entries) - len(superseded),
        }
    return {
        "tickets": result_tickets,
        "uncovered_total": uncovered_total,
        "under_covered_total": under_covered_total,
        "invalid_ids": sorted(invalid_ids),
        "superseded_acs": superseded_pairs,
    }


async def run_grounding_critic(llm, test_plan, tickets_data: list[dict]) -> str | None:
    """Post-generation critic — check that each case's cited AC actually
    describes the behaviour the case tests.

    Any case flagged ungrounded is badged in place with
    ``needs_manual_verification=True`` and gets an entry in the plan's
    ``grounding_warnings`` list. The UI then renders the existing
    "Unverified UI" badge on the case so QA can visibly skip it.

    Failures inside the critic (transport errors, malformed output,
    provider not implementing it) are non-fatal — the plan ships without
    the extra badges rather than with a broken request.
    """
    ac_index = build_ac_index(tickets_data)
    if not ac_index:
        return
    cases = build_case_verification_inputs(test_plan, ac_index)
    if not cases:
        return
    try:
        verdicts = await llm.verify_case_grounding(cases)
    except Exception:
        logger.exception("verify_case_grounding raised; skipping grounding critic")
        # A critic that could not run has checked nothing. Saying so is the
        # difference between "checked, found nothing" and "never looked" —
        # only the first is evidence.
        return "AC-grounding critic could not run, so its checks were not applied"
    added = apply_verdicts(test_plan, verdicts)
    if added:
        logger.info(
            "grounding_critic: flagged %d ungrounded case(s): %s",
            len(added),
            [w["ac_id"] + ": " + w["missing_element"] for w in added],
        )


async def run_code_grounding_critic(
    llm,
    test_plan,
    dev_infos: list[dict],
) -> None:
    """Third-pass critic — for each AC-grounding warning the previous
    critic added, look at the linked repo's actual source and downgrade
    the warning to informational when the behaviour under test is
    demonstrably implemented in code.

    Runs only when a GitHub token is configured, the feature toggle is
    on, at least one linked PR carries a resolved ``repository``, and
    ``grounding_critic`` produced at least one ``critic_ac`` warning.
    Any failure — no repo, code-search miss, LLM error — degrades to
    leaving the warning at WARN severity, so QA sees the same output
    they saw before this pass existed.
    """
    if not settings.code_grounding_recheck_enabled:
        return
    if not settings.github_token:
        return

    warnings = list(getattr(test_plan, "grounding_warnings", None) or [])
    recheckable = select_recheckable_warnings(warnings)
    if not recheckable:
        return

    repos = extract_repos(dev_infos)
    if not repos:
        return

    from ..github_client import GitHubClient
    client = GitHubClient()

    hits_by_warning: dict[int, list[dict]] = {}
    # Warnings whose search never actually ran because GitHub throttled us.
    # Tracked separately from "searched and found nothing": only the latter is
    # evidence about the code, and treating a throttle as evidence is what made
    # this critic quietly report false negatives.
    throttled_warnings: list[dict] = []
    # Pass-level, not per-warning: once GitHub has throttled us, every later
    # search in this pass hits the same window. The flag used to be reset on
    # each iteration and only ever broke the *repo* loop, so the pass kept
    # asking — spending two requests and a backoff sleep per remaining warning
    # to be refused again, and holding the window open in the process. The
    # regression critic below always did this correctly; this is the same shape.
    throttled = False
    for i, warning in enumerate(recheckable):
        query = build_search_query(warning)
        if not query:
            continue
        if throttled:
            throttled_warnings.append(warning)
            continue
        # Search each linked repo in order; stop as soon as we get
        # anything. Most tickets link one repo — the second-repo path
        # exists only for cross-project batches.
        for repo in repos:
            try:
                hits = await client.search_relevant_files(repo, query, max_files=3)
            except GitHubSearchThrottled as e:
                # Every subsequent search in this pass will hit the same
                # window, so stop asking and record what we couldn't check.
                logger.warning(
                    "code_grounding_critic: search throttled repo=%s q=%r (%s)",
                    repo, query, e,
                )
                throttled = True
                break
            except Exception:
                logger.exception(
                    "code_grounding_critic: search failed repo=%s q=%r", repo, query
                )
                hits = []
            if hits:
                hits_by_warning[i] = hits
                break
        if throttled and i not in hits_by_warning:
            throttled_warnings.append(warning)

    if throttled_warnings:
        mark_recheck_unavailable(throttled_warnings)
        logger.warning(
            "code_grounding_critic: %d warning(s) left unverified — GitHub code "
            "search was rate-limited",
            len(throttled_warnings),
        )

    cases = build_code_verification_inputs(test_plan, recheckable, hits_by_warning)
    if not cases:
        return

    try:
        verdicts = await llm.verify_code_grounding(cases)
    except Exception:
        logger.exception(
            "verify_code_grounding raised; skipping code-grounding critic"
        )
        return

    evidence_by_key = {c["warning_key"]: c["code_snippets"] for c in cases}
    downgraded = apply_code_verdicts(test_plan, verdicts, evidence_by_key)
    if downgraded:
        logger.info(
            "code_grounding_critic: downgraded %d warning(s) after code recheck: %s",
            len(downgraded),
            [w["ac_id"] + ": " + w["missing_element"] for w in downgraded],
        )


async def classify_deliverable(
    llm,
    ticket_key: str,
    summary: str,
    description: str,
    issue_type: str | None = None,
    development_info: dict | None = None,
):
    """Pre-plan step — classify the ticket's deliverable + verification surface.

    Runs BEFORE ``llm.generate_test_plan(...)``. Returns a
    ``Deliverable`` (from ``deliverable_classifier``) or ``None`` on
    any failure — the caller degrades to "no hint injected, no surface
    critic" without failing the request.

    Only classifies when the feature flag is on. Rationale: adds one
    LLM round-trip per request (~1–2s + tokens), and the pre-existing
    flow is already tuned. Gate it so it can be enabled per-env.
    """
    if not settings.surface_classifier_enabled:
        return None
    try:
        return await llm.classify_deliverable(
            ticket_key=ticket_key,
            summary=summary,
            description=description,
            issue_type=issue_type,
            development_info=development_info,
        )
    except Exception:
        logger.exception("classify_deliverable raised; continuing without classification")
        return None


async def run_surface_mismatch_critic(
    llm,
    test_plan,
    deliverable,
) -> str | None:
    """Post-generation critic — badge cases whose steps don't touch the
    classifier-named verification surface.

    Safety net for the classifier hint injected into the generator
    prompt: sometimes the generator still writes an off-surface case
    (e.g. "launch the app and check X" on a ticket whose deliverable
    is an App Store screenshot upload). This pass catches those.

    Skips when the classifier didn't produce a usable result — see
    ``surface_mismatch_critic.should_run`` for the guard.

    Failures inside the critic (transport, malformed output) are
    non-fatal: the plan ships without the surface badge rather than
    with a broken request.
    """
    from ..surface_mismatch_critic import (
        should_run,
        build_case_surface_inputs,
        apply_surface_verdicts,
    )

    if not should_run(deliverable):
        return

    cases = build_case_surface_inputs(test_plan)
    if not cases:
        return

    try:
        verdicts = await llm.verify_surface(cases, deliverable)
    except Exception:
        logger.exception("verify_surface raised; skipping surface-mismatch critic")
        # A critic that could not run has checked nothing. Saying so is the
        # difference between "checked, found nothing" and "never looked" —
        # only the first is evidence.
        return "surface-mismatch critic could not run, so its checks were not applied"

    added = apply_surface_verdicts(test_plan, verdicts, deliverable)
    if added:
        logger.info(
            "surface_mismatch_critic: flagged %d off-surface case(s) against %s: %s",
            len(added),
            deliverable.verification_surface,
            [w["ac_id"] + ": " + w["missing_element"] for w in added],
        )


async def run_fix_scope_critic(
    llm,
    test_plan,
    dev_infos: list[dict],
) -> str | None:
    """Post-generation critic — check that each case exercises behaviour the
    merged PR actually changed.

    Catches reporter-drift: cases that cite a real AC but test a concern
    from the ticket description that the fix explicitly did NOT address
    (e.g. SK-2373 EC-0 asserting the FRED default rate is not auto-applied
    when the merged PR body says "Tooltip copy only, no change to FRED
    behavior"). Unsupported cases are badged in place with
    ``needs_manual_verification=True`` and gain a matching
    ``grounding_warnings`` entry.

    Runs only when at least one ticket has PR/commit signal — with no fix
    context, the critic has nothing to reason against. Failures inside the
    critic (transport errors, malformed output, provider not implementing
    it) are non-fatal.
    """
    fix_scope = build_fix_scope_summary(dev_infos)
    if not fix_scope:
        return
    cases = build_case_scope_inputs(test_plan)
    if not cases:
        return
    try:
        verdicts = await llm.verify_fix_scope(cases, fix_scope)
    except Exception:
        logger.exception("verify_fix_scope raised; skipping fix-scope critic")
        # A critic that could not run has checked nothing. Saying so is the
        # difference between "checked, found nothing" and "never looked" —
        # only the first is evidence.
        return "fix-scope critic could not run, so its checks were not applied"
    added = apply_scope_verdicts(test_plan, verdicts)
    if added:
        logger.info(
            "fix_scope_critic: flagged %d unsupported case(s): %s",
            len(added),
            [w["ac_id"] + ": " + w["missing_element"] for w in added],
        )


def _testid_reference_from(dev_infos: list[dict]) -> str | None:
    """First ``testid_reference`` across the batch's repository contexts.

    Passed to the critic as *supporting* evidence only — the file is
    auto-generated and provably incomplete (its extractor drops testIDs
    written as conditional expressions), so the critic's system prompt
    says outright that absence from it proves nothing.
    """
    for entry in dev_infos or []:
        if not isinstance(entry, dict):
            continue
        dev = entry.get("development_info") or {}
        repo_context = dev.get("repository_context") or {}
        if not isinstance(repo_context, dict):
            continue
        ref = repo_context.get("testid_reference")
        if isinstance(ref, str) and ref.strip():
            return ref
    return None


async def run_regression_grounding_critic(
    llm,
    test_plan,
    dev_infos: list[dict],
) -> str | None:
    """Fifth-pass critic — narrow regression-checklist lines that name UI
    controls the linked source does not have.

    The four critics before this one all iterate exactly
    ``happy_path`` / ``edge_cases`` / ``integration_tests``, leaving
    ``regression_checklist`` as the one part of a plan nothing checks.
    SK-2342 is what that costs: two lines asserted against a "Text" share
    option and a seek control, neither of which ships, and both were
    marked PASS only because the runner reinterpreted them.

    This pass can only *narrow* a line, never drop one — see the module
    docstring of ``regression_grounding_critic`` for why that matters and
    how it is enforced. The checklist's value is breadth, so a pass that
    could delete unprovable lines would be a worse bug than the one it
    fixes.

    Requires a GitHub token and a linked repo. Every failure — no token,
    no repo, throttled search, LLM error — leaves every line exactly as
    generated. Returns a sentence naming the pass when it could not run,
    so the plan can say which safety nets were absent when it was
    written; ``None`` when it ran (whether or not it changed anything).
    """
    if not settings.regression_grounding_critic_enabled:
        return None

    candidates = [
        (i, line)
        for i, line in enumerate(getattr(test_plan, "regression_checklist", None) or [])
        if isinstance(line, str) and line.strip() and names_a_control(line)
    ]
    if not candidates:
        # Nothing control-shaped in the checklist. Not an unavailability —
        # there was genuinely nothing for this critic to check.
        return None

    # A line that cites a file the PR changed is checked against that file's
    # diff first; code search is only for lines the diff does not cover.
    from ..regression_grounding_critic import diff_hits_for_line

    hits_by_line: dict[int, list[dict]] = {}
    for idx, line in candidates:
        diff_hits = diff_hits_for_line(line, dev_infos)
        if diff_hits:
            hits_by_line[idx] = diff_hits
    to_search = [(i, line) for i, line in candidates if i not in hits_by_line]

    if to_search and not settings.github_token and not hits_by_line:
        return (
            "regression-grounding critic could not run (no GitHub token), so "
            "the regression checklist's named UI controls were not checked "
            "against source"
        )

    repos = extract_repos(dev_infos)
    if to_search and not repos and not hits_by_line:
        return (
            "regression-grounding critic could not run (no linked repo), so "
            "the regression checklist's named UI controls were not checked "
            "against source"
        )

    from ..github_client import GitHubClient
    client = GitHubClient() if (settings.github_token and repos) else None

    throttled = False
    for idx, line in to_search if client else []:
        query = build_regression_search_query(line)
        if not query:
            continue
        for repo in repos:
            try:
                hits = await client.search_relevant_files(repo, query, max_files=3)
            except GitHubSearchThrottled as e:
                # Every later search in this pass hits the same window, so
                # stop asking. The lines already searched keep their hits;
                # the rest go to the critic with no snippets and come back
                # `unverifiable`, which is the honest answer.
                logger.warning(
                    "regression_grounding_critic: search throttled repo=%s q=%r (%s)",
                    repo, query, e,
                )
                throttled = True
                break
            except Exception:
                logger.exception(
                    "regression_grounding_critic: search failed repo=%s q=%r",
                    repo, query,
                )
                hits = []
            if hits:
                hits_by_line[idx] = hits
                break
        if throttled:
            break

    lines = build_regression_grounding_inputs(
        test_plan,
        hits_by_line,
        testid_reference=_testid_reference_from(dev_infos),
    )
    if not lines:
        return None

    try:
        verdicts = await llm.verify_regression_grounding(lines)
    except Exception:
        logger.exception(
            "verify_regression_grounding raised; skipping regression-grounding critic"
        )
        # A critic that could not run has checked nothing. Saying so is the
        # difference between "checked, found nothing" and "never looked" —
        # only the first is evidence.
        return (
            "regression-grounding critic could not run, so the regression "
            "checklist's named UI controls were not checked against source"
        )

    added = apply_regression_verdicts(test_plan, verdicts)
    narrowed = [n for n in added if n["status"] == "narrowed"]
    if narrowed:
        logger.info(
            "regression_grounding_critic: narrowed %d checklist line(s): %s",
            len(narrowed),
            [f"{n['line_index']}: {n['original'][:60]!r} -> {n['rewritten'][:60]!r}"
             for n in narrowed],
        )
    if throttled:
        return (
            "regression-grounding critic ran partially — GitHub code search "
            "was rate-limited, so some regression-checklist lines were left "
            "unchecked"
        )
    if to_search and client is None:
        return (
            "regression-grounding critic ran partially — lines that cite no "
            "changed file could not be searched (no GitHub token or linked "
            "repo), so they were left unchecked"
        )
    return None


# Sections whose cases can be quarantined. `regression_checklist` is plain
# strings with no grounding metadata, so it is never a candidate. Note that
# `run_regression_grounding_critic` above checks that section instead, and
# deliberately cannot quarantine: it narrows a line's text and never removes
# the line, because a checklist's value is the breadth quarantining would cut.
#
# `security_negative_tests` is excluded for a different reason, and the
# distinction is the point of the section. Quarantining exists because an
# ungrounded case is speculation about what the behaviour is SUPPOSED to be —
# neither the element nor the outcome traces to anything, so nobody can say
# whether a failure is a defect. A security negative case is not in that
# position: what should happen is not in doubt. An anonymous caller must not
# read another user's draft, whether or not we could find the deny path, and a
# 200 is a failure whether the code was going to answer 401 or 403. So these
# cases stay gradeable with `expected_verified: false`, and the unverified
# status code is carried in the `expected` text as the assumption it is.
# Moving them to `needs_spec_cases` would file the one case that catches
# SK-2702 under "not gradeable until a spec confirms the intended behaviour".
_QUARANTINABLE_SECTIONS = ("happy_path", "edge_cases", "integration_tests")


def _is_ungrounded(case: dict) -> bool:
    """Whether a case is speculation rather than a reading of the source.

    Two independent flags have to both be set:

    * ``needs_manual_verification`` — the UI element the case drives
      couldn't be found in the PR diff or the testID reference.
    * ``expected_verified is False`` — the assertion wasn't read out of
      the implementation either.

    Requiring both is deliberate. A case that names a real control but
    guesses at the outcome is still worth running, and so is one that
    asserts verified behaviour through an element we couldn't confirm.
    It's the intersection — nothing about the case traceable to code —
    that produced SK-2609's ten ungradeable cases. Note that the
    code-grounding critic clears ``needs_manual_verification`` when it
    finds the behaviour in the repo, so quarantining must run after the
    critics or it would strand cases the recheck already rescued.
    """
    if not isinstance(case, dict):
        return False
    return (
        bool(case.get("needs_manual_verification"))
        and case.get("expected_verified") is False
    )


def _protected(case: dict, protected_titles: frozenset[str]) -> bool:
    if not protected_titles:
        return False
    from .plan_revision import CONFIDENT, _score, protected_title

    title = protected_title(case.get("title") or "")
    return any(_score(title, p) >= CONFIDENT for p in protected_titles)


def _gradeable_from_the_ac(case: dict, spec_is_source: bool) -> bool:
    """Whether an ungrounded case still has a pass condition a tester can grade.

    Quarantine exists for cases whose expected result is a guess. Two kinds
    are not: a case asserting where a control takes the user, when an AC
    states that destination (the tester clicks it and looks), and, on a plan
    written from ACs because the ticket has no PR, any case citing an AC —
    there the AC is the spec. Plan 551 filed SK-2627's "Sign Up For Forms"
    case under needs-spec, out of the gradeable sections, and the broken
    button shipped.

    A third kind: a case tagged from a product risk profile with an id that
    profile defines. The profile is QA's written spec for it — a Remind &
    Resend check on a sharing ticket is meant to be outside the diff, and
    SK-2620's escaped bugs were exactly those.
    """
    if profile_tag_is_known(case.get("title")):
        return True
    # A fourth: a case that takes its steps from a ticket comment (evidence
    # rule A). The testing note is the spec, and it states the pass condition.
    # Plan 624 quarantined six such cases, built from the change author's own
    # verification note, because the model had labelled their expected results
    # as assumptions.
    if any(str(i).strip() for i in (case.get("source_comment_ids") or [])):
        return True
    if not case.get("covers_acs") or case.get("ac_grounding_disputed"):
        # A case the AC-grounding critic says goes beyond its cited AC has
        # no AC-stated pass condition to grade by.
        return False
    if spec_is_source:
        return True
    return str(case.get("assertion_type") or "").strip().lower() == "destination"


def quarantine_ungrounded_cases(
    test_plan, *, spec_is_source: bool = False, protected_titles: frozenset[str] = frozenset()
) -> list[dict]:
    """Pull ungrounded cases out of the numbered sections, in place.

    Before this existed the pipeline already *detected* these cases — it
    badged them and wrote a grounding warning — and then emitted them
    into the same numbered sections as verified cases, where they were
    counted, graded and marked like everything else. The warning changed
    the prose and nothing else, which is why testers kept spending cycles
    on cases that could never pass.

    Each quarantined case is tagged ``needs_spec=True`` (with a short
    ``needs_spec_reason``) and returned. Callers put them in the plan's
    ``needs_spec_cases`` list, which every renderer shows as a separate,
    explicitly non-gradeable section.

    ``protected_titles`` (normalised by ``plan_revision.protected_title``) are
    cases QA already passed in the previous version of the plan. They stay
    where they are. A case someone graded is gradeable by definition, and
    moving it shifts every recorded id after it. SK-2822's plan 624 quarantined
    three passed happy-path cases and took the section from 5 to 0.
    """
    quarantined: list[dict] = []
    for section in _QUARANTINABLE_SECTIONS:
        items = getattr(test_plan, section, None)
        if not isinstance(items, list):
            continue
        keep = []
        for case in items:
            if (
                _is_ungrounded(case)
                and not _gradeable_from_the_ac(case, spec_is_source)
                and not _protected(case, protected_titles)
            ):
                case["needs_spec"] = True
                case["needs_spec_reason"] = (
                    "Neither the UI element this case drives nor its expected "
                    "result could be traced to the linked source. Not gradeable "
                    "until a spec or PR confirms the intended behaviour."
                )
                case["origin_section"] = section
                quarantined.append(case)
            else:
                keep.append(case)
        setattr(test_plan, section, keep)
    if quarantined:
        logger.info(
            "quarantine: moved %d ungrounded case(s) to needs-spec: %s",
            len(quarantined),
            [c.get("title") for c in quarantined],
        )
    return quarantined


def flatten_cases_for_persistence(test_plan) -> list[tuple[str, str, str | None]]:
    cases: list[tuple[str, str, str | None]] = []

    def _structured_case_body(item: dict) -> str:
        parts = []
        if item.get("preconditions"):
            parts.append(f"Preconditions: {item['preconditions']}")
        steps = item.get("steps") or []
        if steps:
            parts.append("Steps:\n" + "\n".join(f"- {s}" for s in steps))
        if item.get("expected"):
            parts.append(f"Expected: {item['expected']}")
        if item.get("test_data"):
            parts.append(f"Test data: {item['test_data']}")
        return "\n\n".join(parts)

    for item in test_plan.happy_path or []:
        if isinstance(item, dict):
            cases.append((item.get("title", ""), _structured_case_body(item), "happy_path"))
    for item in test_plan.edge_cases or []:
        if isinstance(item, dict):
            category = f"edge:{item.get('category', 'edge')}"
            cases.append((item.get("title", ""), _structured_case_body(item), category))
    for item in test_plan.integration_tests or []:
        if isinstance(item, dict):
            category = "integration:cross_project" if item.get("cross_project") else "integration"
            cases.append((item.get("title", ""), _structured_case_body(item), category))
    for item in getattr(test_plan, "security_negative_tests", None) or []:
        if isinstance(item, dict):
            category = f"security:{item.get('security_category', 'security')}"
            cases.append((item.get("title", ""), _structured_case_body(item), category))
    for item in test_plan.regression_checklist or []:
        if isinstance(item, str):
            cases.append((item, "", "regression"))

    return cases


async def run_evidence_checks(
    llm,
    test_plan,
    *,
    repo_evidence: list[dict] | None,
    deploy_state: list[dict] | None,
    requirements: list[dict],
    dev_info: dict | None,
    when: str,
    deployments: dict | None = None,
    comments: list[dict] | None = None,
) -> dict:
    """Hold the plan to evidence rules B–F (see src/app/evidence_checks.py).

    Runs after the critics and before step grounding and quarantine:

    * every ``covered_by_unit_test`` claim is checked against the test code
      and CI, then read by the coverage critic; what is not proven returns to
      its section with the reason in ``unit_test_gap``;
    * every case that needs a deployed environment gets a deploy check first;
    * the deployment banner, Acceptance gaps and build/CI facts are built
      here, from evidence, not from the model's prose.

    Returns the plan fields and provenance to merge into the response. A
    coverage critic that could not run is reported in ``critic_gap``.
    """
    from ..build_targets import build_targets
    from ..evidence_checks import (
        apply_coverage_verdicts,
        apply_gap_verdicts,
        build_acceptance_gaps,
        collect_gap_rechecks,
        build_deployment_status,
        enforce_deploy_precondition,
        enforce_unit_test_coverage,
        recheck_lockfile_claims,
    )

    repo_evidence = repo_evidence or []
    claims = getattr(test_plan, "evidence_claims", None) or {}
    test_sources: dict[str, str] = {}
    suites: dict[str, dict] = {}
    findings: list[dict] = []
    truncated: set[str] = set()
    for e in repo_evidence:
        test_sources.update(e.get("test_sources") or {})
        truncated.update(e.get("truncated") or [])
        build = e.get("build") or {}
        suites.update(build.get("suites") or {})
        for f in build.get("findings") or []:
            findings.append({**f, "repo": e["repo"]})
        if e.get("error"):
            findings.append({"kind": "repo_unread", "finding": e["error"].capitalize() + ".",
                             "evidence": "", "repo": e["repo"]})

    # Rule F, re-read: lockfile facts against the lines they cite, and the
    # model's lockfile prose against the facts.
    findings, lockfile_rechecked = recheck_lockfile_claims(findings, test_plan, repo_evidence)
    if lockfile_rechecked:
        logger.info("evidence: lockfile claims re-checked: %s", lockfile_rechecked)

    # Rule AP: the generator's own gaps are re-grepped against every test in
    # the cited file and the PR's test files before code adds its own
    # demotion reasons, so only the model's "missing" claims are re-checked.
    gap_report: list[dict] = []
    gap_items = collect_gap_rechecks(test_plan, test_sources, truncated, gap_report)
    demoted, surviving = enforce_unit_test_coverage(test_plan, test_sources, suites, truncated)
    critic_gap = None
    if surviving or gap_items:
        try:
            verdicts = await llm.verify_unit_coverage(surviving + gap_items)
        except Exception:
            logger.exception("verify_unit_coverage raised; coverage left unconfirmed")
            verdicts = None
        if verdicts is None:
            critic_gap = ("unit-test coverage check could not run, so no case is counted as covered"
                          + (" and no unit_test_gap was re-checked against the other tests" if gap_items else ""))
        if surviving:
            demoted += apply_coverage_verdicts(surviving, verdicts, test_sources, suites)
        if gap_items:
            apply_gap_verdicts(gap_items, verdicts, test_sources, suites, gap_report)
    if gap_report:
        logger.info("evidence: rule AP re-checked %d unit_test_gap(s)", len(gap_report))
    if demoted:
        logger.info("evidence: %d covered_by_unit_test claim(s) reverted: %s",
                    len(demoted), [d["case_id"] for d in demoted])

    prs = [p for p in ((dev_info or {}).get("pull_requests") or []) if isinstance(p, dict)]
    # One target per code repo, each with its own merge commit and platform
    # (src/app/build_targets.py). The newest merge across every repo used to
    # stand for all of them, which put an iOS commit in a backend's deploy
    # check, and every check asked for an image whether or not one existed.
    targets = build_targets(prs, repo_evidence, deploy_state,
                            (deployments or {}).get("deployments_repos") or [])
    # Rule Z: the build check is written once, at the top of the plan; each
    # case that needs a running build says "Precondition: Build check passed".
    top: dict = {}
    deploy_checks_added = enforce_deploy_precondition(test_plan, targets=targets, when=when, top=top)
    # Rule N: steps that need an orientation, device or entitlement the app
    # does not ship with are marked where they stand (platform_capabilities).
    from ..build_targets import gate_sentence
    from ..platform_capabilities import flag_unsupported_steps

    platform_not_applicable = flag_unsupported_steps(test_plan, targets)
    # Rule AJ: log-reading steps name the deployment that serves the case, and
    # every build-check line is re-checked against the hosts the cases call
    # (src/app/deployment_roles.py). Marks in place; step numbers never move.
    from ..deployment_roles import check_log_steps, verify_build_check

    log_steps = check_log_steps(test_plan, targets)
    build_check_targeting = verify_build_check(test_plan, top, targets)
    # The build gate, once per repo, at the top of the plan: which PR is this
    # ticket's change and at which commit, or the open question when no PR
    # names the ticket. Cases that need no running build carry no check step.
    for t in targets:
        gate = gate_sentence(t)
        if gate:
            findings.append({"kind": "build_gate", "finding": f"{t['repo']}: {gate}",
                             "evidence": "", "repo": t["repo"]})

    repos = [t["repo"] for t in targets]
    deployment = build_deployment_status(deploy_state, claims.get("deployment_status"), repos, when,
                                         targets=targets, comments=comments)
    gaps = build_acceptance_gaps(requirements, claims.get("requirement_check"))

    return {
        "deployment_status": deployment,
        "deploy_context": deploy_context(deploy_state, prs, comments, when),
        "acceptance_gaps": gaps,
        "build_and_ci": findings,
        "coverage_reverted": demoted,
        "deploy_checks_added": deploy_checks_added,
        "build_check": top.get("build_check"),
        "build_targets": [{"repo": t["repo"], "commit": t["commit"], "platform": t["platform"],
                           "app_version": (t.get("app") or {}).get("version"),
                           "gate": t.get("gate"), "capabilities": t.get("capabilities")}
                          for t in targets],
        "platform_not_applicable": platform_not_applicable,
        "deployment_targeting": _deployment_targeting(targets, log_steps, build_check_targeting),
        "critic_gap": critic_gap,
        "unit_test_gap_recheck": gap_report,
        "lockfile_rechecked": lockfile_rechecked,
    }


def deploy_context(deploy_state: list[dict] | None, prs: list[dict], comments: list[dict] | None,
                   when: str) -> dict:
    """What the re-check needs to hold a case's deployment block to a
    deployment read (rule AF, src/app/deployed_env_checks.release_deploy_blocks)."""
    from ..evidence_checks import comment_dates

    entries = []
    for e in deploy_state or []:
        inc = [p.get("included") for p in e.get("prs") or []]
        entries.append({"repo": e.get("repo"), "env": e.get("env"), "tag": e.get("tag"),
                        "source": e.get("source"), "error": e.get("error"), "ships": e.get("ships"),
                        "source_commit": e.get("source_commit"),
                        "included": None if not inc or None in inc else all(inc)})
    merges = [{"number": p.get("number"), "merged_at": p.get("merged_at"), "sha": p.get("merge_commit_sha")}
              for p in prs if (p.get("status") or "").upper() == "MERGED" and p.get("merged_at")]
    return {"entries": entries, "merges": merges, "comment_dates": comment_dates(comments), "when": when}


def _deployment_targeting(targets: list[dict], log_steps: list[dict], verified: dict) -> dict | None:
    """Provenance for rule AJ: each deployment's role and what the checks did."""
    roles = [{"repo": t["repo"], "env": d.get("env"), "source": d.get("source"), "tag": d.get("tag"),
              "role": d.get("role"), "hosts": d.get("hosts") or [], "signals": d.get("signals") or []}
             for t in targets for d in t.get("deploy") or [] if d.get("role")]
    if not roles and not log_steps and not verified.get("downgraded"):
        return None
    return {"deployments": roles, "log_steps": log_steps, "build_check": verified}
