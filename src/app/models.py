"""
Data models for the Jira Test Plan Bot.

This module contains all Pydantic and dataclass models used throughout the application.
"""

import functools
import re
from dataclasses import dataclass, field
from typing import Annotated, Literal

from pydantic import BaseModel, BeforeValidator, Field, StrictBool, field_validator

from .human_signoff import clean_tested_by


# Who checked the hand-tested box: a one-line display name, or None.
TestedBy = Annotated[str | None, BeforeValidator(clean_tested_by)]


# Canonical Loom share-URL pattern. Used both to validate tester input on
# `WorkflowActionRequest.loom_urls` / `pr_loom_urls` and to scrape URLs out
# of merged-PR descriptions in workflow_routes. Kept here as the single
# source of truth so the two callers can't drift.
LOOM_URL_RE = re.compile(
    r"https?://(?:www\.)?loom\.com/share/[A-Za-z0-9_-]+",
    re.IGNORECASE,
)


@functools.lru_cache(maxsize=8)
def _compile_video_url_re(prefixes: tuple[str, ...]) -> re.Pattern[str]:
    alternatives = [r"(?:www\.)?loom\.com/share/"]
    for prefix in prefixes:
        bare = re.sub(r"^https?://", "", prefix.strip(), flags=re.IGNORECASE)
        if bare:
            alternatives.append(re.escape(bare))
    return re.compile(
        r"https?://(?:" + "|".join(alternatives) + r")[A-Za-z0-9_-]+",
        re.IGNORECASE,
    )


def video_url_re() -> re.Pattern[str]:
    """Loom share URLs plus any host in settings.pr_video_url_prefixes.

    Read at call time rather than import time so a settings override (tests,
    a reloaded .env) takes effect without re-importing this module.
    """
    from .config import settings

    return _compile_video_url_re(tuple(settings.pr_video_url_prefixes or ()))


# ============================================================================
# Jira-related models
# ============================================================================


@dataclass
class DescriptionAnalysis:
    """Concrete gaps a QA reader would have to chase down before testing."""

    has_description: bool
    gaps: list[str]
    char_count: int
    word_count: int


@dataclass
class Commit:
    """Represents a commit linked to a Jira issue."""

    message: str
    author: str | None = None
    date: str | None = None
    url: str | None = None


@dataclass
class FileChange:
    """Represents a file change in a pull request."""

    filename: str
    status: str  # "added", "modified", "removed", "renamed"
    additions: int
    deletions: int
    changes: int
    patch: str | None = None  # Diff patch for runtime source files (config/tooling excluded)
    # The whole file at the PR's head commit, when full-file grounding is on.
    full_content: str | None = None


@dataclass
class PRComment:
    """Represents a comment on a pull request."""

    author: str
    body: str
    created_at: str
    comment_type: str  # "conversation" or "review_comment"


@dataclass
class PullRequest:
    """Represents a pull request linked to a Jira issue."""

    title: str
    status: str
    url: str | None = None
    source_branch: str | None = None
    destination_branch: str | None = None
    repository: str | None = None  # e.g. "owner/repo" extracted from URL
    author: str | None = None  # PR author (GitHub login or Jira display name)
    # GitHub enrichment (Phase 3a)
    github_description: str | None = None
    files_changed: list[FileChange] | None = None
    total_additions: int | None = None
    total_deletions: int | None = None
    comments: list[PRComment] | None = None
    merged_at: str | None = None  # ISO 8601 timestamp from GitHub, populated only for merged PRs
    # Tip commit of the PR branch, from GitHub. Recorded as run provenance so a
    # reader can tell which revision the plan's cases were written against.
    head_sha: str | None = None
    # The commit a merged PR landed as. A squash merge's branch commits are
    # never ancestors of a release build; this one is (see deploy_state.py).
    merge_commit_sha: str | None = None
    # The base-branch commit the PR was opened against (rule T: "before" code).
    base_sha: str | None = None
    number: int | None = None  # GitHub PR number
    # GitHub was asked for this PR's diff and could not answer. Without it the
    # PR arrives with no files_changed, which downstream reads as "the diff is
    # empty" — and a grounding critic then concludes the code does not
    # implement the behaviour under test. A PR we could not read is not a PR
    # that changed nothing.
    github_enrichment_failed: bool = False


@dataclass
class RepositoryContext:
    """Repository documentation and context for test plan generation."""

    readme_content: str | None = None
    test_examples: list[str] | None = None  # Paths to example test files
    # Contents of a few existing unit/spec files so the planner can flag test
    # cases that are already covered by automated tests. Each entry:
    # {"path": "src/foo.test.ts", "content": "<source, truncated>"}.
    unit_test_sources: list[dict] | None = None
    testid_reference: str | None = None     # Auto-generated testID map (from .agents/skills/simulator-testing/references/testid-reference.md)
    screen_guide: str | None = None         # Screen navigation guide (from .agents/skills/simulator-testing/references/screen-guide.md)


@dataclass
class FigmaFrame:
    """Represents a frame or page in a Figma file."""

    name: str
    type: str  # "FRAME", "COMPONENT", "PAGE", etc.
    node_id: str | None = None
    description: str | None = None


@dataclass
class FigmaComponent:
    """Represents a component in a Figma file."""

    name: str
    description: str | None
    component_set_name: str | None = None  # For variants


@dataclass
class FigmaContext:
    """Figma design context for test plan generation."""

    file_name: str
    file_key: str
    last_modified: str | None = None
    frames: list[FigmaFrame] | None = None  # Top-level frames/pages
    components: list[FigmaComponent] | None = None  # Reusable components
    version: str | None = None  # File version info
    # The frame(s) the ticket's link pointed at (``node-id``), colon form. None
    # for a whole-file read. Only these subtrees were fetched.
    node_ids: list[str] | None = None
    node_name: str | None = None  # name of the linked frame, when one was


@dataclass
class DevelopmentInfo:
    """Development information (commits, PRs, branches) for a Jira issue."""

    commits: list[Commit]
    pull_requests: list[PullRequest]
    branches: list[str]
    repository_context: RepositoryContext | None = None  # Repository documentation
    figma_context: FigmaContext | None = None  # Figma design context


@dataclass
class JiraComment:
    """Represents a comment on a Jira issue."""

    author: str
    body: str  # Plain text extracted from ADF
    created: str
    updated: str | None = None
    author_account_id: str | None = None  # For ADF mention nodes
    # Jira's comment id. The plan cites a testing note by it, so a case that
    # reused a note's steps can say which note — and a note no case used can
    # be named (see src/app/evidence_checks.py).
    id: str | None = None


@dataclass
class Attachment:
    """Represents an attachment on a Jira issue."""

    filename: str
    mime_type: str
    size: int  # bytes
    url: str
    thumbnail_url: str | None = None
    # ISO-8601 from Jira. A screenshot is evidence, and evidence has a date:
    # without this there is no way to tell a mockup attached at grooming from
    # the failure screenshot a tester attached when they bounced the ticket.
    created: str | None = None


@dataclass
class ParentIssue:
    """Represents the parent issue of a sub-task with design resources."""

    key: str
    summary: str
    description: str | None
    issue_type: str
    labels: list[str]
    attachments: list[Attachment] | None = None  # Images from parent ticket
    figma_context: FigmaContext | None = None    # Figma designs from parent ticket
    # See JiraIssue.figma_status. Set whenever the parent's description links
    # a design, read or not.
    figma_status: dict | None = None


@dataclass
class ChildIssue:
    """A direct child (sub-task / story under an Epic) of the current ticket.

    Lightweight by design: enough for the LLM to understand each child's
    scope when writing an integration-focused parent test plan, without
    pulling per-child PR diffs or attachments (those live with the child's
    own test plan).
    """

    key: str
    summary: str
    description: str | None
    issue_type: str
    status: str | None = None
    status_category: str | None = None
    # Acceptance criteria parsed out of the child's description. Surfaced
    # structurally so the parent test plan can enumerate every per-subtask AC
    # as a discrete test, rather than relying on a truncated description blob
    # that may have cut the enumerated entry-point / surface list.
    acceptance_criteria: list[str] | None = None


@dataclass
class LinkedIssue:
    """Represents a linked issue (blocks, is blocked by, etc.)."""

    key: str
    summary: str
    description: str | None
    issue_type: str
    link_type: str  # "blocks", "is_blocked_by", "causes", "is_caused_by", etc.
    status: str | None = None  # Current status of the linked issue


@dataclass
class LinkedIssues:
    """Container for all linked issues, organized by link type."""

    blocks: list[LinkedIssue] | None = None  # Issues this ticket blocks
    blocked_by: list[LinkedIssue] | None = None  # Issues blocking this ticket
    causes: list[LinkedIssue] | None = None  # Issues this ticket causes
    caused_by: list[LinkedIssue] | None = None  # Issues that caused this ticket


@dataclass
class EpicChildSummary:
    """Lightweight summary of a child ticket under an Epic."""

    key: str
    summary: str
    issue_type: str
    status: str | None = None
    status_category: str | None = None
    parent_key: str | None = None
    # Set only while the project runs a sprint now (JiraClient.project_sprint_mode):
    # True if the issue is in the active sprint, False if not. None for Kanban
    # projects, Scrum projects between sprints, and projects that moved off Scrum.
    in_active_sprint: bool | None = None
    assignee_name: str | None = None
    assignee_account_id: str | None = None
    assignee_avatar_url: str | None = None


@dataclass
class SlackMessage:
    """A single Slack message resolved from a permalink in a Jira ticket."""

    url: str
    channel_id: str
    ts: str
    author: str | None
    text: str
    thread_ts: str | None = None


@dataclass
class BounceEvent:
    """A backward status transition (e.g. UAT/QA → To Do) detected in the ticket's changelog.

    These flag regression-prone moments — the ticket reached an advanced workflow state
    and was then sent back, usually because something didn't work. The `reason` is the
    body of the Jira comment closest in time to the transition (best-effort).
    """

    from_status: str
    to_status: str
    timestamp: str  # ISO-8601 from Jira changelog
    author: str | None = None  # Who performed the transition
    reason: str | None = None  # Nearest-in-time comment body, truncated


@dataclass
class JiraIssue:
    """Represents a Jira issue with extracted data."""

    key: str
    summary: str
    description: str | None
    description_analysis: DescriptionAnalysis
    labels: list[str]
    issue_type: str
    assignee: str | None = None  # Current Jira assignee display name
    assignee_account_id: str | None = None  # For ADF mention nodes
    assignee_history: list[str] | None = None  # All unique people ever assigned (from changelog)
    # Parallel to assignee_history; same length, same order. None when the
    # changelog item didn't carry an accountId (e.g. anonymized older changes).
    assignee_history_account_ids: list[str | None] | None = None
    development_info: DevelopmentInfo | None = None
    # True when Jira's dev-status endpoint never answered, so a None
    # `development_info` means "we couldn't look", not "there is nothing".
    # Only the second of those may be reported as "no implementation found".
    dev_status_unavailable: bool = False
    # The ticket linked a design and we could not read it — an expired token,
    # a rate limit, a file we lack access to. Distinct from "no design was
    # linked": one means the plan cannot check visual fidelity and should say
    # so, the other means there was nothing to check.
    figma_unavailable: bool = False
    # What happened to the linked design, so a run can record it:
    # {"linked": bool, "included": bool, "reason": str | None,
    #  "source": "live" | "cache" | "stale_cache" | None, "where": "ticket" | "parent"}.
    # ``reason`` says why a linked design is missing: rate_limited, no_access,
    # no_token, auth_failed, error, bad_url. None when nothing was linked.
    figma_status: dict | None = None
    # The comment fetch failed. An empty comment list and a comment list we
    # could not read arrive the same way otherwise, and a bounce reason or a
    # reproduction step living in a comment we never saw is exactly the
    # context whose absence a plan must not present as its absence.
    comments_unavailable: bool = False
    attachments: list[Attachment] | None = None
    comments: list[JiraComment] | None = None  # Filtered testing-related comments
    parent: ParentIssue | None = None  # Parent ticket context with design resources
    # Direct children (sub-tasks / Epic children). Populated for parent tickets
    # so the test-plan prompt can write integration-focused coverage rather than
    # treating the ticket as a leaf.
    children: list[ChildIssue] | None = None
    linked_issues: LinkedIssues | None = None  # Linked tickets (blocks, blocked by, etc.)
    # Keys of every ticket this one has a Jira issue link to, any link type
    # ("relates to", "duplicates", "clones" as well as blocks/causes). Not sent
    # to the model; the watcher reads it to plan related tickets together.
    link_keys: list[str] | None = None
    status: str | None = None  # Workflow status name (e.g. "To Do", "In Progress", "In Testing", "Done")
    status_category: str | None = None  # Stable category key: "new" | "indeterminate" | "done"
    bounce_history: list[BounceEvent] | None = None  # Detected QA/UAT → ToDo regressions
    # Story Points value from Jira's story-points custom field. Only set for
    # sized Stories; other issue types leave it None so the UI can suppress the chip.
    story_points: float | None = None


# ============================================================================
# LLM-related models
# ============================================================================


@dataclass
class TestPlan:
    """Structured test plan output from LLM."""

    happy_path: list[dict]
    edge_cases: list[dict]
    regression_checklist: list[str]
    integration_tests: list[dict] | None = None  # New: Optional integration tests
    # API-level security negative cases, emitted when the DIFF touches a risky
    # surface (router/route, auth/middleware, upload/media, share or capability
    # link, WebSocket/streaming route, vendor/AI call) — see
    # src/app/security_surfaces.py. Deliberately not driven by the AC: an AC
    # describes the intended user, which is why SK-2702's `preview=true`
    # escalation had no case in any plan written for the procedure that shipped
    # it. Each case carries `persona` and `request` on top of the usual case
    # fields, and one case is one (persona x protocol) cell — collapsing them is
    # the defect this section exists to prevent.
    security_negative_tests: list[dict] | None = None
    # Multi-ticket only: ACs from older tickets that were overridden by a newer
    # ticket's AC about the same observable behaviour. Each entry:
    # {"loser_id": "SK-2138-AC3", "winner_id": "SK-2194-AC1", "reason": "..."}
    superseded_acs: list[dict] | None = None
    # UI elements the LLM referenced in test steps but couldn't verify against
    # the PR diff or testID reference. Lets the reviewer spot tests that lean
    # on the AC's English description even though the actual code doesn't add
    # the named button/modal/field. Each entry:
    # {"ac_id": "SK-2138-AC5", "missing_element": "Edit button on popover",
    #  "explanation": "Searched the bulk-fill diff and testID reference; no
    #  control matching 'Edit' was found."}
    grounding_warnings: list[dict] | None = None
    # Provenance from the regression-grounding critic, which is the only pass
    # that looks at `regression_checklist` (the other four critics iterate the
    # three structured sections). Kept separate from `grounding_warnings`
    # because those are keyed to an `ac_id` + case title and render as per-case
    # "Unverified UI" badges; a checklist line has neither, and a narrowed line
    # has been corrected rather than left in doubt. One entry per line the
    # critic acted on — never one per line in the section. Each entry:
    # {"line_index": 4, "status": "narrowed" | "unchecked",
    #  "original": "Text, Print and Download share options still work…",
    #  "rewritten": "The Print or Download share option still works…",
    #  "explanation": "Regression critic: ShareOptionsSheet.tsx builds exactly
    #  PDF / PDF & Audio Walkthrough / Print or Download.",
    #  "source": "critic_regression", "severity": "info"}
    regression_grounding_notes: list[dict] | None = None
    # Cross-project mode only. Echoes the seam catalog the LLM was given so
    # the UI can render the producer/consumer pairs the plan covers. Shape:
    # {"verified_seams": [...], "suspected_seams": [...], "repos": [...]}.
    cross_project_summary: dict | None = None
    # How hard this ticket is for a UAT tester to even get to the point of
    # testing it: "low" | "medium" | "high". Drives whether the UI surfaces a
    # prominent "needs a walkthrough" banner and nudges the planner to attach a
    # Loom/screenshot before posting. Grounded in cross-project seams, grounding
    # warnings, linked-issue count, and manual-verification flags.
    # Gaps found while reading the code that would break the ticket's stated
    # goal even though no test case covers them (missing config a consumer
    # needs, docs publishing the wrong endpoint, an env var added in one repo
    # but not its mirror). Kept OUT of the case lists on purpose: a gap is not
    # something QA can mark pass or fail. Each entry:
    # {"gap": "...", "impact": "...", "evidence": "infra/staging/x.yaml:18"}
    risks_and_gaps: list[dict] | None = None
    # Rule AV: 0-4 places where code the generator read contradicts or narrows
    # what the ticket says (flag off by default, mobile-only build, missing
    # route, AC already implemented). Rendered as a table at the top of the
    # plan; outside every case section, so never part of the progress key.
    # Each: {"jira_says", "code_shows", "code_source", "qa_impact", "kind"?}.
    # See src/app/code_ticket_disagreements.py.
    code_ticket_disagreements: list[dict] | None = None
    # Rule L: behaviour the generator concluded no tester can produce in the
    # product (a defensive branch, an input no caller sends). Not cases — a
    # tester cannot grade them — so case_disposition.route_out_of_uat merges
    # them into the plan's "verify by code review / unit test" list. Each:
    # {"title", "why_not_uat", "what_to_verify", "suggested_test", "code_refs"}
    code_review_checks: list[dict] | None = None
    # n38: the product's authz-pair routes and open items to re-check, from the
    # local authz targets file (src/app/security_exploratory.py). Outside the
    # progress key like code_review_checks: no case id, nothing a tester marks;
    # results are recorded on the UAT run by `testplan authz-check`.
    security_exploratory: list[dict] | None = None
    # Rule Z: setup several cases share, written once ({"id": "S1", "text"}).
    # The generator writes some; plan_recheck.hoist_shared_preconditions moves
    # identical precondition sentences repeated across cases here too.
    shared_preconditions: list[dict] | None = None
    # Rule AD: what sits in front of the service and how it runs, per target
    # environment ({"environment", "in_front", "replicas", "state": [{"what",
    # "scope": "per_pod"|"shared"|"unknown", "source"}], …}). Counts and limits
    # in cases are checked against it (src/app/deployed_env_checks.py).
    environment_topology: list[dict] | None = None
    # The model's answers to evidence rules A, B and E — ``requirement_check``,
    # ``deployment_status`` and ``note_disagreements`` — kept as it returned
    # them. Never shown as is: evidence_checks turns them into the plan's
    # Acceptance gaps, deployment banner and note report, after checking them.
    evidence_claims: dict | None = None
    uat_complexity: str | None = None
    # One short, non-technical sentence (or two) for a UAT tester who skims and
    # won't read the full plan: what observably changed + where to click to see
    # it. Shape: {"reason": "why it's complex", "summary": "plain how-to-see-it"}.
    how_to_see_it: dict | None = None
    # The model's own answer to "is this ticket copy-only?", present only when
    # a COPY-ONLY TICKET RULE block was in the prompt (see src/app/copy_only.py).
    # Carries the verdict either way — "not_copy_only" with a rationale is a
    # result, not a non-answer. When the verdict is copy_only it also carries
    # the variant count the case budget is derived from, which is what lets
    # `copy_only.audit_plan_shape` check the budget the model claimed to apply
    # against the plan it actually emitted. Shape:
    # {"verdict": "copy_only", "variant_count": 3, "variants": [...],
    #  "rationale": "...", "unreachable_variants": ["..."]}
    copy_only: dict | None = None
    # The exact user content the generator was sent (ticket, ACs, diffs, read
    # files, images). Never saved or shown: rule AU's second-model review reads
    # it so the reviewer judges the plan on the generator's own sources.
    source_content: list | None = field(default=None, repr=False, compare=False)


# ============================================================================
# Bug Lens models
# ============================================================================


@dataclass
class BugAnalysis:
    """Structured bug analysis output from LLM (Jira Bug Lens)."""

    bug_summary: str                # Plain-English explanation of what the bug is
    root_cause: str | None          # What in the code caused it
    fix_status: str                 # "not_fixed" | "in_testing" | "fixed"
    fix_explanation: str | None     # What the fix did (from diff); None if not yet fixed
    regression_tests: list[str]     # Concrete test cases to prevent this bug recurring
    similar_patterns: list[str]     # Classes of similar bugs to watch for
    fix_complexity: str | None      # "trivial" | "moderate" | "complex" | "architectural"; None if fixed
    fix_effort_estimate: str | None # e.g. "2–4 hours", "1–2 days"; None if fixed
    fix_complexity_reasoning: str | None  # Why this complexity level was chosen; None if fixed
    affected_flow: list[str] | None = None  # Numbered steps tracing the end-to-end path to the bug
    scope_of_impact: list[str] | None = None  # Other features/callers broken by the same issue
    why_tests_miss: str | None = None  # Why existing tests don't catch this bug
    is_regression: bool | None = None  # True if bug was previously working and then broke
    regression_introduced_by: str | None = None  # PR or commit that introduced the regression
    assumptions: list[str] | None = None  # Inferences the model made that aren't directly grounded in evidence
    open_questions: list[str] | None = None  # Ambiguities a human should resolve before estimating/fixing
    suspect_symbols: list[str] | None = None  # Symbols (component/function/class names) the LLM flagged for code search
    code_evidence: list[dict] | None = None  # Deterministic grep results for suspect_symbols — each entry: {suspect, repo, usages: [{path, ref, snippet}], notes}
    suspect_locations: list[dict] | None = None  # {path, line, symbol?} anchors the LLM extracted from diffs/fetched files — used as blame targets
    blame_evidence: list[dict] | None = None  # Deterministic git-blame results for suspect_locations — each entry: {path, line, symbol, repo, commit_sha, commit_short, commit_message, commit_date, author, pr_number, pr_title, pr_url}


# ============================================================================
# API request/response models
# ============================================================================


class GenerateTestPlanRequest(BaseModel):
    """Request body for generating test plans."""

    ticket_key: str
    summary: str
    description: str | None = None
    issue_type: str
    testing_context: dict = {}
    development_info: dict | None = None
    image_urls: list[str] | None = None  # URLs of images to download and analyze
    comments: list[dict] | None = None  # Filtered testing-related Jira comments
    parent_info: dict | None = None  # Parent ticket context (key, summary, description, resources)
    # Direct subtasks/Epic children of this ticket. When present, the prompt
    # treats this ticket as a parent and writes integration-focused coverage.
    child_info: list[dict] | None = None
    linked_info: dict | None = None  # Linked issues (blocks, blocked_by, causes, caused_by)
    bounce_history: list[dict] | None = None  # Prior QA/UAT bounce-back events with reasons
    # Current Jira assignee (display name). Rule AT names the PR author as the
    # owner of a prod remediation, and falls back to this.
    assignee: str | None = None
    # See JiraIssue.dev_status_unavailable — carried on the request so a
    # server-side generate and a browser generate make the same call.
    dev_status_unavailable: bool = False
    # See JiraIssue.figma_unavailable.
    figma_unavailable: bool = False
    # See JiraIssue.figma_status. None from a browser payload that predates it.
    figma_status: dict | None = None
    # See JiraIssue.comments_unavailable.
    comments_unavailable: bool = False
    # n57: the doc links that made the watcher plan this PR-less ticket as
    # doc-only (doc_deliverable). None from a browser payload; plan_service
    # then derives them from the summary, description and comments.
    doc_links: list[str] | None = None


class TicketInput(BaseModel):
    """Individual ticket data for multi-ticket test plan generation."""

    ticket_key: str
    summary: str
    description: str | None = None
    issue_type: str
    testing_context: dict = {}
    development_info: dict | None = None
    image_urls: list[str] | None = None
    comments: list[dict] | None = None
    parent_info: dict | None = None
    child_info: list[dict] | None = None
    linked_info: dict | None = None
    bounce_history: list[dict] | None = None
    assignee: str | None = None  # see GenerateTestPlanRequest.assignee (rule AT)
    dev_status_unavailable: bool = False
    figma_unavailable: bool = False
    figma_status: dict | None = None
    comments_unavailable: bool = False


class MultiTicketGenerateRequest(BaseModel):
    """Request body for generating a unified test plan from multiple related tickets."""

    tickets: list[TicketInput]


class PostPlanRequest(BaseModel):
    """Request body for posting a generated plan to the tickets it covers.

    ``ticket_keys`` is the tester's selection, not a declaration of scope. The
    server decides whether this is a batch, from how many keys arrive and which
    of them the plan's run recorded as the host. A client that got that wrong
    would post a multi-ticket plan into a ticket's own plan slot and overwrite
    the plan written for that ticket alone, which is the failure this endpoint
    exists to prevent.
    """

    ticket_keys: list[str]
    comment_text: str
    # The plan's DB id, when it has one. Carries two things the server cannot
    # infer from the text: which version is being posted, and which ticket the
    # run chose to host the batch comment.
    plan_id: int | None = None


class PostCommentRequest(BaseModel):
    """Request body for posting a comment to Jira."""

    issue_key: str
    comment_text: str
    # When the comment is a generated test plan, the frontend passes the plan's
    # DB id so the server can record this version as the one currently live in
    # Jira and clear that mark from superseded versions of the same ticket.
    plan_id: int | None = None


class WalkthroughScreenshotRef(BaseModel):
    """A single already-uploaded walkthrough screenshot the client wants to
    keep. Carried in :class:`WalkthroughUpdateRequest.existing_screenshots`.
    ``url`` is the Jira content URL returned by the attachment endpoint;
    ``filename`` is the original file name (rendered as a fallback
    ``📷 <filename>`` callout when inline rendering is unavailable);
    ``media_id`` is the Atlassian media-services UUID used to render the
    screenshot inline in the Pass-to-UAT comment. Legacy rows saved
    before inline rendering shipped have ``media_id=None``; the workflow
    route re-resolves the UUID from the content URL at comment time."""

    url: str
    filename: str | None = None
    media_id: str | None = None


class WalkthroughUpdateRequest(BaseModel):
    """JSON payload part of the multipart walkthrough save.

    New screenshots are attached as multipart ``screenshots[]`` files (each
    uploaded to Jira on save). The JSON carries the text fields plus
    ``existing_screenshots`` — the subset of previously-uploaded screenshots
    the client wants to keep. The server writes the walkthrough's stored
    list as ``existing_screenshots ++ newly_uploaded``, so anything the
    client omitted is dropped from the walkthrough (the Jira attachment
    itself stays on the ticket).
    """

    loom_url: str | None = None
    notes: str | None = None
    existing_screenshots: list[WalkthroughScreenshotRef] = Field(default_factory=list)


class AdoptPlanRequest(BaseModel):
    """Request body for adopting a plan that exists only as a Jira comment.

    ``confirm`` defaults to False so the default call is a dry run: it reports
    the parsed section counts and the progress key adoption would produce,
    without writing. A wrong count silently produces a key the UI never polls,
    so it is made visible before it can be persisted.
    """

    # The comment to adopt. Omitted, the newest comment carrying the generated
    # test-plan marker is used.
    comment_id: str | None = None
    confirm: bool = False


class TestPlanProgressUpdateRequest(BaseModel):
    """Request body for saving a ticket's shared test-plan progress: the full set
    of checked test-case ids (e.g. ["happy_path:0", "edge_cases:2"]). The client
    sends the complete set each save, so the stored value is replaced wholesale.

    ``actor`` says who produced the marks this save adds or clears:
    ``local_runner`` (qa-runner's ``mark-passed.sh``), ``swarm`` (Swarm's
    results, entered by the person who received them) or ``human`` (a person,
    as ``QA_ACTOR_EMAIL``). Omitted, the marks are ``legacy_unknown``: this
    route cannot tell a person from a script, and it never guesses."""

    checked_ids: list[str] = []
    actor: Literal["local_runner", "swarm", "human"] | None = None


class CaseResultRequest(BaseModel):
    """One tick or untick from the checklist: the case id printed beside the
    case, and whether it is now passed or cleared."""

    case_id: str
    status: Literal["passed", "cleared"]


class MarkCarryOverRequest(BaseModel):
    """Request body for carrying QA marks across a regeneration.

    ``ids`` are ids in the *new* plan's space — the targets the tester confirmed,
    not the old ids they came from. The server unions them into the new plan's
    progress and refuses any id that names no case, so a carry-over can never
    write a check that nothing renders."""

    ids: list[str] = []


class TicketHoldRequest(BaseModel):
    """Request body for putting a ticket on QA hold.

    ``reason`` must be one of the canonical codes in HOLD_REASONS; ``note`` is
    optional detail, and is what makes the ``other`` reason readable.
    """

    reason: str
    note: str | None = None


class WorkflowActionRequest(BaseModel):
    """Optional payload for /issue/{key}/workflow/{action}.

    `pass-to-uat` reads loom_urls + summary + environments; `fail-to-todo`
    reads reason (required for the comment to be posted) + loom_urls.
    All fields are optional at the schema level; the per-action handlers
    decide what's needed before posting. Image attachments are uploaded
    as multipart `images[]` files alongside this JSON payload — the
    endpoint uploads them to Jira and inlines the resulting attachment
    IDs in the comment.
    """

    loom_urls: list[str] | None = None
    # Loom URLs harvested from the description of merged PRs linked to
    # this ticket. Kept separate from `loom_urls` so the pass comment can
    # label them as coming from the PR rather than the tester's own
    # walkthrough.
    pr_loom_urls: list[str] | None = None
    # GitHub-hosted image URLs scraped from the same merged-PR descriptions.
    # On pass-to-uat the server downloads each selected URL (auth-gated
    # against private repos), uploads it as a Jira attachment, and inlines
    # it alongside tester-uploaded screenshots — so the QA comment shows a
    # thumbnail instead of a dead link. The validator restricts these to a
    # short whitelist of GitHub hosts to prevent the endpoint being used
    # as an open SSRF surface via the /pr-image-proxy sibling endpoint.
    pr_image_urls: list[str] | None = None
    summary: str | None = None
    environments: list[str] | None = None
    reason: str | None = None
    # Optional list of Jira accountIds to @mention in the comment body.
    mention_account_ids: list[str] | None = None
    # When true, after the primary issue transitions, cascade the same
    # transition (matched by target status name) to every direct subtask.
    # Subtasks whose workflow has no matching transition are skipped silently.
    cascade_to_subtasks: bool = False
    # Pass-to-UAT only: acknowledge that this ticket is high-complexity for
    # UAT and has no saved walkthrough, and hand off anyway. The server
    # rejects the request without this flag unless the form supplies a Loom
    # / image or the saved walkthrough already stands the gate down.
    override_missing_walkthrough: bool = False
    # Why there is no walkthrough. Required with the override (the gate
    # answers 422 `override_reason_required` without it) and printed in the
    # pass comment as "No walkthrough video: <reason>", so a skipped video is
    # always explained on the ticket (audit 2026-11-30: 0 of 15 passes had one).
    override_reason: str | None = None
    # Pass-to-UAT only: proceed although the deploy check warns that a repo's
    # fix is not on (or could not be confirmed on) the environments in
    # `environments`. The server answers 409 `deploy_unconfirmed` without it;
    # with it, the choice is recorded with who and when and the pass comment
    # carries one line saying so. `override_deploy_reason` is optional.
    override_deploy_check: bool = False
    override_deploy_reason: str | None = None
    human_tested: StrictBool = False
    human_tested_by: TestedBy = None
    human_tested_by_account_id: str | None = Field(default=None, max_length=128)
    # Manual assignee override for pass-to-uat / fail-to-*. When the form
    # sends `assignee_override_set=True`, the route skips its auto-pick
    # (prior assignee → top PR contributor → unassigned) and uses
    # `assignee_override_account_id` verbatim. Null accountId means
    # "unassign". `assignee_override_display_name` is passed through purely
    # so the response's `assigned_to` label matches the pill the tester
    # clicked — the server never re-resolves it against Jira.
    assignee_override_set: bool = False
    assignee_override_account_id: str | None = None
    assignee_override_display_name: str | None = None

    @field_validator("loom_urls", "pr_loom_urls")
    @classmethod
    def _validate_loom_urls(cls, value: list[str] | None) -> list[str] | None:
        if not value:
            return value
        for raw in value:
            if not isinstance(raw, str):
                raise ValueError("Loom URLs must be strings")
            trimmed = raw.strip()
            if not trimmed:
                # Blank/whitespace entries get dropped downstream by
                # _normalize_url_list; no reason to reject the whole payload.
                continue
            if not video_url_re().fullmatch(trimmed):
                raise ValueError(
                    f"{trimmed!r} is not a valid Loom share URL "
                    f"(expected https://www.loom.com/share/… or a host in "
                    f"PR_VIDEO_URL_PREFIXES)"
                )
        return value

    @field_validator("pr_image_urls")
    @classmethod
    def _validate_pr_image_urls(cls, value: list[str] | None) -> list[str] | None:
        """Restrict PR-image URLs to a small set of trusted GitHub hosts.

        The proxy endpoint fetches these server-side with the GitHub token,
        so anything that gets through this validator is effectively an
        outbound URL our token can be used against. Keeping the whitelist
        tight (the same hosts that harvest_pr_images matches) closes the
        door on a client using this field as an SSRF surface.
        """
        if not value:
            return value
        from urllib.parse import urlparse

        # Duplicated from workflow_routes.PR_IMAGE_ALLOWED_HOSTS to keep
        # models importable without pulling in the routes module. Only
        # four hosts — cheap to keep in sync by hand; any drift is caught
        # by the endpoint's own guard on the fetch side.
        allowed = {
            "github.com",
            "user-images.githubusercontent.com",
            "private-user-images.githubusercontent.com",
            "camo.githubusercontent.com",
        }
        for raw in value:
            if not isinstance(raw, str):
                raise ValueError("PR image URLs must be strings")
            trimmed = raw.strip()
            if not trimmed:
                continue
            parsed = urlparse(trimmed)
            if parsed.scheme not in ("http", "https") or parsed.hostname not in allowed:
                raise ValueError(
                    f"{trimmed!r} is not an accepted GitHub image host"
                )
        return value


class BugAnalysisRequest(BaseModel):
    """Request body for analyzing a single bug ticket (Jira Bug Lens)."""

    ticket_key: str
    summary: str
    description: str | None = None
    issue_type: str
    development_info: dict | None = None
    comments: list[dict] | None = None
    parent_info: dict | None = None
    linked_info: dict | None = None
    status: str | None = None
    status_category: str | None = None


class MultiBugAnalysisRequest(BaseModel):
    """Request body for analyzing multiple bug tickets together (Jira Bug Lens)."""

    tickets: list[BugAnalysisRequest]
