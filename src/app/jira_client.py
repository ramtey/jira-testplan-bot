import asyncio
import base64
import json
import logging
import re
import time
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from enum import Enum
from typing import NamedTuple

import httpx

from src.app.http_retry import retrying_client

from . import jira_auth
from .adf_parser import extract_text_from_adf
from .attachment_types import attachment_icon, has_inline_preview
from .config import settings
from .description_analyzer import analyze_description, extract_acceptance_criteria
from .figma_client import FigmaClient
from .github_client import GitHubClient
from .pr_links import canonical_pr_url, pr_urls_in
from .models import Attachment, BounceEvent, FigmaContext, ChildIssue, Commit, DevelopmentInfo, DescriptionAnalysis, EpicChildSummary, FileChange, JiraComment, JiraIssue, LinkedIssue, LinkedIssues, ParentIssue, PRComment, PullRequest, RepositoryContext

logger = logging.getLogger(__name__)


class SprintMode(NamedTuple):
    """How a project's rail should treat sprints right now.

    ``board_id`` is the agile board whose columns drive the rail (None when no
    board could be read). ``uses_sprints`` turns on the sprint filter on
    counts and the muted "backlog" rows. ``source`` says how it was decided
    ("board", "jql", or "error" when nothing could be read).
    """

    board_id: int | None
    uses_sprints: bool
    source: str


# n48: a project's sprint mode is re-read after this long, so a Scrum → Kanban
# move (Skunks, 2027-01-04) is picked up within minutes, never pinned by a
# cached answer from before the move. Failed reads are never cached.
SPRINT_MODE_TTL_S = 600.0
_sprint_mode_cache: dict[str, tuple[float, SprintMode]] = {}


def clear_sprint_mode_cache() -> None:
    _sprint_mode_cache.clear()


def choose_board(boards: list[dict], active_sprint_board_ids: set) -> tuple[dict | None, bool]:
    """Pick the board the team works from, and whether it runs a sprint now.

    Order: a Scrum board with an active sprint, then a Kanban board, then any
    other Scrum board; newest board (highest id) first within each. A team that
    moved to Kanban usually leaves its old Scrum board behind (ML has both
    today), so a Scrum board only wins while a sprint is actually running on it.
    """
    def _rank(b: dict) -> tuple[int, int]:
        bid = b.get("id") or 0
        if b.get("type") == "scrum" and bid in active_sprint_board_ids:
            tier = 0
        elif b.get("type") == "kanban":
            tier = 1
        else:
            tier = 2
        return (tier, -int(bid))

    usable = [b for b in boards if b.get("id")]
    if not usable:
        return None, False
    best = min(usable, key=_rank)
    return best, _rank(best)[0] == 0


# Who works these tickets, and which accounts are bots, both come from config
# (TEAM_GITHUB_LOGIN_TO_JIRA / BOT_DISPLAY_NAMES — see config.py). They used
# to be literals here, which meant a clone of this repo inherited one team's
# coworkers: dead weight for everyone else, and the kind of thing that has no
# business in a public repo.
_warned_empty_team_map = False


def team_jira_user_for_github_login(login: str) -> tuple[str, str] | None:
    """Resolve a GitHub login to (Jira accountId, display name), or None.

    Logs once when the map is empty, because "no mapping configured" and
    "this author isn't on the team" produce the same miss here and only one
    of them is worth acting on.
    """
    global _warned_empty_team_map
    mapping = settings.team_github_login_to_jira or {}
    if not mapping:
        if not _warned_empty_team_map:
            _warned_empty_team_map = True
            logger.warning(
                "TEAM_GITHUB_LOGIN_TO_JIRA is not configured — falling back to "
                "searching Jira by commit email, profile name and login. That "
                "misses anyone whose GitHub name differs from their Jira name "
                "or who commits via a GitHub noreply address."
            )
        return None
    found = mapping.get(login)
    if not found:
        return None
    account_id, display_name = found
    return account_id, display_name


def _issue_link_keys(issue_links) -> list[str]:
    """Keys of every ticket in a raw ``issuelinks`` list, any link type, in order.

    ``_get_linked_issues`` keeps only blocks/causes, and only five of each, for
    the prompt. Grouping related tickets needs the rest ("relates to" is the
    link teams actually use between a backend and a client ticket), so the
    keys are read here, separately, and never reach the model.
    """
    keys: list[str] = []
    for link in issue_links or []:
        if not isinstance(link, dict):
            continue
        for side in ("inwardIssue", "outwardIssue"):
            issue = link.get(side)
            key = issue.get("key") if isinstance(issue, dict) else None
            if isinstance(key, str) and key.strip():
                key = key.strip().upper()
                if key not in keys:
                    keys.append(key)
    return keys


def is_blocked_bot_display_name(name: str | None) -> bool:
    """Return True if `name` matches a configured bot account (case-insensitive)."""
    if not name:
        return False
    blocked = {n.strip().lower() for n in (settings.bot_display_names or []) if n}
    return name.strip().lower() in blocked


# URLs pasted into freeform comment fields (UAT summary, fail reason,
# generic post_comment) render as plain text in Jira unless we wrap them
# in an ADF `link` mark. Match markdown-link syntax first so `[label](url)`
# beats the bare-URL scan on the same span.
_MD_LINK_RE = re.compile(r'\[([^\]\n]+)\]\((https?://[^\s)]+)\)')
_BARE_URL_RE = re.compile(r'https?://[^\s<>"\'`\[\]()]+')
# Punctuation that commonly hugs the end of a URL in prose ("see https://x.com.")
# and should not be part of the link target.
_URL_TRAILING_PUNCT = ".,;:!?"


def _parse_inline_markdown(text: str) -> list:
    """Convert inline markdown (bold, italic, code, links) to ADF text nodes.

    Bare URLs and `[label](url)` markdown links are emitted with a `link`
    mark so freeform comment text (UAT summaries, fail-back reasons,
    generic /jira/post-comment payloads) renders clickable in Jira instead
    of appearing as plain text. Everything between/around links is passed
    through the bold/italic/code parser unchanged.
    """
    nodes: list = []
    cursor = 0
    while cursor < len(text):
        md_link = _MD_LINK_RE.search(text, cursor)
        bare_url = _BARE_URL_RE.search(text, cursor)
        candidates = [m for m in (md_link, bare_url) if m]
        if not candidates:
            nodes.extend(_parse_inline_formatting(text[cursor:]))
            break
        # Earliest match wins; on a tie the markdown link wins because its
        # regex starts at `[`, which the bare-URL regex never matches.
        match = min(candidates, key=lambda m: m.start())
        if match.start() > cursor:
            nodes.extend(_parse_inline_formatting(text[cursor:match.start()]))
        if match is md_link:
            href = match.group(2)
            label = match.group(1)
            cursor = match.end()
        else:
            href = match.group(0).rstrip(_URL_TRAILING_PUNCT)
            label = href
            cursor = match.start() + len(href)
        nodes.append({
            "type": "text",
            "text": label,
            "marks": [{"type": "link", "attrs": {"href": href}}],
        })
    return nodes or [{"type": "text", "text": text}]


def _parse_inline_formatting(text: str) -> list:
    """Bold / italic / code pass for a URL-free text chunk."""
    if not text:
        return []
    nodes = []
    pattern = r'(\*\*(.+?)\*\*|__(.+?)__|`(.+?)`|\*(.+?)\*|_(.+?)_|([^*_`]+))'
    for match in re.finditer(pattern, text, re.DOTALL):
        full = match.group(0)
        if full.startswith('**') or full.startswith('__'):
            inner = match.group(2) or match.group(3) or ""
            nodes.append({"type": "text", "text": inner, "marks": [{"type": "strong"}]})
        elif full.startswith('`'):
            nodes.append({"type": "text", "text": match.group(4) or "", "marks": [{"type": "code"}]})
        elif full.startswith('*') or full.startswith('_'):
            inner = match.group(5) or match.group(6) or ""
            nodes.append({"type": "text", "text": inner, "marks": [{"type": "em"}]})
        elif full:
            nodes.append({"type": "text", "text": full})
    return nodes


_TABLE_SEPARATOR_RE = re.compile(r'^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)*\|?\s*$')
_UNESCAPED_PIPE_RE = re.compile(r'(?<!\\)\|')


def _table_cells(line: str) -> list[str]:
    """Cells of a markdown table row; ``\\|`` inside a cell is a literal pipe."""
    text = line.strip()
    if text.startswith('|'):
        text = text[1:]
    if text.endswith('|') and not text.endswith('\\|'):
        text = text[:-1]
    return [c.strip().replace('\\|', '|') for c in _UNESCAPED_PIPE_RE.split(text)]


def _is_table_start(lines: list[str], i: int) -> bool:
    return (lines[i].lstrip().startswith('|') and i + 1 < len(lines)
            and bool(_TABLE_SEPARATOR_RE.match(lines[i + 1])) and '|' in lines[i + 1])


def _table_cell_node(kind: str, text: str) -> dict:
    content = _parse_inline_markdown(text) if text else []
    return {"type": kind, "attrs": {}, "content": [{"type": "paragraph", "content": content}]}


def _table_node(header: list[str], body: list[list[str]]) -> dict:
    width = len(header)
    rows = [{"type": "tableRow", "content": [_table_cell_node("tableHeader", c) for c in header]}]
    for cells in body:
        cells = (cells + [""] * width)[:width]
        rows.append({"type": "tableRow", "content": [_table_cell_node("tableCell", c) for c in cells]})
    return {"type": "table", "attrs": {"isNumberColumnEnabled": False, "layout": "default"}, "content": rows}


def _table_as_paragraphs(table: dict) -> list:
    """A table flattened to one paragraph per row, for containers that forbid
    tables (an ADF ``nestedExpand`` accepts no table node)."""
    out = []
    for row in table.get("content", []):
        content: list = []
        for k, cell in enumerate(row.get("content", [])):
            if k:
                content.append({"type": "text", "text": " | "})
            for para in cell.get("content", []):
                content.extend(para.get("content", []))
        out.append({"type": "paragraph", "content": content or [{"type": "text", "text": " "}]})
    return out


def markdown_to_adf(markdown_text: str) -> dict:
    """Convert markdown text to Atlassian Document Format (ADF)."""
    lines = markdown_text.split('\n')
    content = []
    i = 0

    while i < len(lines):
        line = lines[i]

        # Fenced code block
        if line.startswith('```'):
            lang = line[3:].strip()
            code_lines = []
            i += 1
            while i < len(lines) and not lines[i].startswith('```'):
                code_lines.append(lines[i])
                i += 1
            content.append({
                "type": "codeBlock",
                "attrs": {"language": lang or ""},
                "content": [{"type": "text", "text": '\n'.join(code_lines)}]
            })
            i += 1
            continue

        # Heading
        if line.startswith('#'):
            level = len(line) - len(line.lstrip('#'))
            level = min(level, 6)
            text = line[level:].strip()
            content.append({
                "type": "heading",
                "attrs": {"level": level},
                "content": _parse_inline_markdown(text)
            })
            i += 1
            continue

        # Table: a header row, a `|---|` separator, then rows (rule AV's
        # code-vs-ticket table is the producer that needs this).
        if _is_table_start(lines, i):
            header = _table_cells(line)
            i += 2
            body = []
            while i < len(lines) and lines[i].lstrip().startswith('|'):
                body.append(_table_cells(lines[i]))
                i += 1
            content.append(_table_node(header, body))
            continue

        # Horizontal rule
        stripped = line.strip()
        if re.match(r'^(-{3,}|\*{3,}|_{3,})$', stripped):
            content.append({"type": "rule"})
            i += 1
            continue

        # Bullet list (collect consecutive items)
        if re.match(r'^[-*] ', line):
            items = []
            while i < len(lines) and re.match(r'^[-*] ', lines[i]):
                item_text = lines[i][2:].strip()
                items.append({
                    "type": "listItem",
                    "content": [{"type": "paragraph", "content": _parse_inline_markdown(item_text)}]
                })
                i += 1
            content.append({"type": "bulletList", "content": items})
            continue

        # Ordered list (collect consecutive items)
        if re.match(r'^\d+\. ', line):
            items = []
            while i < len(lines) and re.match(r'^\d+\. ', lines[i]):
                item_text = re.sub(r'^\d+\. ', '', lines[i]).strip()
                items.append({
                    "type": "listItem",
                    "content": [{"type": "paragraph", "content": _parse_inline_markdown(item_text)}]
                })
                i += 1
            content.append({"type": "orderedList", "content": items})
            continue

        # Skip blank lines
        if not stripped:
            i += 1
            continue

        # Regular paragraph
        content.append({"type": "paragraph", "content": _parse_inline_markdown(line)})
        i += 1

    return {
        "type": "doc",
        "version": 1,
        "content": content or [{"type": "paragraph", "content": [{"type": "text", "text": ""}]}]
    }


TEST_PLAN_MARKER = "🤖 Generated Test Plan"
# A plan covering several tickets at once. It sits *beside* the single-ticket
# plan rather than replacing it, so it needs a marker of its own — and one that
# is not a superstring of TEST_PLAN_MARKER, because comment matching is a
# substring test. "Generated Batch Test Plan" does not contain "Generated Test
# Plan" (the word "Batch" lands exactly where "Test" would), so neither marker
# can ever match the other's comments. Changing either string means rechecking
# that property; `test_no_marker_is_a_substring_of_another` holds the line.
BATCH_TEST_PLAN_MARKER = "🤖 Generated Batch Test Plan"
# Left on every non-host ticket in a batch, pointing at the one that carries
# the plan. Deliberately not a plan marker: it is a signpost, and a reader has
# to see it without expanding anything.
BATCH_POINTER_MARKER = "🤖 Batch test plan is on another ticket"
TEST_PLAN_EXPAND_TITLE = "Click to view"


class PlanCommentKind(str, Enum):
    """Which of the bot's comment slots a post is aiming at.

    A ticket can hold one of each at the same time. That is the whole point:
    a batch plan posted to a ticket must not overwrite the plan written for
    that ticket alone.
    """

    single = "single"
    batch = "batch"
    pointer = "pointer"


_KIND_MARKERS: dict["PlanCommentKind", str] = {
    PlanCommentKind.single: TEST_PLAN_MARKER,
    PlanCommentKind.batch: BATCH_TEST_PLAN_MARKER,
    PlanCommentKind.pointer: BATCH_POINTER_MARKER,
}

# The pointer is two lines. Collapsing it behind "Click to view" would hide the
# only thing it says, so it is the one kind posted flat.
_COLLAPSED_KINDS = frozenset({PlanCommentKind.single, PlanCommentKind.batch})


def marker_for(kind: "PlanCommentKind") -> str:
    return _KIND_MARKERS[kind]


def carries_bot_plan_marker(text: str) -> bool:
    """True if `text` opens one of the bot's own comments, of any kind.

    Used by the readers that must not feed the bot its own output back — bounce
    detection and the "comments not written by this tool" filter. Those checks
    predate the batch markers and tested TEST_PLAN_MARKER alone; leaving them
    that way would let a batch plan be quoted back as the reason a ticket
    bounced, which is the failure TEST_PLAN_MARKER was excluded to prevent.
    """
    return any(marker in text for marker in _KIND_MARKERS.values())

# Jira Cloud rejects comments larger than ~32KB of ADF JSON with
# CONTENT_LIMIT_EXCEEDED. Cap below that to leave headroom for the
# wrapper/expand overhead added by `_wrap_body_in_expand`.
JIRA_COMMENT_MAX_BYTES = 30000
_TRUNCATED_NOTICE = (
    "\n\n---\n_⚠️ Plan truncated — the rest is more than Jira comments can "
    "hold. See the local app for the complete test plan._"
)


def _fit_to_jira_comment_limit(
    marked_text: str, kind: PlanCommentKind = PlanCommentKind.single
) -> tuple[str, bool]:
    """Return `(text, truncated)` where `text` is `marked_text` shortened so the
    resulting ADF JSON fits Jira's comment limit. Uses a binary search over input
    length, falling back to the original text when it already fits. A clear notice
    is appended so reviewers know content was dropped.

    This is the last resort, used only once a plan has already been spread over
    `JIRA_COMMENT_MAX_PARTS` comments by `_split_marked_text_into_parts` and still
    doesn't fit. The `truncated` flag is returned rather than left implicit in the
    text so the caller can tell the poster that content was dropped. Without it the
    UI reports a plain success and the only record of the loss is inside the Jira
    comment."""
    if _adf_size(marked_text, kind) <= JIRA_COMMENT_MAX_BYTES:
        return marked_text, False
    lo, hi = 1000, len(marked_text)
    best = marked_text[:lo] + _TRUNCATED_NOTICE
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate = marked_text[:mid].rstrip() + _TRUNCATED_NOTICE
        if _adf_size(candidate, kind) <= JIRA_COMMENT_MAX_BYTES:
            best = candidate
            lo = mid + 1
        else:
            hi = mid - 1
    return best, True


# Jira has no "long comment" mode: past the size limit the comment is rejected
# outright. Cutting the plan to fit means the tester runs two thirds of it and
# never sees the rest, so an oversized plan is split across consecutive comments
# instead. The cap stops a runaway plan from burying the ticket under an
# unbounded wall of comments — past it the last part is truncated and the caller
# is told, which is the same honest failure as before but several times further out.
JIRA_COMMENT_MAX_PARTS = 5

# Packing measures against the longest header any part can end up with, so
# numbering the parts afterwards can only shrink them, never push one over.
_PART_HEADER_PROBE = (
    f"{TEST_PLAN_MARKER} (part {JIRA_COMMENT_MAX_PARTS} of {JIRA_COMMENT_MAX_PARTS})\n\n"
)
_CONTINUED_SUFFIX = " (continued)"

# A plan too big for one comment used to be split across up to five, and a
# ticket carrying four "part N of 4" comments is noise nobody reads in order.
# Trimming the text cannot fix that: on SK-2687's 19-case batch plan (90KB of
# ADF) dropping every metadata line still left 66KB — titles, steps and
# expected results are most of it. So an oversized plan is posted as ONE index
# comment (case titles and expected results) with the full text attached to
# the ticket, and the index links to it.
#
# The paragraph carrying the link stays outside the collapsed body, so a reader
# sees where the steps are without expanding anything. It is also how the
# index is recognised on the way back in: `attached_plan_id` reads the
# attachment id out of its link, and plan adoption parses the attachment, not
# the index — an index adopted as the plan would have cases with no steps.
PLAN_ATTACHMENT_PREFIX = "📎"
_PLAN_ATTACHMENT_ID_RE = re.compile(r"/secure/attachment/(\d+)/")
_CASE_TITLE_LINE_RE = re.compile(r"^\*\*\d+\. \[[a-z_]+:\d+\]")
def plan_attachment_filename(issue_key: str, kind: "PlanCommentKind") -> str:
    """Name of the file holding the full plan behind an index comment.

    One name per kind and ticket, so a regenerated plan replaces its own file
    and a batch plan never removes the file behind the ticket's own plan."""
    prefix = "batch-test-plan" if kind is PlanCommentKind.batch else "test-plan"
    return f"{prefix}-{issue_key}.md"


def _plan_attachment_line(filename: str, url: str) -> str:
    return (
        f"{PLAN_ATTACHMENT_PREFIX} Full plan with steps, preconditions and test data: "
        f"[{filename}]({url}) — attached to this ticket"
    )


# Sections the index reduces to their heading. None of them is gradeable —
# warnings, gaps in the ticket, cases quarantined as unverifiable — and between
# them they were a third of SK-2687's index: 25 grounding warnings, 12
# needs-spec cases and a page of risks.
#
# The provenance sections join them: they record what the plan was built from,
# not what to test, and on a ticket under an umbrella epic they list every PR
# of the epic. SK-3315 (parent SK-3021, ~100 PRs) carried a 71-PR "GROUNDED IN"
# list, an 8.4k-character "Grounding re-read" line and a 2.7k "Could not
# re-read" line, which kept its index at 93KB of ADF — three comments' worth.
_INDEX_COLLAPSED_SECTIONS = (
    "⚠️ UI GROUNDING WARNINGS",
    "⚠️ RISKS / GAPS OBSERVED",
    "🚧 NEEDS SPEC",
    "🔄 PR STATE REFRESHED",
    "🔗 GROUNDED IN",
)

# The sections that stay still hold the odd line that lists a whole epic — the
# "Build check" precondition naming every merge commit, the "Later PRs for this
# ticket also merged: …" line. The index keeps the start of such a line and
# points at the attachment for the rest. Lines a tester marks against are never
# cut: they carry an id and are short by construction.
_INDEX_MAX_LINE_CHARS = 600
_INDEX_LINE_CUT_NOTE = " … (rest of this line in the attached plan)"
_MARKABLE_ID_RE = re.compile(r"\[`?[a-z_]+:\d+`?\]")


def _is_banner_line(line: str) -> bool:
    """Any of the formatter's section banners: an emoji, then upper case.

    Wider than `_is_section_heading_line`, which knows only the case sections;
    this also has to see where the collapsed sections end."""
    if not line or line[0].isspace() or line[0].isalnum() or line.startswith("**"):
        return False
    letters = [c for c in line if c.isalpha()]
    return len(letters) >= 3 and line == line.upper()


def _cap_index_line(line: str) -> str:
    """`line` cut to `_INDEX_MAX_LINE_CHARS` at a word boundary, with a pointer
    to the attachment, unless it is short or carries a markable id."""
    if len(line) <= _INDEX_MAX_LINE_CHARS or _MARKABLE_ID_RE.search(line):
        return line
    head = line[:_INDEX_MAX_LINE_CHARS]
    space = head.rfind(" ")
    if space > _INDEX_MAX_LINE_CHARS // 2:
        head = head[:space]
    # A markdown link cut in half renders as raw brackets; drop the stub.
    opened = head.rfind("[")
    if opened > head.rfind(")"):
        head = head[:opened]
    return head.rstrip(" ,;:—-") + _INDEX_LINE_CUT_NOTE


def _plan_index_text(
    marked_text: str,
    attachment_line: str,
    keep_expected: bool = True,
    minimal: bool = False,
) -> str:
    """`marked_text` cut down to an index of its cases.

    What stays is what a tester acts on in Jira: the how-to-test guide, the
    provenance, every case's title line — it carries the `[section:index]` id a
    tester marks against — optionally its expected result, the regression
    checklist and the covered list, both of which are markable too. Steps,
    preconditions, test data and the per-case metadata are in the attachment,
    and the sections in `_INDEX_COLLAPSED_SECTIONS` shrink to their heading.
    Any other line over `_INDEX_MAX_LINE_CHARS` is cut short.

    `minimal` is the last step before splitting: only the section banners and
    the lines a tester marks against — case titles, regression and covered
    items — are kept, so the index stays one comment for any plan whose ids
    alone fit in one.
    """
    lines = marked_text.splitlines()
    out: list[str] = [lines[0], "", attachment_line, ""] if lines else []
    in_case = False
    collapsing = False
    for line in lines[1:]:
        stripped = line.strip()
        if collapsing:
            if not _is_banner_line(line):
                continue
            collapsing = False
        if _CASE_TITLE_LINE_RE.match(stripped):
            in_case = True
            out += [line, ""]
            continue
        if in_case:
            if (stripped and all(c == "─" for c in stripped)) or _is_banner_line(line):
                in_case = False
                out += [line, ""]
            elif keep_expected and stripped.startswith("Expected Result:"):
                out += [line, ""]
            continue
        if stripped.startswith(_INDEX_COLLAPSED_SECTIONS):
            out += [f"{stripped} — in the attached plan", ""]
            collapsing = True
            continue
        if minimal and not (_is_banner_line(line) or _MARKABLE_ID_RE.search(line)):
            continue
        out.append(_cap_index_line(line))
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).rstrip() + "\n"


def attached_plan_id(adf: dict) -> str | None:
    """The attachment id an index comment links its full plan to, or None.

    Only the top-level paragraphs are read: the link sits beside the marker,
    outside the collapsed body, and a plan whose own text happened to quote an
    attachment URL must not be mistaken for an index."""
    for node in (adf or {}).get("content") or []:
        if node.get("type") != "paragraph":
            continue
        children = node.get("content") or []
        text = "".join(c.get("text") or "" for c in children)
        if not text.startswith(PLAN_ATTACHMENT_PREFIX):
            continue
        for child in children:
            for mark in child.get("marks") or []:
                href = (mark.get("attrs") or {}).get("href") or ""
                match = _PLAN_ATTACHMENT_ID_RE.search(href)
                if match:
                    return match.group(1)
    return None


def plan_version_note(version: int | None, when: datetime | None = None) -> str | None:
    """The version line that rides on the marker, e.g. ``v3 · updated 23 Sep 2026``.

    Posting a regenerated plan updates the existing comment in place rather than
    adding a new one — that is what keeps a ticket from collecting five copies of
    the same plan. The cost is that Jira leaves `created` at the original date and
    only moves `updated`, so a watcher sees no new activity and can reasonably
    conclude the regeneration failed. SK-2325's comments 332346/332347 were read
    exactly that way.

    An edit cannot manufacture activity, but it can stop being anonymous: the
    version number rides on the marker paragraph, which is the one line
    `_wrap_body_in_expand` leaves outside the collapsed body, so it is visible
    without expanding anything. A reader comparing what they remember against
    `v3` can tell at a glance that the plan moved.
    """
    if not version or version < 1:
        return None
    stamp = (when or datetime.now(timezone.utc)).strftime("%d %b %Y %H:%M UTC")
    if version == 1:
        return f"v1 · posted {stamp}"
    return f"v{version} · updated in place {stamp} (replaces v{version - 1})"


def _marker_line(
    note: str | None = None, kind: PlanCommentKind = PlanCommentKind.single
) -> str:
    """The always-visible first line of a plan comment."""
    marker = marker_for(kind)
    return f"{marker} — {note}" if note else marker


def _part_header_probe(
    note: str | None = None, kind: PlanCommentKind = PlanCommentKind.single
) -> str:
    if not note and kind is PlanCommentKind.single:
        return _PART_HEADER_PROBE
    return (
        f"{_marker_line(note, kind)} "
        f"(part {JIRA_COMMENT_MAX_PARTS} of {JIRA_COMMENT_MAX_PARTS})\n\n"
    )


def _comment_body_adf(
    text: str, kind: PlanCommentKind = PlanCommentKind.single
) -> dict:
    """`text` as the ADF body of a comment of this kind.

    Sizing and posting both go through here. Splitting that decision across two
    call sites is how a body gets measured without the expand wrapper and then
    posted with it, which reads as a Jira-side rejection for a plan that the
    app was sure would fit.
    """
    adf = markdown_to_adf(text)
    if kind not in _COLLAPSED_KINDS:
        return adf
    return _wrap_body_in_expand(adf, marker_for(kind))


def _adf_size(text: str, kind: PlanCommentKind = PlanCommentKind.single) -> int:
    """Bytes of ADF JSON that `text` turns into once wrapped for posting.

    The kind has to be threaded through because `_wrap_body_in_expand` only
    wraps a body whose first line carries the marker it was given. Sizing batch
    text against the single-ticket marker would skip the wrap, and the expand
    node is pure overhead — the estimate would come in under the real payload
    and the post would be rejected at the Jira end for exceeding the limit.
    """
    return len(json.dumps(_comment_body_adf(text, kind)))


def _part_header(
    index: int,
    total: int,
    note: str | None = None,
    kind: PlanCommentKind = PlanCommentKind.single,
) -> str:
    """Marker line for part `index` of `total`. A single-part post with no
    version note keeps the bare marker so the common case reads exactly as it
    always has."""
    line = _marker_line(note, kind)
    if total <= 1:
        return f"{line}\n\n"
    return f"{line} (part {index} of {total})\n\n"


def _is_section_heading_line(line: str) -> bool:
    """True for a section banner like `✅ HAPPY PATH TEST CASES`.

    The uppercase check keeps a step or expected-result line that happens to
    open with ✅ from being mistaken for a banner."""
    stripped = line.strip()
    if not stripped.startswith(_SECTION_PREFIXES):
        return False
    return stripped == stripped.upper()


def _last_section_heading(text: str) -> str | None:
    heading = None
    for line in text.splitlines():
        if _is_section_heading_line(line):
            heading = line.strip()
    return heading


def _split_into_blocks(body: str) -> list[str]:
    """Break the plan body at the dividers the formatter puts between test cases.

    A part that ended mid-case would render as a headless pile of steps — the
    nestedExpand grouping keys off the `**N. Title**` line that opens each case —
    so the dividers are the only split points that keep cases whole."""
    blocks: list[str] = []
    current: list[str] = []
    for line in body.splitlines(keepends=True):
        current.append(line)
        stripped = line.strip()
        if stripped and all(c == "─" for c in stripped):
            blocks.append("".join(current))
            current = []
    if current:
        blocks.append("".join(current))
    return [b for b in blocks if b.strip()]


def _largest_prefix_that_fits(
    header: str, block: str, kind: PlanCommentKind = PlanCommentKind.single
) -> int:
    """Characters of `block` that still fit under the limit after `header`."""
    lo, hi, best = 1, len(block), 0
    while lo <= hi:
        mid = (lo + hi) // 2
        if _adf_size(header + block[:mid].rstrip(), kind) <= JIRA_COMMENT_MAX_BYTES:
            best = mid
            lo = mid + 1
        else:
            hi = mid - 1
    return max(best, 1)


def _split_block_finer(
    block: str,
    probe: str = _PART_HEADER_PROBE,
    kind: PlanCommentKind = PlanCommentKind.single,
) -> list[str]:
    """Break a single over-large block down further: paragraphs first, and a
    hard character slice only when the block is one unbroken paragraph.

    `probe` must include whatever already opens the part — the repeated
    section banner of a continuation. Sizing the slice against the bare header
    left SK-3315's part 2 101 bytes over the limit, and the cut that followed
    reported the whole post as truncated."""
    chunks = [c for c in re.split(r"\n[ \t]*\n", block) if c.strip()]
    if len(chunks) > 1:
        return [c.rstrip() + "\n\n" for c in chunks]
    kept = _largest_prefix_that_fits(probe, block, kind)
    if kept >= len(block):
        return [block]
    return [block[:kept], block[kept:]]


def _pack_blocks(
    blocks: list[str],
    probe: str = _PART_HEADER_PROBE,
    kind: PlanCommentKind = PlanCommentKind.single,
) -> list[str]:
    """Greedily fill parts with whole blocks, repeating the open section banner
    at the top of each continuation so a part never opens with orphaned cases."""
    parts: list[str] = []
    queue = list(blocks)
    current = ""
    blocks_in_current = 0
    carry: str | None = None  # section banner the next part should repeat

    while queue:
        block = queue.pop(0)
        if blocks_in_current == 0 and not current:
            # Don't repeat the banner if the block opens its own section.
            opens_section = _is_section_heading_line(block.splitlines()[0] if block.splitlines() else "")
            if carry and not opens_section:
                current = f"{carry}{_CONTINUED_SUFFIX}\n\n"
        candidate = current + block
        if _adf_size(probe + candidate, kind) <= JIRA_COMMENT_MAX_BYTES:
            current = candidate
            blocks_in_current += 1
            carry = _last_section_heading(block) or carry
            continue
        if blocks_in_current:
            # Flush what we have and retry this block at the head of a new part.
            parts.append(current)
            current = ""
            blocks_in_current = 0
            queue.insert(0, block)
            continue
        # The block doesn't fit even on its own — break it down and retry.
        finer = _split_block_finer(block, probe + current, kind)
        if len(finer) == 1 and finer[0] == block:
            # Unsplittable and still too big: take it whole and let the
            # part cap's truncation notice account for the overflow.
            current = candidate
            blocks_in_current += 1
            continue
        queue[:0] = finer

    if blocks_in_current or current.strip():
        parts.append(current)
    return parts


def _split_marked_text_into_parts(
    marked_text: str,
    note: str | None = None,
    kind: PlanCommentKind = PlanCommentKind.single,
) -> tuple[list[str], bool]:
    """Return `(parts, truncated)`: the plan laid out over as many Jira comments
    as it needs, and whether anything still had to be dropped.

    One comment stays the norm — a plan that fits comes back as a single part,
    byte-identical to what a single post produced before."""
    if _adf_size(marked_text, kind) <= JIRA_COMMENT_MAX_BYTES:
        return [marked_text], False

    body = marked_text
    prefix = f"{_marker_line(note, kind)}\n\n"
    if body.startswith(prefix):
        body = body[len(prefix):]

    probe = _part_header_probe(note, kind)
    bodies = _pack_blocks(_split_into_blocks(body), probe, kind) or [body]
    truncated = len(bodies) > JIRA_COMMENT_MAX_PARTS
    if truncated:
        bodies = bodies[:JIRA_COMMENT_MAX_PARTS]

    total = len(bodies)
    parts = [
        _part_header(i + 1, total, note, kind) + b.rstrip()
        for i, b in enumerate(bodies)
    ]

    if truncated:
        # The notice goes on before the refit, not after: refitting a part that
        # already fits is a no-op, which would leave the last part looking like
        # a clean end to the plan.
        with_notice = parts[-1] + _TRUNCATED_NOTICE
        if _adf_size(with_notice, kind) <= JIRA_COMMENT_MAX_BYTES:
            parts[-1] = with_notice
        else:
            parts[-1], _ = _fit_to_jira_comment_limit(with_notice, kind)

    # A part that somehow still overflows is cut rather than posted to a
    # rejection; without this a mis-sized part fails the whole post.
    for i, part in enumerate(parts):
        if _adf_size(part, kind) > JIRA_COMMENT_MAX_BYTES:
            parts[i], cut = _fit_to_jira_comment_limit(part, kind)
            truncated = truncated or cut

    return parts, truncated


def _comment_marker_text(comment: dict) -> str | None:
    """The text of `comment`'s marker paragraph, or None if it has no marker
    paragraph at all. That paragraph is content[0] by construction — see
    `_wrap_body_in_expand`, which keeps it outside the collapsed body."""
    body = comment.get("body", {})
    if body.get("type") != "doc":
        return None
    content = body.get("content", [])
    if not content:
        return None
    first_para = content[0]
    if first_para.get("type") != "paragraph":
        return None
    para_content = first_para.get("content", [])
    if not para_content:
        return None
    return para_content[0].get("text") or ""


def _comment_marker_kind(comment: dict) -> PlanCommentKind | None:
    """Which slot `comment` occupies, or None if it is not one of ours.

    Matching is by kind, not by "is this a plan": a batch post must reuse only
    batch comments and a single post only single ones, or the two would take
    turns overwriting each other — the exact behaviour this split exists to
    stop. The markers are chosen so no two can match the same text, so the
    order of these tests does not change the answer.
    """
    text = _comment_marker_text(comment)
    if text is None:
        return None
    for kind, marker in _KIND_MARKERS.items():
        if marker in text:
            return kind
    return None


# The footer the browser used to append when one plan went to several tickets.
# It is the only durable trace that a plain-marked comment was a batch plan
# rather than a single-ticket one, and so the only way to adopt the comments
# left behind by the all-tickets-get-a-copy behaviour instead of stranding
# them under the single-ticket marker. Matched without the surrounding
# underscores because the italics are consumed when the text becomes ADF.
_LEGACY_BATCH_FOOTER = "Also posted to:"


def _is_legacy_batch_comment(comment: dict) -> bool:
    """True for a pre-split batch plan: single marker, multi-ticket footer.

    A batch plan that only ever went to one selected ticket carries no footer
    and is indistinguishable from a single-ticket plan. Those stay where they
    are — guessing would risk overwriting a real single-ticket plan, which is
    the loss this whole change is about.
    """
    if _comment_marker_kind(comment) is not PlanCommentKind.single:
        return False
    return _LEGACY_BATCH_FOOTER in extract_text_from_adf(comment.get("body"))


# The kinds that actually contain a plan. A pointer carries no test cases — it
# is a signpost at the ticket hosting the batch plan — so anything asking "is
# there a plan in this comment" has to exclude it. `plan_adoption` is the
# caller that matters: adopting a pointer would persist a two-line signpost as
# a ticket's test plan.
_PLAN_BEARING_KINDS = frozenset({PlanCommentKind.single, PlanCommentKind.batch})


def _comment_carries_test_plan_marker(comment: dict) -> bool:
    """True if `comment` holds one of our test plans (or one of its parts)."""
    return _comment_marker_kind(comment) in _PLAN_BEARING_KINDS


# The results of an approved UAT run. One comment per ticket, edited in place
# by later runs. Not a plan marker and not a superstring of one.
UAT_RESULTS_MARKER = "🤖 UAT run results"


def _first_paragraph_text(comment: dict) -> str:
    """The text of the first top-level node of a comment's ADF body."""
    content = ((comment.get("body") or {}).get("content")) or []
    return extract_text_from_adf({"type": "doc", "content": content[:1]}) if content else ""


QA_PASS_MARKER = "✅ QA Passed — ready for UAT"
# A summary that already states the verdict ("QA Passed", "qa-pass") gets
# no marker line on top of it.
_QA_PASS_VERDICT_RE = re.compile(r"(?i)\bQA[\s-]*pass(?:ed)?\b")
# The fail-back action lets the tester return a ticket to either "To Do"
# or "In Progress" (see WORKFLOW_ACTIONS in workflow_routes.py), so the
# marker text is built at post time from the actual target column. This
# constant is preserved as the default so callers that don't specify a
# target still get the historical wording.
QA_FAIL_MARKER = "❌ QA Failed — back to To Do"


def qa_fail_marker(target_status: str | None) -> str:
    """Header line for a QA fail-back comment, keyed to the target column."""
    target = (target_status or "").strip() or "To Do"
    return f"❌ QA Failed — back to {target}"


class ImageAttachment(NamedTuple):
    """A Jira attachment reference threaded through the comment builders.

    `media_id` is the Atlassian media-services UUID resolved from the
    303 redirect on `/rest/api/3/attachment/content/{id}`. Present when
    inline rendering should be used; `None` falls back to a plain-text
    `📷 <filename>` callout so the comment posts even when the redirect
    probe fails.
    """
    filename: str
    url: str
    media_id: str | None = None


def _normalize_environments(environments: list[str] | None) -> list[str]:
    """Trim, drop empties, and dedupe while preserving order."""
    if not environments:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for env in environments:
        if not isinstance(env, str):
            continue
        env = env.strip()
        if not env or env.lower() in seen:
            continue
        seen.add(env.lower())
        out.append(env)
    return out


def _build_attachment_label_paragraph(filename: str) -> dict:
    """Render a single attachment as a plain `📷 <filename>` paragraph.

    Used when the Atlassian media-services UUID couldn't be resolved
    (network glitch, 4xx on the redirect probe, legacy walkthrough
    screenshot without a stored media_id), and for text attachments
    (.txt / .json), which have no inline preview at all — those get a
    `📎 <filename>` label instead. Either way the comment still posts;
    the reader opens the file from the Attachments panel below.
    """
    return {
        "type": "paragraph",
        "content": [{"type": "text", "text": f"{attachment_icon(filename)} {filename}"}],
    }


def _build_attachment_media_node(media_id: str) -> dict:
    """Render an attachment inline in an ADF comment via `mediaSingle`.

    Requires the Atlassian media-services UUID (see
    `JiraClient.resolve_media_id`). Passing `collection: ""` is
    intentional — Jira Cloud stores it as an empty string regardless
    of what we send, and the community-verified recipe (Sam Watkins
    2022, upex-galaxy/agentic-qa-boilerplate) confirms this is the
    working shape. Width/height are omitted so Jira infers them from
    the media metadata; `layout: center` matches the "attach it and
    show it" idiom users see in the Jira editor.
    """
    return {
        "type": "mediaSingle",
        "attrs": {"layout": "center"},
        "content": [
            {
                "type": "media",
                "attrs": {
                    "type": "file",
                    "id": media_id,
                    "collection": "",
                },
            }
        ],
    }


def _normalize_attachments(
    attachments: "list[ImageAttachment | tuple[str, str] | tuple[str, str, str | None]] | None",
) -> "list[ImageAttachment]":
    """Strip blanks and dedupe attachment refs by URL.

    Accepts 2-tuples (legacy `(filename, url)`), 3-tuples
    (`(filename, url, media_id)`), or `ImageAttachment` NamedTuples,
    and returns a homogeneous list of `ImageAttachment`. Missing
    media_id is preserved as `None`; the ADF builder falls back to a
    plain-text callout when it's absent.
    """
    if not attachments:
        return []
    seen: set[str] = set()
    out: list[ImageAttachment] = []
    for item in attachments:
        if isinstance(item, ImageAttachment):
            filename, url, media_id = item.filename, item.url, item.media_id
        elif isinstance(item, tuple) and len(item) == 3:
            filename, url, media_id = item
        elif isinstance(item, tuple) and len(item) == 2:
            filename, url = item
            media_id = None
        else:
            continue
        if not isinstance(filename, str) or not isinstance(url, str):
            continue
        filename = filename.strip()
        url = url.strip()
        if not filename or not url or url in seen:
            continue
        if media_id is not None and (not isinstance(media_id, str) or not media_id.strip()):
            media_id = None
        elif isinstance(media_id, str):
            media_id = media_id.strip()
        seen.add(url)
        out.append(ImageAttachment(filename=filename, url=url, media_id=media_id))
    return out


# Inline image tokens the tester can drop into a reason/summary field so a
# screenshot renders next to a specific bullet instead of getting dumped at
# the bottom of the comment:
#   [[img:filename.png]]  → matches an uploaded attachment by filename
#   ![alt](https://…)     → external image URL (Jira Cloud renders these
#                            as media nodes when the host is reachable)
# Kept together in one regex so a paragraph containing a mix of both is
# processed in a single pass, preserving the tester's ordering.
_INLINE_IMG_TOKEN_RE = re.compile(
    r'\[\[img:(?P<name>[^\]\n]+)\]\]'
    r'|!\[(?P<alt>[^\]\n]*)\]\((?P<url>[^)\s]+)\)'
)

# Private-use-area sentinels bracket a numeric index while the raw reason
# text passes through the markdown parser. PUA codepoints (U+E000..U+F8FF)
# are guaranteed to never appear in a tester's typed text and survive the
# inline formatting/URL scan as opaque characters — so `![alt](url)` gets
# swapped out *before* the bare-URL regex can eat the URL inside it.
_TOKEN_SENTINEL_START = ""
_TOKEN_SENTINEL_END = ""
_TOKEN_SENTINEL_RE = re.compile(r"(\d+)")


def _media_block_from_token(
    match: "re.Match[str]",
    attachments_by_name: dict[str, ImageAttachment],
) -> "tuple[dict | None, str | None]":
    """Resolve one image token to an ADF block.

    Returns `(block, used_filename)`. `block` is None when the token
    can't be resolved (unknown filename), in which case the caller
    leaves the raw token as literal text so the tester notices the
    typo. `used_filename` is set when the token consumed one of the
    uploaded attachments so the caller can skip re-appending it at
    the bottom of the comment.
    """
    name = match.group("name")
    if name is not None:
        att = attachments_by_name.get(name.strip().lower())
        if att is None:
            return None, None
        if att.media_id and has_inline_preview(att.filename):
            return _build_attachment_media_node(att.media_id), att.filename
        # No UUID resolved, or a text attachment with nothing to preview —
        # fall back to the labeled callout the rest of the pipeline uses.
        # Still counts as "used" so we don't render the same filename twice.
        return _build_attachment_label_paragraph(att.filename), att.filename
    url = match.group("url")
    if url:
        return {
            "type": "mediaSingle",
            "attrs": {"layout": "center"},
            "content": [
                {"type": "media", "attrs": {"type": "external", "url": url}},
            ],
        }, None
    return None, None


def _expand_inline_image_tokens(
    reason: str,
    attachments: "list[ImageAttachment]",
) -> "tuple[list[dict], set[str]]":
    """Run reason markdown through `markdown_to_adf` with inline image
    tokens preserved, then swap the sentinels back for real media blocks.

    The two-phase design sidesteps a subtle interaction with the inline
    URL scanner: `![alt](https://…)` contains a bare URL that would
    otherwise be grabbed by `_BARE_URL_RE` before the token processor
    ever sees it, leaving nothing to expand. Sentinels made of PUA
    codepoints look like plain characters to every parser pass and only
    get interpreted here, so token positions survive intact.

    Returns `(new_content, used_filenames)`. `used_filenames` lets the
    caller drop those attachments from the trailing image list so the
    same screenshot doesn't render twice.
    """
    token_matches: list["re.Match[str]"] = []

    def replace(match: "re.Match[str]") -> str:
        idx = len(token_matches)
        token_matches.append(match)
        return f"{_TOKEN_SENTINEL_START}{idx}{_TOKEN_SENTINEL_END}"

    stripped = _INLINE_IMG_TOKEN_RE.sub(replace, reason)
    adf = markdown_to_adf(stripped)
    content = adf.get("content", [])
    if not token_matches:
        return content, set()

    attachments_by_name = {
        att.filename.strip().lower(): att for att in attachments
    }
    used: set[str] = set()

    def split_paragraph(para: dict) -> list[dict]:
        """Walk the paragraph text and replace sentinel spans with real
        media blocks. Text on either side is re-parsed so surrounding
        bare URLs / markdown links stay clickable.
        """
        text = _adf_paragraph_text(para)
        sentinels = list(_TOKEN_SENTINEL_RE.finditer(text))
        if not sentinels:
            return [para]

        blocks: list[dict] = []
        text_buffer = ""
        cursor = 0
        resolved_any = False

        def flush_text() -> None:
            nonlocal text_buffer
            if text_buffer:
                blocks.append(
                    {"type": "paragraph", "content": _parse_inline_markdown(text_buffer)}
                )
                text_buffer = ""

        for sentinel in sentinels:
            text_buffer += text[cursor:sentinel.start()]
            idx = int(sentinel.group(1))
            token_match = token_matches[idx]
            media_block, used_filename = _media_block_from_token(
                token_match, attachments_by_name
            )
            if media_block is None:
                # Unresolvable token → put the original characters back
                # so the tester sees the typo instead of a silently
                # missing image.
                text_buffer += token_match.group(0)
            else:
                flush_text()
                blocks.append(media_block)
                resolved_any = True
                if used_filename is not None:
                    used.add(used_filename)
            cursor = sentinel.end()

        text_buffer += text[cursor:]
        if not resolved_any:
            # Rebuild the paragraph verbatim (with tokens re-inlined as
            # text) rather than reflowing marks for nothing.
            return [
                {"type": "paragraph", "content": _parse_inline_markdown(text_buffer)}
            ]
        flush_text()
        return blocks or [para]

    new_content: list[dict] = []
    for block in content:
        btype = block.get("type")
        if btype == "paragraph":
            new_content.extend(split_paragraph(block))
        elif btype in ("bulletList", "orderedList"):
            new_items: list[dict] = []
            for item in block.get("content", []):
                new_children: list[dict] = []
                for child in item.get("content", []):
                    if child.get("type") == "paragraph":
                        new_children.extend(split_paragraph(child))
                    else:
                        new_children.append(child)
                new_items.append({**item, "content": new_children})
            new_content.append({**block, "content": new_items})
        else:
            new_content.append(block)
    return new_content, used


def _build_qa_pass_adf(
    loom_urls: list[str] | None,
    summary: str | None,
    environments: list[str] | None = None,
    mention_account_ids: list[str] | None = None,
    image_attachments: "list[ImageAttachment | tuple[str, str] | tuple[str, str, str | None]] | None" = None,
    pr_loom_urls: list[str] | None = None,
) -> dict | None:
    """Build the ADF body for a QA→UAT pass comment.

    The marker paragraph comes first unless the summary already states
    the verdict itself (`_QA_PASS_VERDICT_RE`), in which case it's
    dropped and any environments get a plain `Environments:` line. The environments
    tag (e.g. `(Integ + Staging)`) is rendered into the marker line so it
    stays visible without expanding. Loom links sit above the fold (one
    paragraph per URL). `pr_loom_urls` are looms the planner harvested
    from a merged PR's description; they render with a distinct
    `📹 Loom (from merged PR):` prefix so reviewers can tell at a glance
    which video came from the tester versus which one was attached in the
    PR. Screenshots render inline via `mediaSingle` nodes when their
    Atlassian media-services UUID is known (falling back to a plain
    `📷 <filename>` paragraph when it isn't — see
    `_build_attachment_media_node`). The freeform summary is appended
    inline so any URLs it contains stay one-click clickable (no expand
    wrapper — reviewers were missing the share link inside the collapsed
    "Test summary" panel). When mentions are supplied, a final "cc:"
    paragraph triggers Jira notifications.

    Mentions alone don't justify posting a comment — the function still
    returns None unless at least one substantive field
    (looms/PR looms/summary/envs/images) is populated, so QA accidentally
    selecting a chip with no other content stays a one-click pass.
    """
    looms = _normalize_url_list(loom_urls)
    pr_looms = [u for u in _normalize_url_list(pr_loom_urls) if u not in looms]
    summary = (summary or "").strip()
    envs = _normalize_environments(environments)
    images = _normalize_attachments(image_attachments)
    if not looms and not pr_looms and not summary and not envs and not images:
        return None

    content: list[dict] = []
    if _QA_PASS_VERDICT_RE.search(summary):
        # The tester wrote their own verdict line ("QA Passed — re-test
        # after fix, moving to UAT"); stacking ours on top reads twice.
        # Envs only lived in our marker, so they get a line of their own.
        if envs:
            content.append({
                "type": "paragraph",
                "content": [{"type": "text", "text": f"Environments: {' + '.join(envs)}"}],
            })
    else:
        if envs:
            marker_text = QA_PASS_MARKER.replace(
                "QA Passed", f"QA Passed ({' + '.join(envs)})"
            )
        else:
            marker_text = QA_PASS_MARKER
        content.append(
            {"type": "paragraph", "content": [{"type": "text", "text": marker_text}]}
        )

    for loom_url in looms:
        content.append({
            "type": "paragraph",
            "content": [
                {"type": "text", "text": "📹 Loom: "},
                {
                    "type": "text",
                    "text": loom_url,
                    "marks": [{"type": "link", "attrs": {"href": loom_url}}],
                },
            ],
        })

    for loom_url in pr_looms:
        # PR_VIDEO_URL_PREFIXES hosts ride the same list; don't call them Loom.
        host_label = "Loom" if re.search(r"(?i)^https?://(?:www\.)?loom\.com/", loom_url) else "Video"
        content.append({
            "type": "paragraph",
            "content": [
                {"type": "text", "text": f"📹 {host_label} (from merged PR): "},
                {
                    "type": "text",
                    "text": loom_url,
                    "marks": [{"type": "link", "attrs": {"href": loom_url}}],
                },
            ],
        })

    # Expand summary tokens up-front so we know which uploads were
    # consumed inline; those are dropped from the trailing image loop
    # so the same screenshot doesn't render twice (once at the top,
    # once next to the sentence that referenced it).
    if summary:
        summary_blocks, used_filenames = _expand_inline_image_tokens(summary, images)
    else:
        summary_blocks, used_filenames = [], set()

    for image in images:
        if image.filename in used_filenames:
            continue
        if image.media_id and has_inline_preview(image.filename):
            content.append(_build_attachment_media_node(image.media_id))
        else:
            content.append(_build_attachment_label_paragraph(image.filename))

    content.extend(summary_blocks)

    mentions_para = _build_mentions_paragraph(mention_account_ids)
    if mentions_para:
        content.append(mentions_para)

    return {"type": "doc", "version": 1, "content": content}


def _normalize_url_list(urls: list[str] | None) -> list[str]:
    if not urls:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for url in urls:
        if not isinstance(url, str):
            continue
        url = url.strip()
        if not url or url in seen:
            continue
        seen.add(url)
        out.append(url)
    return out


def _build_mentions_paragraph(account_ids: list[str] | None) -> dict | None:
    """Render an ADF paragraph that @mentions each accountId.

    Jira notifies a user when their accountId appears as a `mention` node
    in a comment body. Returns None when the input is empty so callers
    can drop the paragraph entirely.
    """
    ids = _normalize_url_list(account_ids)  # Same shape: trim, dedupe, drop blanks.
    if not ids:
        return None
    nodes: list[dict] = [{"type": "text", "text": "cc: "}]
    for i, account_id in enumerate(ids):
        if i > 0:
            nodes.append({"type": "text", "text": " "})
        nodes.append({"type": "mention", "attrs": {"id": account_id}})
    return {"type": "paragraph", "content": nodes}


def _build_qa_fail_adf(
    reason: str | None,
    loom_urls: list[str] | None,
    image_attachments: "list[ImageAttachment | tuple[str, str] | tuple[str, str, str | None]] | None" = None,
    mention_account_ids: list[str] | None = None,
    target_status: str | None = None,
) -> dict | None:
    """Build the ADF body for a QA fail-back comment.

    `target_status` names the column the ticket is returning to (either
    "To Do" or "In Progress") and drives the marker line so the header
    matches where the ticket lands.

    The reason is the load-bearing field — devs need to see *why* the
    ticket bounced without expanding anything, so it's rendered above
    the fold (not inside an expand node). Loom links and screenshots
    sit below as references — images render inline via `mediaSingle`
    when the Atlassian media-services UUID is known, falling back to
    `📷 <filename>` plain text when it isn't. Mentioned accountIds
    get a final "cc:" paragraph that triggers Jira notifications.

    Testers can pair a specific attached screenshot with a specific
    bullet by dropping a `[[img:filename.png]]` token inline (or
    `![alt](https://…)` for a hosted URL); tokens are expanded into
    real media nodes at the token's position (see
    `_process_inline_image_tokens`) and any attachment consumed inline
    is dropped from the trailing image list so nothing renders twice.

    Returns None if no reason is supplied: callers use that signal
    to skip posting (the transition still runs). Mentions without a
    reason still return None — there's no value in pinging people
    on an empty comment.
    """
    reason = (reason or "").strip()
    if not reason:
        return None

    looms = _normalize_url_list(loom_urls)
    images = _normalize_attachments(image_attachments)

    content: list[dict] = [
        {"type": "paragraph", "content": [{"type": "text", "text": qa_fail_marker(target_status)}]}
    ]

    reason_blocks, used_filenames = _expand_inline_image_tokens(reason, images)
    content.extend(reason_blocks)

    for loom_url in looms:
        content.append({
            "type": "paragraph",
            "content": [
                {"type": "text", "text": "📹 Loom: "},
                {
                    "type": "text",
                    "text": loom_url,
                    "marks": [{"type": "link", "attrs": {"href": loom_url}}],
                },
            ],
        })

    for image in images:
        if image.filename in used_filenames:
            continue
        if image.media_id and has_inline_preview(image.filename):
            content.append(_build_attachment_media_node(image.media_id))
        else:
            content.append(_build_attachment_label_paragraph(image.filename))

    mentions_para = _build_mentions_paragraph(mention_account_ids)
    if mentions_para:
        content.append(mentions_para)

    return {"type": "doc", "version": 1, "content": content}


# A test case title paragraph looks like `**1. Title here 🔴 CRITICAL**` —
# a single bold span whose plain text starts with `<digits>. `.
_TEST_CASE_TITLE_RE = re.compile(r'^\s*\d+\.\s')
# Section banner paragraphs emitted by formatTestPlanAsJira start with one of
# these emojis. Used to terminate a test case's "details" range so the
# Regression Checklist doesn't get sucked into the last edge case.
# 🔐 is the security negative section, which the renderer emits between the
# integration and regression banners. It has to be listed here or the whole
# security section is swallowed into the last integration case's details
# range — the exact failure this tuple exists to prevent for the regression
# checklist.
_SECTION_PREFIXES = ('✅', '🔍', '🔗', '🔐', '🔄')


def _adf_paragraph_text(node: dict) -> str:
    return "".join(
        (child.get("text") or "") for child in node.get("content", [])
        if child.get("type") == "text"
    )


def _test_case_title(node: dict) -> str | None:
    """Return the plain title if `node` is a `**N. Title**` paragraph."""
    if node.get("type") != "paragraph":
        return None
    children = node.get("content", [])
    if not children:
        return None
    first = children[0]
    if first.get("type") != "text":
        return None
    if not any(m.get("type") == "strong" for m in first.get("marks", [])):
        return None
    text = _adf_paragraph_text(node).strip()
    if not _TEST_CASE_TITLE_RE.match(text):
        return None
    return text


def _is_section_heading(node: dict) -> bool:
    if node.get("type") not in ("paragraph", "heading"):
        return False
    return _adf_paragraph_text(node).strip().startswith(_SECTION_PREFIXES)


def _is_divider_paragraph(node: dict) -> bool:
    if node.get("type") != "paragraph":
        return False
    text = _adf_paragraph_text(node).strip()
    return bool(text) and all(c == "─" for c in text)


def _is_regression_checklist_heading(node: dict) -> bool:
    if node.get("type") not in ("paragraph", "heading"):
        return False
    return _adf_paragraph_text(node).strip().startswith("🔄")


def _collect_until_next_section(nodes: list, start: int) -> tuple[list, int]:
    """Walk forward collecting details until the next test case title or
    section heading. Dividers are skipped. Returns (details, next_index)."""
    details: list = []
    j = start
    n = len(nodes)
    while j < n:
        nxt = nodes[j]
        if _is_divider_paragraph(nxt):
            j += 1
            continue
        if _test_case_title(nxt) is not None or _is_section_heading(nxt):
            break
        # Details land in a nestedExpand, which accepts no table node.
        details.extend(_table_as_paragraphs(nxt) if nxt.get("type") == "table" else [nxt])
        j += 1
    if not details:
        details = [{"type": "paragraph", "content": [{"type": "text", "text": ""}]}]
    return details, j


def _group_test_cases_into_nested_expands(nodes: list) -> list:
    """Wrap each `**N. Title**` paragraph plus its trailing details in an ADF
    `nestedExpand`, so reviewers see titles after the first click and steps
    only after clicking a specific case. The Regression Checklist banner is
    also wrapped so its bullets stay hidden until the section is opened.
    `──` dividers are dropped — the collapse boundary already delineates
    each case.
    """
    result: list = []
    i = 0
    n = len(nodes)
    while i < n:
        node = nodes[i]
        if _is_divider_paragraph(node):
            i += 1
            continue
        if _is_regression_checklist_heading(node):
            details, i = _collect_until_next_section(nodes, i + 1)
            title = _adf_paragraph_text(node).strip()
            result.append({
                "type": "nestedExpand",
                "attrs": {"title": title},
                "content": details,
            })
            continue
        title = _test_case_title(node)
        if title is None:
            result.append(node)
            i += 1
            continue
        details, i = _collect_until_next_section(nodes, i + 1)
        result.append({
            "type": "nestedExpand",
            "attrs": {"title": title},
            "content": details,
        })
    return result


def _wrap_body_in_expand(adf_doc: dict, marker: str = TEST_PLAN_MARKER,
                         title: str = TEST_PLAN_EXPAND_TITLE) -> dict:
    """Wrap everything after the marker paragraph in an ADF `expand` node.

    Keeps the marker paragraph as content[0] so existing comment-update detection
    (which reads content[0]'s text) continues to work. Inside the outer expand,
    each test case is further wrapped in a `nestedExpand` so reviewers see only
    titles until they click a specific case.
    """
    content = adf_doc.get("content", [])
    if len(content) < 2:
        return adf_doc
    first = content[0]
    if first.get("type") != "paragraph":
        return adf_doc
    first_text = "".join(
        (node.get("text") or "") for node in first.get("content", [])
        if node.get("type") == "text"
    )
    if marker not in first_text:
        return adf_doc
    # An index comment's link to the full plan stays visible beside the marker.
    visible = [first]
    rest = content[1:]
    while rest and rest[0].get("type") == "paragraph" and _adf_paragraph_text(
        rest[0]
    ).startswith(PLAN_ATTACHMENT_PREFIX):
        visible.append(rest[0])
        rest = rest[1:]
    inner = _group_test_cases_into_nested_expands(rest)
    return {
        **adf_doc,
        "content": [
            *visible,
            {
                "type": "expand",
                "attrs": {"title": title},
                "content": inner,
            },
        ],
    }


# Directories whose files are never worth diffing (generated, tooling, agent config)
_SKIP_PATCH_DIRS = frozenset({'.agents', '.claude', '.cursor', 'scripts', 'tooling', 'node_modules'})
# File extensions that are runtime source code. A language missing here is
# invisible to the generator: until 2026-10-07 `.cs` was absent, so every .NET
# backend PR reached the prompt as a bare file list and every API case on
# SK-2687 hedged its status code as "unverified".
_RUNTIME_EXTENSIONS = (
    '.tsx', '.ts', '.jsx', '.js', '.mjs', '.cjs', '.vue', '.svelte',
    '.py', '.swift', '.kt', '.cs', '.java', '.go', '.rb', '.php',
)
# Test code, by directory segment (`__tests__/`, a .NET `Foo.Tests/` or
# `Foo.UnitTests/` project) or by file name, across those languages.
_TEST_DIR_SEGMENTS = frozenset({'test', 'tests', '__tests__', 'spec', 'specs'})
_TEST_DIR_SUFFIXES = ('.tests', '.test', '.unittests', '.integrationtests', '.specs')
_TEST_FILE_SUFFIXES = (
    '.test.ts', '.test.tsx', '.spec.ts', '.spec.tsx', '.test.js', '.test.jsx', '.spec.js',
    '_test.go', '_spec.rb', '_test.rb',
)
# CamelCase languages name tests `FooTests.cs` / `FooTest.java`. Matched
# case-sensitively, or `Latest.cs` and `Contest.java` would vanish as tests.
_CAMEL_TEST_FILE_SUFFIXES = tuple(
    f'{stem}{ext}' for stem in ('Test', 'Tests')
    for ext in ('.cs', '.java', '.kt', '.swift', '.php')
)
# Substrings in a filename that indicate it's a config/tooling file, not runtime code
_CONFIG_INDICATORS = ('config.', 'eslint', 'tsconfig', 'vite.', 'webpack.', 'jest.', 'vitest.', 'rollup.')


def _extract_repo_from_url(url: str | None) -> str | None:
    """Extract 'owner/repo' from a GitHub PR URL."""
    if not url:
        return None
    match = re.match(r"https?://(?:www\.)?github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/\d+", url)
    if match:
        return match.group(1)
    return None


def _github_pr_status(gh_details) -> str:
    """Map a GitHub PR payload to the status vocabulary this codebase uses.

    ``DECLINED`` is the term for closed-without-merging — inherited from
    Jira's dev-status API, which is the other producer of this field.
    ``src.app.source_grounding`` reads both vocabularies.
    """
    if gh_details.merged:
        return "MERGED"
    if (gh_details.state or "").lower() == "open":
        return "OPEN"
    return "DECLINED"


def _is_patchable_file(filename: str) -> bool:
    """Return True for runtime source files worth including diff patches for.

    Excludes config files, tooling, generated docs, and test infrastructure
    so the LLM only sees diffs that describe actual feature behaviour changes.
    """
    parts = filename.lower().split('/')
    if parts[0] in _SKIP_PATCH_DIRS:
        return False
    basename = parts[-1]
    for indicator in _CONFIG_INDICATORS:
        if indicator in basename:
            return False
    if basename.endswith(_TEST_FILE_SUFFIXES):
        return False
    if filename.rsplit('/', 1)[-1].endswith(_CAMEL_TEST_FILE_SUFFIXES):
        return False
    if any(d in _TEST_DIR_SEGMENTS or d.endswith(_TEST_DIR_SUFFIXES) for d in parts[:-1]):
        return False
    return basename.endswith(_RUNTIME_EXTENSIONS)


async def _attach_full_files(github_client, pr_obj) -> None:
    """Give each diffed file its whole text at the PR's head commit.

    Only when `full_file_grounding` is on, and only for files whose diff the
    generator already gets — the same runtime-source filter, so a test project
    or a config file does not ride in on the bigger budget. A file GitHub would
    not return keeps `full_content=None` and is shown as its diff alone.
    """
    if not settings.full_file_grounding or not pr_obj.head_sha or not pr_obj.repository:
        return
    files = [fc for fc in (pr_obj.files_changed or []) if fc.patch and fc.status != "removed"]
    if not files:
        return
    got = await github_client.fetch_files_at_ref(
        pr_obj.repository, pr_obj.head_sha, [fc.filename for fc in files])
    for fc in files:
        fc.full_content = got.get(fc.filename)


# Bounce-back detection: a "bounce" is a status transition that drops the
# ticket back to a "needs more dev work" state AFTER it had already been
# pushed to a downstream review/test state. Names are matched lowercase.
_BOUNCE_BACKWARD_TARGETS: frozenset[str] = frozenset({
    "to do", "todo", "backlog", "open", "reopened", "in progress",
})
_BOUNCE_ADVANCED_TOKENS: tuple[str, ...] = (
    "qa", "uat", "test", "ready for", "verify", "verification", "release", "stage", "done",
)


def _is_advanced_status(name: str | None) -> bool:
    if not name:
        return False
    n = name.lower()
    return any(token in n for token in _BOUNCE_ADVANCED_TOKENS)


def _is_backward_target(name: str | None) -> bool:
    if not name:
        return False
    return name.strip().lower() in _BOUNCE_BACKWARD_TARGETS


def _parse_jira_timestamp(ts: str | None):
    """Parse Jira's ISO-8601 timestamps (handles trailing Z and ±HHMM offsets)."""
    if not ts:
        return None
    from datetime import datetime
    s = ts.strip()
    # Jira returns "...+0000" — datetime.fromisoformat needs "+00:00" pre-3.11.
    if len(s) >= 5 and (s[-5] in "+-") and s[-3] != ":":
        s = s[:-2] + ":" + s[-2:]
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        return None


def _trim_to_boundary(text: str, max_len: int) -> str:
    """Trim `text` to at most `max_len` chars, ending on a natural boundary.

    Prefers a paragraph break, then sentence end, then word break — avoids
    cuts like "just not visible o..." that make the UI look broken. Appends
    an ellipsis marker only when trimming actually occurred.
    """
    if len(text) <= max_len:
        return text
    window = text[:max_len]
    for boundary in ("\n\n", ". ", "! ", "? ", "\n", " "):
        idx = window.rfind(boundary)
        if idx >= max_len // 2:  # don't collapse to an unhelpfully short stub
            cut = idx + (len(boundary) if boundary in ("\n\n", "\n") else 1)
            return window[:cut].rstrip() + "…"
    return window.rstrip() + "…"


def _find_bounce_reason(
    comments_data: list[dict],
    transition_ts: str,
    transition_author: str | None,
    *,
    state_entry_ts: str | None = None,
    dev_names: frozenset[str] | None = None,
) -> str | None:
    """Find the comment most likely to explain a bounce-back transition.

    Two-tier heuristic:

    1. Close window (±6h): the transitioner or a reviewer often comments in
       the same session as the bounce. Same-author gets a 30-minute bonus.

    2. Reviewed-state fallback: when nothing lands in the close window, the
       reason is often the QA/UAT feedback that was raised days or weeks
       earlier and never got resolved. Look at comments posted between when
       the ticket entered its reviewed state (``state_entry_ts``) and the
       bounce, preferring non-dev voices (``dev_names``) since the dev's own
       replies usually just acknowledge the reviewer, not explain the bounce.
    """
    from datetime import timedelta

    target = _parse_jira_timestamp(transition_ts)
    if not target or not comments_data:
        return None

    window = timedelta(hours=6)
    state_entry = _parse_jira_timestamp(state_entry_ts) if state_entry_ts else None

    close_best: tuple[float, dict] | None = None  # (score, comment)
    fallback_best: tuple[float, dict] | None = None

    for c in comments_data:
        c_ts = _parse_jira_timestamp(c.get("created"))
        if not c_ts:
            continue
        # Never quote ourselves back as the reason a ticket bounced. The bot
        # posts its plan to the same ticket, often within the close window, so
        # the nearest-comment heuristic would otherwise hand the generator its
        # own plan as "why QA sent this back" — and that text goes straight
        # into the next prompt via _render_bounce_entries.
        if carries_bot_plan_marker(extract_text_from_adf(c.get("body"))):
            continue
        author = ((c.get("author") or {}).get("displayName")
                  or (c.get("author") or {}).get("emailAddress"))
        delta = c_ts - target

        if abs(delta) <= window:
            # Same author + posted within the window: prefer those (slight bonus)
            score = abs(delta.total_seconds())
            if transition_author and author == transition_author:
                score -= 60 * 30  # 30-minute bonus for matching author
            if close_best is None or score < close_best[0]:
                close_best = (score, c)
        elif state_entry and state_entry <= c_ts < target:
            # Fallback: comment posted while the ticket sat in its reviewed
            # state. Prefer non-dev voices (a reviewer's actual complaint
            # beats the dev's "will check" reply); recency breaks ties.
            is_dev = bool(dev_names and author and author in dev_names)
            # Lower wins. Recency component is negative-timestamp so newer
            # comments score lower. Dev penalty must dominate any recency
            # gap, so use a year of seconds — bigger than any realistic window.
            recency = -c_ts.timestamp()
            dev_penalty = 60 * 60 * 24 * 365 if is_dev else 0
            score = recency + dev_penalty
            if fallback_best is None or score < fallback_best[0]:
                fallback_best = (score, c)

    best = close_best or fallback_best
    if not best:
        return None

    body_text = extract_text_from_adf(best[1].get("body", {}))
    if not body_text or not body_text.strip():
        return None
    return _trim_to_boundary(body_text.strip(), 2000)


def _extract_bounce_history(
    changelog_histories: list[dict],
    comments_data: list[dict],
    *,
    dev_names: frozenset[str] | None = None,
) -> list[BounceEvent]:
    """Scan the changelog for QA/UAT → ToDo style regressions and pair each with a reason.

    ``dev_names`` — display names treated as "the developer" when picking a
    bounce reason from older comments; lets the reviewed-state fallback
    prefer QA/UAT feedback over the dev's own replies.
    """
    events: list[BounceEvent] = []
    saw_advanced = False
    # Most recent time the ticket entered each named status. Used to bound
    # the reviewed-state fallback when the bounce has no close-window comment.
    status_entry_ts: dict[str, str] = {}

    # Jira's real API returns histories newest-first, but the "state entry"
    # tracking above only makes sense when we walk time forward. Sort by
    # created — unparseable / missing timestamps sink to the end so they
    # don't corrupt the earlier ordering.
    def _sort_key(h: dict) -> tuple[int, float]:
        dt = _parse_jira_timestamp(h.get("created"))
        return (0, dt.timestamp()) if dt else (1, 0.0)

    sorted_histories = sorted(changelog_histories, key=_sort_key)

    for history in sorted_histories:
        created = history.get("created")
        author = (history.get("author") or {}).get("displayName")
        for item in history.get("items", []):
            if item.get("field") != "status":
                continue
            from_status = item.get("fromString") or ""
            to_status = item.get("toString") or ""
            if _is_advanced_status(to_status):
                saw_advanced = True
            if to_status and created:
                status_entry_ts[to_status] = created
            if (
                saw_advanced
                and _is_backward_target(to_status)
                and _is_advanced_status(from_status)
            ):
                events.append(
                    BounceEvent(
                        from_status=from_status,
                        to_status=to_status,
                        timestamp=created or "",
                        author=author,
                        reason=_find_bounce_reason(
                            comments_data,
                            created,
                            author,
                            state_entry_ts=status_entry_ts.get(from_status),
                            dev_names=dev_names,
                        ),
                    )
                )
    return events


# Defined beside the shared auth helpers so scripts can raise it too.
JiraAuthError = jira_auth.JiraAuthError


class JiraNotFoundError(Exception):
    """Raised when the requested issue does not exist."""


class JiraConnectionError(Exception):
    """Raised when Jira is unreachable or times out."""


class JiraContentLimitError(Exception):
    """Raised when Jira rejects content as too large (CONTENT_LIMIT_EXCEEDED)."""


def _uploads_in_request_order(
    uploaded: object, files: list[tuple[str, bytes, str]]
) -> list[dict]:
    """Return Jira's attachment objects in the order the files were sent.

    `POST /rest/api/3/issue/{key}/attachments` takes every file in one
    multipart request and echoes back a list, but Atlassian documents no
    ordering guarantee for that list — and the comment builder renders
    screenshots in exactly the order it receives them, so a reshuffled
    response would silently reshuffle the tester's screenshots. Re-key
    the response by filename, consuming duplicates in turn (Jira happily
    stores two attachments with the same name), so attach order is what
    lands in the comment. Anything Jira renamed on the way in, or an
    unexpected response shape, keeps its server-side position at the end
    rather than being dropped.
    """
    if not isinstance(uploaded, list):
        return []
    by_name: dict[str, list[dict]] = {}
    for entry in uploaded:
        if not isinstance(entry, dict):
            continue
        by_name.setdefault(str(entry.get("filename") or ""), []).append(entry)
    ordered: list[dict] = []
    for name, _content, _mime in files:
        queue = by_name.get(name)
        if queue:
            ordered.append(queue.pop(0))
    placed = {id(entry) for entry in ordered}
    leftovers = [
        entry
        for entry in uploaded
        if isinstance(entry, dict) and id(entry) not in placed
    ]
    return ordered + leftovers


class JiraClient:
    def __init__(self) -> None:
        self.base_url = settings.jira_url.rstrip("/")
        self.email = settings.jira_username
        self.token = settings.jira_api_token

        auth_bytes = f"{self.email}:{self.token}".encode("utf-8")
        self._auth_header = base64.b64encode(auth_bytes).decode("utf-8")

    def _parse_auth_error(self, response: httpx.Response) -> tuple[str, str]:
        """
        Parse authentication error from Jira response.

        Returns:
            Tuple of (error_message, error_type)
        """
        kind = jira_auth.auth_failure_kind(401, response)
        return jira_auth.JIRA_401_MESSAGE, kind

    def _headers(self) -> dict[str, str]:
        # No credentials means every call runs as an anonymous user, and an
        # anonymous JQL search answers 200 with no issues: an empty queue,
        # not an error. Refuse before any request is made.
        if not jira_auth.credentials_configured(self.base_url, self.email, self.token):
            raise JiraAuthError(jira_auth.JIRA_MISSING_MESSAGE, status_code=401,
                                error_type="missing")
        return {
            "Accept": "application/json",
            "Authorization": f"Basic {self._auth_header}",
        }

    async def _ensure_authenticated(self, response: httpx.Response) -> None:
        """Raise JiraAuthError when a search was answered to nobody.

        Jira Cloud does not 401 a bad Basic login on /search/jql or
        /project/search: it runs them anonymously and returns 200 with no
        issues (2026-12-28, expired JIRA_API_TOKEN: /myself 401, every sweep
        "0 tickets"). Call this on every list-returning search before its
        result is trusted.

        Cost: nothing on the normal path. An authenticated answer carries
        ``x-aaccountid``; only an answer without it pays one /myself, and a
        good /myself is trusted for ``jira_auth.AUTH_CONFIRM_TTL_S`` so a proxy that
        strips the header costs one call per few minutes, not one per search.
        """
        code = response.status_code
        if code in (401, 403):
            raise JiraAuthError(
                jira_auth.auth_failure_message(code), status_code=code,
                error_type=jira_auth.auth_failure_kind(code, response))
        # A 404 is checked too: an anonymous caller cannot see a private
        # issue, so a refused token also reads as "issue not found".
        if code >= 300 and code != 404:
            return
        if jira_auth.looks_authenticated(response):
            jira_auth.mark_auth_confirmed()
            return
        if jira_auth.login_failed_header(response):
            raise JiraAuthError(jira_auth.JIRA_ANONYMOUS_MESSAGE, status_code=401,
                                error_type="invalid")
        if jira_auth.auth_recently_confirmed():
            return
        await self._confirm_auth_via_myself()

    async def _confirm_auth_via_myself(self) -> None:
        """One /myself read; raises JiraAuthError if Jira refuses the token.

        A network failure or 5xx here says nothing about the token, so it is
        logged and the search result stands.
        """
        try:
            async with retrying_client(timeout=10) as client:
                r = await client.get(f"{self.base_url}/rest/api/3/myself",
                                     headers=self._headers())
        except (httpx.ConnectError, httpx.TimeoutException) as exc:
            logger.warning("Jira auth confirm via /myself failed to connect: %s", exc)
            return
        if r.status_code in (401, 403):
            jira_auth.clear_auth_confirmed()
            message = (jira_auth.JIRA_ANONYMOUS_MESSAGE if r.status_code == 401
                       else jira_auth.JIRA_403_MESSAGE)
            raise JiraAuthError(message, status_code=r.status_code,
                                error_type=jira_auth.auth_failure_kind(r.status_code, r))
        if r.status_code == 200:
            jira_auth.mark_auth_confirmed()
        else:
            logger.warning("Jira auth confirm via /myself returned %d", r.status_code)

    async def search_open_bug_candidates(self, ticket_key: str, phrases: list[str]) -> list[dict]:
        if not re.fullmatch(r"[A-Z][A-Z0-9_]*-\d+", ticket_key):
            raise ValueError("Invalid source issue key")
        project_keys = sorted({ticket_key.rsplit("-", 1)[0],
                               *(key.strip().upper() for key in settings.uat_bug_project_keys)})
        if any(not re.fullmatch(r"[A-Z][A-Z0-9_]*", key) for key in project_keys):
            raise ValueError("UAT bug projects must be Jira project keys")
        projects = ", ".join(f'"{key}"' for key in project_keys)
        clauses = [f'issue in linkedIssues("{ticket_key}")']
        clauses.extend(f'text ~ "{phrase}"' for phrase in phrases)
        jql = (f'project in ({projects}) AND issuetype = Bug AND statusCategory != Done AND (' +
               " OR ".join(clauses) + ") ORDER BY created DESC")
        async with retrying_client(timeout=8) as client:
            response = await client.post(
                f"{self.base_url}/rest/api/3/search/jql", headers=self._headers(),
                json={"jql": jql, "fields": ["summary"], "maxResults": 20})
            response.raise_for_status()
            await self._ensure_authenticated(response)
        return [{"key": issue["key"], "summary": issue["fields"]["summary"]}
                for issue in response.json()["issues"] if issue["key"].rsplit("-", 1)[0] in project_keys]

    async def create_uat_bug(self, source_key: str, summary: str, description: str) -> str:
        """Create a bug and its Relates link in one Jira request."""
        fields = {
            "project": {"key": source_key.split("-")[0]},
            "issuetype": {"name": "Bug"},
            "summary": summary,
            "description": markdown_to_adf(description),
            "assignee": None,
        }
        update = {"issuelinks": [{"add": {"type": {"name": "Relates"},
                                          "outwardIssue": {"key": source_key}}}]}
        # A lost response may mean Jira already created the issue.
        async with retrying_client(timeout=25, transport=httpx.AsyncHTTPTransport()) as client:
            response = await client.post(f"{self.base_url}/rest/api/3/issue", headers=self._headers(),
                                         json={"fields": fields, "update": update})
            response.raise_for_status()
        return response.json()["key"]

    async def _get_development_info(
        self, issue_id: str, issue_key: str, *, enrich: bool = True
    ) -> tuple[DevelopmentInfo | None, bool]:
        """
        Fetch development information (commits, PRs, branches) for a Jira issue.

        This uses the internal dev-status API which is unofficial and may change.

        Returns ``(info, unavailable)``. ``info`` is None when the ticket has no
        linked development work; ``unavailable`` says the endpoint never
        answered, so None means "we don't know" rather than "there is none".

        The two used to be the same None, and `require_source_grounding` then
        turned a Jira blip into "No implementation was found for this ticket —
        link a pull request", a confident claim about a ticket that may well
        have a merged PR. Only a 404 is evidence of absence; a 429, a 5xx or a
        timeout is evidence of nothing.

        Note: This works with GitHub, Bitbucket, and other integrations.
        For Bitbucket, use applicationType='stash' (legacy naming).

        ``enrich=False`` returns the PRs as Jira's development panel lists
        them (title, branch, status, URL) without reading GitHub, so a caller
        can choose which PRs are worth a diff before paying for one — see
        ``enrich_pull_request``.
        """
        commits: list[Commit] = []
        pull_requests: list[PullRequest] = []
        branches: list[str] = []
        unavailable = False

        # Try to fetch development summary first to check what's available
        summary_url = (
            f"{self.base_url}/rest/dev-status/latest/issue/summary?issueId={issue_id}"
        )

        try:
            async with retrying_client(timeout=10) as client:
                summary_response = await client.get(
                    summary_url, headers=self._headers()
                )

                # 404 means Jira has no dev-status record for the issue —
                # genuine absence. Anything else (429, 5xx) means we were not
                # told, which is not the same answer.
                if summary_response.status_code != 200:
                    return None, summary_response.status_code != 404

                summary_data = summary_response.json()

                # Check which application types are available from the summary
                # Common types: GitHub, github, githubenterprise, stash (Bitbucket), etc.
                application_types = []

                # Extract application types from byInstanceType across all data types
                summary_info = summary_data.get("summary", {})
                for data_type in ["repository", "pullrequest", "branch"]:
                    if data_type in summary_info:
                        by_instance = summary_info[data_type].get("byInstanceType", {})
                        for app_type in by_instance.keys():
                            if app_type not in application_types:
                                application_types.append(app_type)

                # Fetch detailed info for each application type
                for app_type in set(application_types):
                    # Fetch commits/repository info
                    repo_url = f"{self.base_url}/rest/dev-status/latest/issue/detail"
                    repo_params = {
                        "issueId": issue_id,
                        "applicationType": app_type,
                        "dataType": "repository",
                    }

                    repo_response = await client.get(
                        repo_url, headers=self._headers(), params=repo_params
                    )

                    if repo_response.status_code == 200:
                        repo_data = repo_response.json()
                        extracted_commits = self._extract_commits(repo_data)
                        extracted_branches = self._extract_branches(repo_data)
                        commits.extend(extracted_commits)
                        branches.extend(extracted_branches)
                    else:
                        # The summary said this application type had data and
                        # the detail call wouldn't say what. Partial silence is
                        # still silence.
                        unavailable = True
                        logger.warning(
                            "Dev-status repository detail for %s returned %s",
                            issue_key, repo_response.status_code,
                        )

                    # Fetch pull request info
                    pr_url = f"{self.base_url}/rest/dev-status/latest/issue/detail"
                    pr_params = {
                        "issueId": issue_id,
                        "applicationType": app_type,
                        "dataType": "pullrequest",
                    }

                    pr_response = await client.get(
                        pr_url, headers=self._headers(), params=pr_params
                    )

                    if pr_response.status_code == 200:
                        pr_data = pr_response.json()
                        extracted_prs = await self._extract_pull_requests(
                            pr_data, enrich=enrich
                        )
                        pull_requests.extend(extracted_prs)
                    else:
                        unavailable = True
                        logger.warning(
                            "Dev-status pull-request detail for %s returned %s",
                            issue_key, pr_response.status_code,
                        )

        except Exception as e:
            # Never block the main flow on dev-status — but say that we were
            # blocked, so nobody downstream reads this as "no PRs exist".
            logger.warning(f"Dev-status API error for {issue_key}: {type(e).__name__}: {e}")
            return None, True

        # Return None if no development info was found
        if not commits and not pull_requests and not branches:
            return None, unavailable

        # Fetch repository context from the first GitHub PR (Phase 4)
        repository_context = None
        github_client = GitHubClient() if settings.github_token and enrich else None
        if github_client:
            for pr in pull_requests:
                if pr.url and "github.com" in pr.url:
                    try:
                        repository_context = await github_client.fetch_repository_context(pr.url)
                        if repository_context:
                            logger.info("Fetched repository context (README, test examples)")
                            break  # Only fetch once from the first GitHub PR
                    except Exception as e:
                        logger.warning(f"Failed to fetch repository context: {e}")

        return DevelopmentInfo(
            commits=commits,
            pull_requests=pull_requests,
            branches=branches,
            repository_context=repository_context,
        ), unavailable

    def _extract_commits(self, repo_data: dict) -> list[Commit]:
        """Extract commit information from repository data."""
        commits = []
        details = repo_data.get("detail", [])

        for detail in details:
            repositories = detail.get("repositories", [])
            for repo in repositories:
                repo_commits = repo.get("commits", [])
                for commit in repo_commits:
                    commits.append(
                        Commit(
                            message=commit.get("message", ""),
                            author=commit.get("author", {}).get("name"),
                            date=commit.get("authorTimestamp"),
                            url=commit.get("url"),
                        )
                    )

        return commits

    def _extract_branches(self, repo_data: dict) -> list[str]:
        """Extract branch names from repository data."""
        branches = []
        details = repo_data.get("detail", [])

        for detail in details:
            repositories = detail.get("repositories", [])
            for repo in repositories:
                repo_branches = repo.get("branches", [])
                for branch in repo_branches:
                    branch_name = branch.get("name")
                    if branch_name:
                        branches.append(branch_name)

        return branches

    async def _extract_pull_requests(
        self, pr_data: dict, *, enrich: bool = True
    ) -> list[PullRequest]:
        """
        Extract pull request information from PR data.

        If GitHub token is configured and ``enrich`` is set, enriches PRs
        with GitHub API data.
        """
        pull_requests = []
        details = pr_data.get("detail", [])

        # Initialize GitHub client if token is available
        github_client = GitHubClient() if settings.github_token and enrich else None

        for detail in details:
            prs = detail.get("pullRequests", [])
            for pr in prs:
                pr_url = pr.get("url")

                # Create basic PR object from Jira
                jira_author = pr.get("author", {})
                pr_obj = PullRequest(
                    title=pr.get("name", ""),
                    status=pr.get("status", "UNKNOWN"),
                    url=pr_url,
                    source_branch=pr.get("source", {}).get("branch"),
                    destination_branch=pr.get("destination", {}).get("branch"),
                    repository=_extract_repo_from_url(pr_url),
                    author=jira_author.get("name") or jira_author.get("displayName") if isinstance(jira_author, dict) else None,
                )

                if github_client:
                    await self._enrich_pull_request(github_client, pr_obj)

                pull_requests.append(pr_obj)

        return pull_requests

    async def enrich_pull_request(self, pr_obj: PullRequest) -> None:
        """Add GitHub's diff, files, comments and authoritative state to a PR
        read with ``enrich=False``. No-op without a GitHub token."""
        if settings.github_token:
            await self._enrich_pull_request(GitHubClient(), pr_obj)

    async def _enrich_pull_request(self, github_client, pr_obj: PullRequest) -> None:
        pr_url = pr_obj.url
        if pr_url and "github.com" in pr_url:
            try:
                gh_details = await github_client.fetch_pr_details(pr_url, include_patch=True, include_comments=True)
                if not gh_details:
                    # fetch_pr_details returns None for every failure.
                    # We got here with a client, so a token exists and
                    # this is a refusal, not an absent configuration.
                    pr_obj.github_enrichment_failed = True
                    logger.warning(
                        "GitHub returned no detail for %s; its diff is "
                        "missing from this plan", pr_url,
                    )
                if gh_details:
                    pr_obj.github_description = gh_details.description
                    # GitHub is the authority on state; Jira's
                    # dev-status mirror can lag by hours, and a stale
                    # "OPEN" on a PR that was closed unmerged is
                    # exactly what let SK-2563 be planned from an
                    # abandoned branch. Overwrite, don't merge.
                    pr_obj.status = _github_pr_status(gh_details)
                    pr_obj.number = gh_details.number
                    pr_obj.head_sha = gh_details.head_sha
                    pr_obj.merge_commit_sha = gh_details.merge_commit_sha
                    pr_obj.base_sha = gh_details.base_sha
                    if gh_details.author:
                        pr_obj.author = gh_details.author
                    pr_obj.files_changed = [
                        FileChange(
                            filename=fc.filename,
                            status=fc.status,
                            additions=fc.additions,
                            deletions=fc.deletions,
                            changes=fc.changes,
                            # Only keep the patch for runtime source files;
                            # config/tooling diffs add noise without value.
                            patch=fc.patch if (fc.patch and _is_patchable_file(fc.filename)) else None,
                        )
                        for fc in gh_details.files_changed
                    ]
                    pr_obj.total_additions = gh_details.total_additions
                    pr_obj.total_deletions = gh_details.total_deletions
                    await _attach_full_files(github_client, pr_obj)
                    pr_obj.comments = [
                        PRComment(
                            author=comment.author,
                            body=comment.body,
                            created_at=comment.created_at,
                            comment_type=comment.comment_type,
                        )
                        for comment in gh_details.comments
                    ]
                    pr_obj.merged_at = gh_details.merged_at
                    logger.info(
                        f"Enriched PR {pr_obj.title} with GitHub data: "
                        f"{len(gh_details.files_changed)} files changed, {len(gh_details.comments)} comments"
                    )
            except Exception as e:
                pr_obj.github_enrichment_failed = True
                logger.warning(f"Failed to enrich PR with GitHub data: {e}")

    async def _find_prs_from_text(
        self,
        description: str | None,
        comments_data: list[dict],
        existing_pr_urls: set[str],
    ) -> list[PullRequest]:
        """
        Fallback PR discovery: scan ticket description and comments for GitHub PR URLs.

        Used when the Jira dev-status API returns no linked PRs, e.g. when a developer
        manually pastes a PR link in the description or a comment instead of using the
        official Jira-GitHub integration.

        Args:
            description: The ticket description (raw ADF or plain text)
            comments_data: Raw comment objects from Jira API (ADF format bodies)
            existing_pr_urls: PR URLs already found via dev-status (to skip duplicates)

        Returns:
            List of PullRequest objects for newly-found URLs, enriched with GitHub data
            if a token is available.
        """
        # One extractor for every reader of "the ticket's PRs" (pr_links): ADF
        # smart links and link-mark hrefs included, scoped to the team's orgs.
        existing = {canonical_pr_url(u) or u for u in existing_pr_urls}
        found = pr_urls_in(description, comments_data)
        new_urls = [u for u in found if u not in existing]
        if not new_urls:
            return []

        github_client = GitHubClient() if settings.github_token else None
        pull_requests = []

        for pr_url in new_urls:
            pr_obj = PullRequest(
                title=pr_url,  # fallback; overwritten below if GitHub enrichment succeeds
                status="UNKNOWN",
                url=pr_url,
                repository=_extract_repo_from_url(pr_url),
            )

            if github_client:
                try:
                    gh_details = await github_client.fetch_pr_details(
                        pr_url, include_patch=True, include_comments=True
                    )
                    if gh_details:
                        pr_obj.title = gh_details.title or pr_url
                        pr_obj.status = _github_pr_status(gh_details)
                        pr_obj.number = gh_details.number
                        pr_obj.head_sha = gh_details.head_sha
                        pr_obj.merge_commit_sha = gh_details.merge_commit_sha
                        pr_obj.base_sha = gh_details.base_sha
                        if gh_details.author:
                            pr_obj.author = gh_details.author
                        pr_obj.github_description = gh_details.description
                        pr_obj.files_changed = [
                            FileChange(
                                filename=fc.filename,
                                status=fc.status,
                                additions=fc.additions,
                                deletions=fc.deletions,
                                changes=fc.changes,
                                patch=fc.patch if (fc.patch and _is_patchable_file(fc.filename)) else None,
                            )
                            for fc in gh_details.files_changed
                        ]
                        pr_obj.total_additions = gh_details.total_additions
                        pr_obj.total_deletions = gh_details.total_deletions
                        await _attach_full_files(github_client, pr_obj)
                        pr_obj.comments = [
                            PRComment(
                                author=comment.author,
                                body=comment.body,
                                created_at=comment.created_at,
                                comment_type=comment.comment_type,
                            )
                            for comment in gh_details.comments
                        ]
                        pr_obj.merged_at = gh_details.merged_at
                        logger.info(
                            f"Enriched text-linked PR '{pr_obj.title}': "
                            f"{len(gh_details.files_changed)} files changed"
                        )
                except Exception as e:
                    logger.warning(f"Failed to enrich text-linked PR {pr_url}: {e}")

            pull_requests.append(pr_obj)

        return pull_requests

    async def _read_figma(
        self, description: str | None, where: str
    ) -> tuple[FigmaContext | None, dict | None]:
        """(context, status) for the design a description links.

        ``status`` is None when no design is linked. Otherwise it records
        whether the design reached us and, when it did not, why — so a plan
        and its run can tell "no design" from "a design we could not read".
        A missing token is a reason like any other, not silence.
        """
        figma_url = self._extract_figma_url(description) if description else None
        if not figma_url:
            return None, None
        if not settings.figma_token:
            return None, {"linked": True, "included": False, "reason": "no_token",
                          "source": None, "where": where}
        try:
            result = await FigmaClient().fetch_design(figma_url)
        except Exception as e:
            logger.warning(f"Failed to fetch Figma context ({where}): {e}")
            return None, {"linked": True, "included": False, "reason": "error",
                          "source": None, "where": where}
        status = {
            "linked": True,
            "included": result.context is not None,
            "reason": result.reason,
            "source": result.source,
            "where": where,
        }
        if result.stale_reason:
            status["stale_reason"] = result.stale_reason
        return result.context, status

    def _extract_figma_url(self, description: str) -> str | None:
        """
        Extract Figma URL from ticket description.

        Looks for URLs like:
        - https://www.figma.com/file/{key}/...
        - https://figma.com/design/{key}/...
        - https://www.figma.com/proto/{key}/...

        Args:
            description: Ticket description text

        Returns:
            First Figma URL found, or None
        """
        try:
            # Match Figma URLs
            pattern = r"https?://(?:www\.)?figma\.com/(file|design|proto)/[A-Za-z0-9]+[^\s]*"
            match = re.search(pattern, description)
            if match:
                figma_url = match.group(0)
                logger.info(f"Found Figma URL in description: {figma_url}")
                return figma_url
            return None
        except Exception as e:
            logger.warning(f"Error extracting Figma URL: {e}")
            return None

    def _extract_image_attachments(self, attachments_data: list) -> list[Attachment]:
        """Extract image attachments (PNG, JPG, JPEG, GIF) from Jira attachment data."""
        IMAGE_MIME_TYPES = {"image/png", "image/jpeg", "image/jpg", "image/gif"}
        MAX_IMAGE_SIZE = 20 * 1024 * 1024  # 20MB limit for Claude API

        image_attachments = []
        for attachment in attachments_data:
            mime_type = attachment.get("mimeType", "").lower()
            size = attachment.get("size", 0)

            # Only include images within size limit
            if mime_type in IMAGE_MIME_TYPES and size <= MAX_IMAGE_SIZE:
                image_attachments.append(
                    Attachment(
                        filename=attachment.get("filename", ""),
                        mime_type=mime_type,
                        size=size,
                        url=attachment.get("content", ""),
                        thumbnail_url=attachment.get("thumbnail"),
                        created=attachment.get("created"),
                    )
                )

        # Limit to first 3 images to avoid overwhelming the LLM
        return image_attachments[:3]

    def _filter_testing_comments(self, comments_data: list[dict]) -> list[JiraComment]:
        """
        Choose and rank the comments the generator reads.

        1. Take the last 40 comments.
        2. Testing notes come first — "Testing notes", QA notes, kickoff
           research, "how to verify", a manual test plan. These are primary
           sources: SK-2826's note carried the deploy check, the receiver
           setup, four concrete cases and the rollback, and a plan that never
           used it sent the tester somewhere vaguer.
        3. Then scope decisions, then other testing discussion, then the rest.
        4. Return up to 20. This used to be 5 of the last 15, which let a
           keyword count decide whether the one note that mattered was read.

        Excludes comments created by this tool (identified by marker). Every
        comment keeps its Jira id so the plan can cite it.

        Args:
            comments_data: List of comment objects from Jira API

        Returns:
            Up to 20 JiraComment objects, most relevant to testing first
        """
        from .evidence_checks import primary_note_kind

        LIMIT = 20


        # Phrases that indicate a formal manual test plan — prioritized above all others
        FORMAL_TEST_PLAN_MARKERS = [
            'manual test plan',
            'test plan —',
            'test plan:',
            'manual testing plan',
            'test cases:',
            'test cases —',
        ]

        # Phrases that mark a comment as a decision about SCOPE — the work
        # was abandoned, descoped, deferred, or replaced by another approach.
        # Ranked above ordinary testing chatter because such a comment
        # invalidates everything else in the ticket: SK-2563's author said in
        # a Jira comment, a day before the plan was generated, that the
        # defaults migration would not be shipped, and the keyword filter had
        # no reason to prefer that comment over five discussions of edge
        # cases for the migration that was being abandoned.
        SCOPE_DECISION_MARKERS = [
            'closing this pr',
            'closed this pr',
            'not going to ship',
            'no longer needed',
            'no longer shipping',
            'abandon',
            'descope',
            'de-scope',
            'out of scope',
            'instead of',
            'reverted',
            'rolling back',
            'rolled back',
            'wont fix',
            "won't fix",
            'superseded by',
            'replaced by',
            'moved to a separate ticket',
            'split out into',
        ]

        # Testing-related keywords to search for
        TESTING_KEYWORDS = [
            'test', 'testing', 'qa', 'quality', 'verify', 'validation', 'validate',
            'scenario', 'edge case', 'check', 'reproduce', 'steps to', 'regression',
            'acceptance criteria', 'expected behavior', 'actual behavior', 'bug',
            'defect', 'issue', 'problem', 'fails', 'passes', 'coverage'
        ]

        # The most recent 40
        recent_comments = comments_data[-40:]

        parsed_comments = []
        formal_test_plans = []
        scope_decisions = []
        testing_related = []

        for comment_data in recent_comments:
            # Extract author
            author_info = comment_data.get('author', {})
            author = author_info.get('displayName', author_info.get('emailAddress', 'Unknown'))

            # Extract and parse comment body from ADF format
            body_adf = comment_data.get('body', {})
            body_text = extract_text_from_adf(body_adf)

            if not body_text:
                continue

            # Skip comments created by this tool (to avoid circular references).
            # Every kind, not just the single-ticket plan: a batch plan or a
            # batch pointer fed back in here is the same circular reference.
            if carries_bot_plan_marker(body_text) or UAT_RESULTS_MARKER in body_text:
                continue

            # Extract timestamps
            created = comment_data.get('created', '')
            updated = comment_data.get('updated')

            # Create JiraComment object
            jira_comment = JiraComment(
                author=author,
                body=body_text,
                created=created,
                updated=updated,
                author_account_id=author_info.get('accountId'),
                id=str(comment_data['id']) if comment_data.get('id') else None,
            )

            parsed_comments.append(jira_comment)

            body_lower = body_text.lower()

            # Testing notes and formal test plans first (highest priority)
            if primary_note_kind(body_text) or any(
                marker in body_lower for marker in FORMAL_TEST_PLAN_MARKERS
            ):
                formal_test_plans.append(jira_comment)
            elif any(marker in body_lower for marker in SCOPE_DECISION_MARKERS):
                scope_decisions.append(jira_comment)
            elif any(keyword in body_lower for keyword in TESTING_KEYWORDS):
                testing_related.append(jira_comment)

        # Build result: formal plans, then scope decisions, then other
        # testing comments, then the latest. Scope decisions outrank
        # testing chatter because they change what is being built; testing
        # notes only describe how to check it.
        result = list(formal_test_plans)
        for c in scope_decisions:
            if len(result) >= LIMIT:
                break
            if c not in result:
                result.append(c)
        for c in testing_related:
            if len(result) >= LIMIT:
                break
            if c not in result:
                result.append(c)
        for c in parsed_comments:
            if len(result) >= LIMIT:
                break
            if c not in result:
                result.append(c)
        return result

    async def download_image_as_base64(self, image_url: str) -> tuple[str, str] | None:
        """
        Download an image from Jira and return it as base64-encoded string.

        Args:
            image_url: URL of the image to download

        Returns:
            Tuple of (base64_data, media_type) or None if download fails
        """
        try:
            async with retrying_client(timeout=30, follow_redirects=True) as client:
                response = await client.get(image_url, headers=self._headers())
                response.raise_for_status()

                # Encode image as base64
                base64_data = base64.b64encode(response.content).decode("utf-8")
                media_type = response.headers.get("content-type", "image/jpeg")

                return (base64_data, media_type)
        except Exception as e:
            logger.warning(f"Failed to download image from {image_url}: {e}")
            return None

    async def _get_parent_issue(self, issue_key: str) -> ParentIssue | None:
        """
        Fetch parent issue with description, attachments, and Figma context.

        This method fetches the full parent ticket to extract design resources
        (Figma links, image attachments) that are often stored at the parent level
        rather than on individual sub-tasks.

        Note: Does not recursively fetch the parent's parent to avoid deep nesting.

        Args:
            issue_key: The parent issue key (e.g., "PROJ-123")

        Returns:
            ParentIssue object with all resources, or None if fetch fails
        """
        url = f"{self.base_url}/rest/api/3/issue/{issue_key}"
        params = {
            "fields": "summary,description,labels,issuetype,attachment",
            "expand": "renderedFields"
        }

        try:
            async with retrying_client(timeout=20) as client:
                r = await client.get(url, headers=self._headers(), params=params)
                r.raise_for_status()

                data = r.json()
                fields = data.get("fields", {})

                # Extract description with error handling for malformed ADF
                description = fields.get("description")
                description_str = None
                try:
                    description_str = extract_text_from_adf(description)
                except Exception as e:
                    logger.warning(f"Failed to parse ADF description for parent {issue_key}: {e}")
                    # Try to extract raw text as fallback
                    if description and isinstance(description, dict):
                        description_str = str(description.get("text", ""))[:500]  # First 500 chars

                # Extract image attachments from parent
                parent_attachments = self._extract_image_attachments(
                    fields.get("attachment", [])
                )

                # Extract Figma URL from parent description and fetch context.
                # A failure used to be swallowed here with no flag at all, so a
                # parent's unreadable design looked exactly like no design.
                figma_context, figma_status = await self._read_figma(
                    description_str, "parent"
                )
                if figma_context:
                    logger.info(
                        f"Fetched Figma context from parent {issue_key}: "
                        f"{figma_context.file_name}"
                    )

                return ParentIssue(
                    key=data["key"],
                    summary=fields.get("summary", ""),
                    description=description_str if description_str else None,
                    issue_type=fields.get("issuetype", {}).get("name", ""),
                    labels=fields.get("labels", []),
                    attachments=parent_attachments if parent_attachments else None,
                    figma_context=figma_context,
                    figma_status=figma_status,
                )

        except httpx.HTTPStatusError as e:
            # Handle specific HTTP errors with appropriate messages
            if e.response.status_code == 404:
                logger.warning(f"Parent issue {issue_key} not found (404)")
            elif e.response.status_code == 403:
                logger.warning(f"Access denied to parent issue {issue_key} (403)")
            elif e.response.status_code == 401:
                logger.error(f"Authentication failed when fetching parent issue {issue_key} (401)")
            else:
                logger.warning(f"HTTP error {e.response.status_code} fetching parent issue {issue_key}")
            return None
        except httpx.TimeoutException:
            logger.warning(f"Timeout while fetching parent issue {issue_key}")
            return None
        except Exception as e:
            # Catch-all for unexpected errors
            logger.error(f"Unexpected error fetching parent issue {issue_key}: {type(e).__name__}: {e}")
            return None

    # Bound on how many child summaries we ship to the LLM. Parents with more
    # children than this are still handled — we just include the first N in
    # creation order.
    _MAX_CHILDREN_FOR_PROMPT: int = 15
    # Trim each child description before sending it into the prompt. The
    # parent test plan is the only artifact QA sees for many parents, so each
    # child's full scope (including enumerated entry-point / surface lists
    # that often live deep in the description body) needs to reach the LLM.
    # Acceptance criteria are also extracted structurally onto the
    # `ChildIssue.acceptance_criteria` field — see `_get_children` — so the
    # description below is supporting context, not the sole source of truth.
    _CHILD_DESCRIPTION_CHAR_CAP: int = 4000

    async def _get_children(self, issue_key: str) -> list[ChildIssue]:
        """Fetch direct children of `issue_key` (sub-tasks or Epic stories).

        Uses the broad `parent = X` JQL so it works for both Epics (whose
        children are Stories/Tasks linked by epic-parent) and Stories/Tasks
        (whose children are sub-tasks). Returns at most `_MAX_CHILDREN_FOR_PROMPT`
        entries in creation order; failures degrade to an empty list so the
        rest of the ticket fetch still succeeds.
        """
        if not re.match(r"^[A-Z][A-Z0-9_]*-\d+$", issue_key):
            return []

        url = f"{self.base_url}/rest/api/3/search/jql"
        payload = {
            "jql": f"parent = {issue_key} ORDER BY created ASC",
            "fields": ["summary", "description", "issuetype", "status"],
            "maxResults": self._MAX_CHILDREN_FOR_PROMPT,
        }

        try:
            async with retrying_client(timeout=20) as client:
                r = await client.post(
                    url,
                    headers={**self._headers(), "Content-Type": "application/json"},
                    json=payload,
                )
                r.raise_for_status()
                body = r.json()
        except httpx.HTTPStatusError as e:
            logger.warning(
                f"Failed to fetch children for {issue_key} (HTTP {e.response.status_code})"
            )
            return []
        except (httpx.ConnectError, httpx.TimeoutException) as e:
            logger.warning(f"Failed to fetch children for {issue_key}: {e}")
            return []
        except Exception as e:
            logger.error(
                f"Unexpected error fetching children for {issue_key}: {type(e).__name__}: {e}"
            )
            return []

        if not isinstance(body, dict):
            return []
        issues = body.get("issues") or []
        if not isinstance(issues, list):
            return []
        children: list[ChildIssue] = []
        for issue in issues:
            fields = issue.get("fields") or {}
            description = fields.get("description")
            description_str: str | None = None
            try:
                description_str = extract_text_from_adf(description) if description else None
            except Exception:
                # Children with malformed ADF descriptions are still useful as
                # scope signals — drop the description and keep the rest.
                description_str = None
            # Extract ACs from the FULL description before truncation —
            # enumerated entry-point / surface lists otherwise get cut and the
            # parent test plan can no longer ground per-subtask coverage.
            acs = extract_acceptance_criteria(description_str) or None

            if description_str and len(description_str) > self._CHILD_DESCRIPTION_CHAR_CAP:
                description_str = description_str[: self._CHILD_DESCRIPTION_CHAR_CAP] + "..."

            status_field = fields.get("status") or {}
            children.append(
                ChildIssue(
                    key=issue.get("key", ""),
                    summary=fields.get("summary") or "",
                    description=description_str,
                    issue_type=(fields.get("issuetype") or {}).get("name") or "Unknown",
                    status=status_field.get("name"),
                    status_category=(status_field.get("statusCategory") or {}).get("key"),
                    acceptance_criteria=acs,
                )
            )
        return children

    #: Children of one parent read for sibling borrowing. SK-2963 has 33; the
    #: old cap of 8 in creation order read the oldest ones, not the relevant.
    _MAX_SIBLINGS_TO_SCAN = 100

    async def get_sibling_issues(self, parent_key: str) -> list[dict]:
        """Every child of ``parent_key`` (the asking ticket included), with
        what ``sibling_borrow`` needs to judge relevance: summary, plain-text
        description, components, labels and the keys of linked issues.

        One search call, no dev-status and no GitHub. Raises if the list
        cannot be fetched: an empty answer is reported to the tester as "no
        sibling has a PR", so a failure must not look like one.
        """
        if not re.match(r"^[A-Z][A-Z0-9_]*-\d+$", parent_key):
            return []
        async with retrying_client(timeout=20) as client:
            r = await client.post(
                f"{self.base_url}/rest/api/3/search/jql",
                headers={**self._headers(), "Content-Type": "application/json"},
                json={
                    "jql": f"parent = {parent_key} ORDER BY created ASC",
                    "fields": ["summary", "description", "components", "labels",
                               "issuelinks"],
                    "maxResults": self._MAX_SIBLINGS_TO_SCAN,
                },
            )
            r.raise_for_status()
            await self._ensure_authenticated(r)
            issues = (r.json() or {}).get("issues") or []
        out: list[dict] = []
        for i in issues:
            if not (i.get("key") and i.get("id")):
                continue
            f = i.get("fields") or {}
            try:
                description = extract_text_from_adf(f["description"]) if f.get("description") else ""
            except Exception:
                description = ""
            linked = [
                (link.get("inwardIssue") or link.get("outwardIssue") or {}).get("key")
                for link in f.get("issuelinks") or []
            ]
            out.append({
                "key": i["key"],
                "id": i["id"],
                "summary": f.get("summary") or "",
                "description": description or "",
                "components": [c.get("name") for c in f.get("components") or [] if c.get("name")],
                "labels": list(f.get("labels") or []),
                "linked_keys": [k for k in linked if k],
            })
        return out

    async def get_text_linked_pr_urls(self, issue_key: str) -> list[str]:
        """PR URLs pasted in the issue's description and comments, in the
        team's orgs (``pr_links``), deduplicated.

        Raises the Jira error family when either read fails: "could not read
        the comments" is never "no PR" (auto-intake fails closed on it).
        """
        url = f"{self.base_url}/rest/api/3/issue/{issue_key}"
        try:
            async with retrying_client(timeout=20) as client:
                r = await client.get(url, headers=self._headers(),
                                     params={"fields": "description"})
        except (httpx.ConnectError, httpx.TimeoutException) as exc:
            raise JiraConnectionError(f"Failed to reach Jira: {exc}") from exc
        if r.status_code == 404:
            await self._ensure_authenticated(r)
            raise JiraNotFoundError(f"Issue not found: {issue_key}")
        if r.status_code == 401:
            error_message, error_type = self._parse_auth_error(r)
            raise JiraAuthError(error_message, status_code=401, error_type=error_type)
        r.raise_for_status()
        description = ((r.json() or {}).get("fields") or {}).get("description")
        comments = await self.get_comments(issue_key)
        return pr_urls_in(description, comments)

    async def get_remote_link_urls(self, issue_key: str) -> list[str]:
        """URLs of the issue's remote links (``/remotelink``: Confluence
        pages, docs and the like attached outside the description).

        Raises the Jira error family when the read fails.
        """
        url = f"{self.base_url}/rest/api/3/issue/{issue_key}/remotelink"
        try:
            async with retrying_client(timeout=20) as client:
                r = await client.get(url, headers=self._headers())
        except (httpx.ConnectError, httpx.TimeoutException) as exc:
            raise JiraConnectionError(f"Failed to reach Jira: {exc}") from exc
        if r.status_code == 404:
            await self._ensure_authenticated(r)
            raise JiraNotFoundError(f"Issue not found: {issue_key}")
        if r.status_code == 401:
            error_message, error_type = self._parse_auth_error(r)
            raise JiraAuthError(error_message, status_code=401, error_type=error_type)
        r.raise_for_status()
        out = []
        for link in r.json() or []:
            u = ((link or {}).get("object") or {}).get("url") if isinstance(link, dict) else None
            if isinstance(u, str) and u:
                out.append(u)
        return out

    async def get_doc_only_links(self, issue_key: str) -> list[str]:
        """The doc links that make this (PR-less) issue doc-only (n57,
        ``doc_deliverable``), or [] when it is not.

        Reads summary, labels, type and description, then the comments, and
        the remote links only when neither text links a doc. The caller has
        already found no PR anywhere. A failed description or comment read
        raises (never "not doc-only" from a read that did not happen); a
        failed remote-link read counts as no remote link, which can only keep
        the ticket on its existing, stricter path.
        """
        from .doc_deliverable import could_be_doc_only, doc_links_in, doc_only_links

        url = f"{self.base_url}/rest/api/3/issue/{issue_key}"
        try:
            async with retrying_client(timeout=20) as client:
                r = await client.get(url, headers=self._headers(), params={
                    "fields": "summary,labels,issuetype,description"})
        except (httpx.ConnectError, httpx.TimeoutException) as exc:
            raise JiraConnectionError(f"Failed to reach Jira: {exc}") from exc
        if r.status_code == 404:
            await self._ensure_authenticated(r)
            raise JiraNotFoundError(f"Issue not found: {issue_key}")
        if r.status_code == 401:
            error_message, error_type = self._parse_auth_error(r)
            raise JiraAuthError(error_message, status_code=401, error_type=error_type)
        r.raise_for_status()
        fields = (r.json() or {}).get("fields") or {}
        kw = {"issue_type": (fields.get("issuetype") or {}).get("name"),
              "summary": fields.get("summary"), "labels": fields.get("labels") or []}
        if not could_be_doc_only(**kw):
            return []  # wrong type or no doc deliverable named: nothing else to read
        comments = await self.get_comments(issue_key)
        texts = [fields.get("description"), comments]
        remote: list[str] = []
        if not doc_links_in(*texts):
            try:
                remote = await self.get_remote_link_urls(issue_key)
            except Exception:
                logger.warning("could not read %s's remote links; treating it as having none",
                               issue_key, exc_info=True)
        return doc_only_links(**kw, texts=texts, remote_urls=remote)

    async def get_issue_pull_requests(
        self, issue_id: str, issue_key: str
    ) -> tuple[list[PullRequest], bool]:
        """``(prs, unavailable)`` from the development panel, unenriched: titles,
        branches, states and URLs only. Enrich the ones worth reading with
        ``enrich_pull_request``."""
        info, unavailable = await self._get_development_info(issue_id, issue_key, enrich=False)
        return list(info.pull_requests if info else []), unavailable

    async def _get_linked_issues(self, issue_links_data: list[dict]) -> LinkedIssues | None:
        """
        Fetch and parse linked issues focusing on blocking relationships.

        Jira link types we care about:
        - "Blocks" / "is blocked by": Direct dependency relationships
        - "Causes" / "is caused by": Root cause relationships

        Args:
            issue_links_data: Raw issuelinks data from Jira API

        Returns:
            LinkedIssues object with categorized links, or None if no relevant links
        """
        # Early return if no links
        if not issue_links_data:
            return None
        MAX_LINKS_PER_TYPE = 5  # Limit to prevent overwhelming the LLM

        blocks_list = []
        blocked_by_list = []
        causes_list = []
        caused_by_list = []

        # Parse issue links
        for link in issue_links_data:
            link_type_data = link.get("type", {})
            link_name = link_type_data.get("name", "").lower()

            # Determine direction: inward means current issue is the target
            # outward means current issue is the source
            inward_issue = link.get("inwardIssue")
            outward_issue = link.get("outwardIssue")

            # Process "Blocks" relationships
            if "block" in link_name:
                if outward_issue:
                    # Current issue blocks the outward issue
                    blocks_list.append(self._parse_linked_issue(outward_issue, "blocks"))
                if inward_issue:
                    # Current issue is blocked by the inward issue
                    blocked_by_list.append(self._parse_linked_issue(inward_issue, "is_blocked_by"))

            # Process "Causes" relationships
            elif "cause" in link_name:
                if outward_issue:
                    # Current issue causes the outward issue
                    causes_list.append(self._parse_linked_issue(outward_issue, "causes"))
                if inward_issue:
                    # Current issue is caused by the inward issue
                    caused_by_list.append(self._parse_linked_issue(inward_issue, "is_caused_by"))

        # Limit each type to MAX_LINKS_PER_TYPE
        blocks_list = blocks_list[:MAX_LINKS_PER_TYPE]
        blocked_by_list = blocked_by_list[:MAX_LINKS_PER_TYPE]
        causes_list = causes_list[:MAX_LINKS_PER_TYPE]
        caused_by_list = caused_by_list[:MAX_LINKS_PER_TYPE]

        # Return None if no relevant links found at all
        if not any([blocks_list, blocked_by_list, causes_list, caused_by_list]):
            return None

        # Always use lists (even if empty) for consistency
        # This makes the API predictable - consumers can always iterate without None checks
        return LinkedIssues(
            blocks=blocks_list,
            blocked_by=blocked_by_list,
            causes=causes_list,
            caused_by=caused_by_list,
        )

    def _parse_linked_issue(self, issue_data: dict | None, link_type: str) -> LinkedIssue:
        """
        Parse a linked issue from Jira API data.

        Args:
            issue_data: Issue data from the issuelinks response (can be None if link is malformed)
            link_type: Type of link ("blocks", "is_blocked_by", etc.)

        Returns:
            LinkedIssue object
        """
        # Handle None or malformed issue data
        if not issue_data:
            logger.warning(f"Received None or empty issue_data for link_type: {link_type}")
            return LinkedIssue(
                key="UNKNOWN",
                summary="Unknown Issue (malformed link data)",
                description=None,
                issue_type="Unknown",
                link_type=link_type,
                status=None,
            )

        fields = issue_data.get("fields", {})

        # Extract description and truncate if too long
        description_adf = fields.get("description")
        description_str = None
        if description_adf:
            try:
                description_str = extract_text_from_adf(description_adf)
                if description_str and len(description_str) > 500:
                    description_str = description_str[:500] + "..."
            except Exception as e:
                logger.warning(f"Failed to extract description from linked issue: {e}")
                description_str = None

        return LinkedIssue(
            key=issue_data.get("key", "UNKNOWN"),
            summary=fields.get("summary", "Unknown"),
            description=description_str,
            issue_type=fields.get("issuetype", {}).get("name", "Unknown"),
            link_type=link_type,
            status=fields.get("status", {}).get("name"),
        )

    async def search_epic_children(self, epic_key: str) -> list[EpicChildSummary]:
        """Fetch child tickets under an Epic via JQL search.

        Returns a lightweight list (key, summary, issue_type, status). Capped at the
        first page (100 children); larger Epics are truncated and a warning is logged.
        """
        if not re.match(r"^[A-Z][A-Z0-9_]*-\d+$", epic_key):
            raise ValueError(f"Invalid Jira issue key: {epic_key}")

        url = f"{self.base_url}/rest/api/3/search/jql"
        payload = {
            "jql": f"parent = {epic_key} ORDER BY created ASC",
            "fields": ["summary", "issuetype", "status"],
            "maxResults": 100,
        }

        try:
            async with retrying_client(timeout=20) as client:
                r = await client.post(
                    url,
                    headers={**self._headers(), "Content-Type": "application/json"},
                    json=payload,
                )
        except (httpx.ConnectError, httpx.TimeoutException) as exc:
            raise JiraConnectionError(f"Failed to reach Jira: {exc}") from exc

        if r.status_code == 401:
            error_message, error_type = self._parse_auth_error(r)
            raise JiraAuthError(error_message, status_code=401, error_type=error_type)
        if r.status_code == 403:
            raise JiraAuthError(
                "Jira access forbidden. Check permissions for searching issues.",
                status_code=403,
                error_type="insufficient_permissions",
            )
        r.raise_for_status()
        await self._ensure_authenticated(r)

        data = r.json()
        issues = data.get("issues") or []
        if data.get("nextPageToken"):
            logger.warning(
                "Epic %s has more children than the page limit; only first %d returned.",
                epic_key,
                len(issues),
            )

        children: list[EpicChildSummary] = []
        for issue in issues:
            fields = issue.get("fields") or {}
            status_field = fields.get("status") or {}
            children.append(
                EpicChildSummary(
                    key=issue.get("key", ""),
                    summary=fields.get("summary") or "",
                    issue_type=(fields.get("issuetype") or {}).get("name") or "Unknown",
                    status=status_field.get("name"),
                    status_category=(status_field.get("statusCategory") or {}).get("key"),
                )
            )
        return children

    async def list_projects(self) -> list[dict]:
        """List Jira projects accessible to the configured account.

        Returns lightweight rows ({key, name, project_type, avatar_url}) sorted
        by name. Capped at the first page (100 projects).
        """
        url = f"{self.base_url}/rest/api/3/project/search"
        params = {"orderBy": "name", "maxResults": 100}

        try:
            async with retrying_client(timeout=20) as client:
                r = await client.get(url, headers=self._headers(), params=params)
        except (httpx.ConnectError, httpx.TimeoutException) as exc:
            raise JiraConnectionError(f"Failed to reach Jira: {exc}") from exc

        if r.status_code == 401:
            error_message, error_type = self._parse_auth_error(r)
            raise JiraAuthError(error_message, status_code=401, error_type=error_type)
        if r.status_code == 403:
            raise JiraAuthError(
                "Jira access forbidden. Check permissions for browsing projects.",
                status_code=403,
                error_type="insufficient_permissions",
            )
        r.raise_for_status()
        await self._ensure_authenticated(r)

        values = r.json().get("values") or []
        projects: list[dict] = []
        for proj in values:
            avatar_urls = proj.get("avatarUrls") or {}
            projects.append({
                "key": proj.get("key", ""),
                "name": proj.get("name", ""),
                "project_type": proj.get("projectTypeKey"),
                # 24x24 is the smallest avatar; falls back to any size present.
                "avatar_url": avatar_urls.get("24x24") or next(iter(avatar_urls.values()), None),
            })
        return projects

    async def list_active_project_keys(
        self, days: int = 30, max_issues: int = 500
    ) -> list[str]:
        """Return project keys with at least one issue updated in the last `days`.

        Runs a single JQL query ordered by updated DESC, paginating up to
        `max_issues` results, and collects distinct project keys. `days`
        clamps to 1..365; `max_issues` clamps to 1..2000. Auth/connection
        failures raise; anything else falls back to an empty list so the
        sidebar can still render without the "active" annotation.
        """
        days = max(1, min(365, int(days)))
        max_issues = max(1, min(2000, int(max_issues)))

        url = f"{self.base_url}/rest/api/3/search/jql"
        headers = {**self._headers(), "Content-Type": "application/json"}
        keys: list[str] = []
        seen: set[str] = set()
        next_token: str | None = None
        fetched = 0
        page_size = 100

        try:
            async with retrying_client(timeout=20) as client:
                while fetched < max_issues:
                    payload = {
                        "jql": f"updated >= -{days}d ORDER BY updated DESC",
                        "fields": ["project"],
                        "maxResults": min(page_size, max_issues - fetched),
                    }
                    if next_token:
                        payload["nextPageToken"] = next_token
                    r = await client.post(url, headers=headers, json=payload)
                    if r.status_code == 401:
                        error_message, error_type = self._parse_auth_error(r)
                        raise JiraAuthError(error_message, status_code=401, error_type=error_type)
                    if r.status_code == 403:
                        raise JiraAuthError(
                            "Jira access forbidden. Check permissions for searching issues.",
                            status_code=403,
                            error_type="insufficient_permissions",
                        )
                    r.raise_for_status()
                    await self._ensure_authenticated(r)
                    data = r.json() or {}
                    issues = data.get("issues") or []
                    for issue in issues:
                        pkey = ((issue.get("fields") or {}).get("project") or {}).get("key")
                        if pkey and pkey not in seen:
                            seen.add(pkey)
                            keys.append(pkey)
                    fetched += len(issues)
                    next_token = data.get("nextPageToken")
                    if not next_token or not issues:
                        break
        except (httpx.ConnectError, httpx.TimeoutException) as exc:
            raise JiraConnectionError(f"Failed to reach Jira: {exc}") from exc

        return keys

    async def list_project_statuses(self, project_key: str) -> list[dict]:
        """List the status columns that appear on the project's active board.

        Prefers the columns configured on the project's agile board (Scrum or
        Kanban), so statuses that exist in the workflow but aren't mapped to a
        board column (e.g. "Ready for Release" on Skunks) are excluded. Falls
        back to every workflow status the project uses if the board lookup
        fails or the project has no board.

        Returned rows preserve board column order when available; otherwise
        insertion order from the workflow.
        """
        if not re.match(r"^[A-Z][A-Z0-9_]*$", project_key):
            raise ValueError(f"Invalid Jira project key: {project_key}")

        url = f"{self.base_url}/rest/api/3/project/{project_key}/statuses"

        try:
            async with retrying_client(timeout=20) as client:
                r = await client.get(url, headers=self._headers())
        except (httpx.ConnectError, httpx.TimeoutException) as exc:
            raise JiraConnectionError(f"Failed to reach Jira: {exc}") from exc

        if r.status_code == 404:
            await self._ensure_authenticated(r)
            raise JiraNotFoundError(f"Project not found: {project_key}")
        if r.status_code == 401:
            error_message, error_type = self._parse_auth_error(r)
            raise JiraAuthError(error_message, status_code=401, error_type=error_type)
        if r.status_code == 403:
            raise JiraAuthError(
                "Jira access forbidden. Check permissions for this project.",
                status_code=403,
                error_type="insufficient_permissions",
            )
        r.raise_for_status()

        # Flatten workflow statuses across all issue types, indexed by id AND
        # name so we can correlate against the board-column payload (which only
        # carries status ids).
        by_id: dict[str, dict] = {}
        by_name: dict[str, dict] = {}
        insertion_order: list[str] = []  # names, in first-seen order
        for issue_type_entry in r.json() or []:
            for status in issue_type_entry.get("statuses") or []:
                name = status.get("name")
                sid = status.get("id")
                if not name or name in by_name:
                    continue
                category = (status.get("statusCategory") or {}).get("key")
                entry = {"name": name, "status_category": category}
                by_name[name] = entry
                if sid:
                    by_id[str(sid)] = entry
                insertion_order.append(name)

        board_order = await self._get_board_column_status_order(project_key)
        if board_order is None:
            # No board or agile API unavailable — return the full workflow set.
            return [by_name[n] for n in insertion_order]

        # Filter and order statuses by the board column configuration. Match by
        # status id when the board payload provides one, else by name.
        ordered: list[dict] = []
        seen: set[str] = set()
        for sid, sname in board_order:
            entry = None
            if sid and str(sid) in by_id:
                entry = by_id[str(sid)]
            elif sname and sname in by_name:
                entry = by_name[sname]
            if entry and entry["name"] not in seen:
                seen.add(entry["name"])
                ordered.append(entry)
        return ordered

    async def project_sprint_mode(self, project_key: str) -> SprintMode:
        """Whether `project_key` runs a sprint right now, and which board it uses.

        n48 rule: a project "uses sprints" only while one of its own Scrum
        boards has an ACTIVE sprint. History does not count: after Skunks moved
        from Scrum to Kanban (2027-01-04) its ~2,000 closed-sprint tickets kept
        the old `sprint is not EMPTY` probe True, every count got
        `sprint in openSprints()` and every row was muted as backlog.

        Future sprints do not count either. Skunks alone holds four standing
        future sprints ("Holding Spot", "SKUNKS PRIORITY", ...) that would pin
        it in sprint mode forever after the move.

        Between sprints (last one completed, next one planned but not started,
        or not created yet) the project reads as not using sprints: nothing is
        muted and counts are unfiltered until the next sprint starts. Muting
        means "not in the current sprint"; with no current sprint, muting
        everything would hide all the work, so showing everything is the
        honest answer for those few hours.

        `sprint in openSprints()` on this Jira Cloud site means active only
        (checked live 2026-12-17: SK had 240 tickets in future sprints and 0
        of them matched openSprints()), so the count filter and the per-row
        `state == "active"` check agree.

        When the agile API can't be read or the project has no board, the
        fallback is the JQL `project = X AND sprint in openSprints()`. Answers
        are cached for SPRINT_MODE_TTL_S; failed reads are not cached and
        default to no sprint filter.
        """
        key = project_key.upper()
        hit = _sprint_mode_cache.get(key)
        if hit and time.monotonic() - hit[0] < SPRINT_MODE_TTL_S:
            return hit[1]
        try:
            mode = await self._read_sprint_mode(key)
        except Exception as exc:  # best-effort: a failed read must not break the rail
            logger.warning("Sprint-mode read for %s failed: %s", key, exc)
            mode = None
        if mode is None:
            return SprintMode(None, False, "error")
        _sprint_mode_cache[key] = (time.monotonic(), mode)
        return mode

    async def _read_sprint_mode(self, project_key: str) -> SprintMode | None:
        headers = self._headers()
        async with retrying_client(timeout=20) as client:
            br = await client.get(
                f"{self.base_url}/rest/agile/1.0/board",
                headers=headers,
                params={"projectKeyOrId": project_key, "maxResults": 50},
            )
            boards: list[dict] = []
            if br.status_code < 400:
                boards = (br.json() or {}).get("values") or []
            else:
                logger.info("Agile board lookup for %s returned %d.", project_key, br.status_code)
            # Some boards returned by projectKeyOrId belong to other projects
            # (they merely include this project). Prefer the project's own.
            own = [
                b for b in boards
                if ((b.get("location") or {}).get("projectKey") or "").upper() == project_key
            ] or boards

            if own:
                scrum_ids = [b["id"] for b in own if b.get("type") == "scrum" and b.get("id")]
                replies = await asyncio.gather(*(
                    client.get(
                        f"{self.base_url}/rest/agile/1.0/board/{bid}/sprint",
                        headers=headers,
                        params={"state": "active", "maxResults": 1},
                    )
                    for bid in scrum_ids
                ))
                active: set = set()
                for bid, sr in zip(scrum_ids, replies):
                    if sr.status_code >= 400:
                        # Can't tell whether this board runs a sprint: don't
                        # guess, and don't cache a half answer.
                        logger.info("Sprint list for board %s returned %d.", bid, sr.status_code)
                        return None
                    if (sr.json() or {}).get("values"):
                        active.add(bid)
                board, uses = choose_board(own, active)
                if board is not None:
                    return SprintMode(board.get("id"), uses, "board")

            # No readable board: ask JQL whether any ticket sits in an active sprint.
            pr = await client.post(
                f"{self.base_url}/rest/api/3/search/jql",
                headers={**headers, "Content-Type": "application/json"},
                json={
                    "jql": f"project = {project_key} AND sprint in openSprints()",
                    "fields": ["summary"],
                    "maxResults": 1,
                },
            )
            if pr.status_code != 200:
                logger.warning("Sprint probe for %s returned %d.", project_key, pr.status_code)
                return None
            try:
                return SprintMode(None, bool((pr.json() or {}).get("issues")), "jql")
            except ValueError:
                return None

    async def _get_board_column_status_order(
        self, project_key: str
    ) -> list[tuple[str | None, str | None]] | None:
        """Return [(status_id, status_name), ...] in board column order.

        Uses the board `project_sprint_mode` picks (a Scrum board only while a
        sprint runs on it, else a Kanban board, else any Scrum board). Returns
        None if the project has no board or the agile API is unavailable — the
        caller falls back to the full workflow status list.
        """
        board_id = (await self.project_sprint_mode(project_key)).board_id
        if not board_id:
            return None

        cfg_url = f"{self.base_url}/rest/agile/1.0/board/{board_id}/configuration"
        try:
            async with retrying_client(timeout=20) as client:
                cr = await client.get(cfg_url, headers=self._headers())
        except (httpx.ConnectError, httpx.TimeoutException) as exc:
            logger.warning("Board %s config fetch failed: %s", board_id, exc)
            return None
        if cr.status_code >= 400:
            logger.info(
                "Board %s configuration returned %d; falling back to workflow statuses.",
                board_id,
                cr.status_code,
            )
            return None

        columns = ((cr.json().get("columnConfig") or {}).get("columns")) or []
        ordered: list[tuple[str | None, str | None]] = []
        for col in columns:
            col_name = col.get("name")
            for st in col.get("statuses") or []:
                sid = st.get("id")
                # The column-config payload doesn't carry status names, only
                # ids. Fall back to the column name when id isn't in the
                # workflow map (shouldn't happen but keeps us defensive).
                ordered.append((str(sid) if sid else None, col_name))
        return ordered

    async def count_project_issues_by_status(
        self, project_key: str, status_names: list[str]
    ) -> dict[str, int]:
        """Return {status_name: approximate_issue_count} for each given status.

        Uses Jira's approximate-count endpoint (one call per status, in
        parallel). Approximate counts are Lucene-index-based — accurate for
        sidebar badges. A per-status failure omits that key from the result
        so the UI just skips the badge rather than surfacing an error.

        For projects running a sprint now (see `project_sprint_mode`), tickets
        outside the active sprint are excluded — they render as muted
        "BACKLOG" rows in the column and shouldn't inflate the badge. Kanban
        projects, and Scrum projects between sprints, are counted as-is.
        """
        if not re.match(r"^[A-Z][A-Z0-9_]*$", project_key):
            raise ValueError(f"Invalid Jira project key: {project_key}")
        if not status_names:
            return {}

        count_url = f"{self.base_url}/rest/api/3/search/approximate-count"
        headers = {**self._headers(), "Content-Type": "application/json"}

        async def _count_one(
            client: httpx.AsyncClient, status_name: str, uses_sprints: bool
        ) -> tuple[str, int | None]:
            escaped = status_name.replace("\\", "\\\\").replace('"', '\\"')
            sprint_clause = " AND sprint in openSprints()" if uses_sprints else ""
            payload = {
                "jql": f'project = {project_key} AND status = "{escaped}"{sprint_clause}'
            }
            try:
                r = await client.post(count_url, headers=headers, json=payload)
            except (httpx.ConnectError, httpx.TimeoutException) as exc:
                logger.warning(
                    "Count fetch for %s/%s failed: %s",
                    project_key, status_name, exc,
                )
                return (status_name, None)
            if r.status_code != 200:
                logger.info(
                    "Count for %s/%s returned %d.",
                    project_key, status_name, r.status_code,
                )
                return (status_name, None)
            try:
                data = r.json() or {}
            except ValueError:
                return (status_name, None)
            count = data.get("count")
            return (status_name, int(count) if isinstance(count, int) else None)

        uses_sprints = (await self.project_sprint_mode(project_key)).uses_sprints
        async with retrying_client(timeout=20) as client:
            results = await asyncio.gather(
                *(_count_one(client, s, uses_sprints) for s in status_names)
            )
        return {name: cnt for name, cnt in results if cnt is not None}

    async def _search_issues(self, payload: dict, *, all_pages: bool = True) -> AsyncIterator[dict]:
        """Yield first sightings in Jira order. A broken page invalidates the search."""
        url = f"{self.base_url}/rest/api/3/search/jql"
        headers = {**self._headers(), "Content-Type": "application/json"}
        cursors: set[str] = set()
        seen: set[str] = set()
        try:
            async with retrying_client(timeout=20) as client:
                while True:
                    r = await client.post(url, headers=headers, json=payload)
                    if r.status_code == 401:
                        message, kind = self._parse_auth_error(r)
                        raise JiraAuthError(message, status_code=401, error_type=kind)
                    if r.status_code == 403:
                        raise JiraAuthError(
                            "Jira access forbidden. Check permissions for searching issues.",
                            status_code=403, error_type="insufficient_permissions",
                        )
                    r.raise_for_status()
                    await self._ensure_authenticated(r)
                    data = r.json()
                    if not isinstance(data.get("issues"), list):
                        raise JiraConnectionError("Incomplete Jira search: missing issues")
                    for issue in data["issues"]:
                        key = (issue.get("key") or "").upper()
                        if not key:
                            raise JiraConnectionError("Incomplete Jira search: missing issue key")
                        if key not in seen:
                            seen.add(key)
                            yield issue
                    token = data.get("nextPageToken")
                    if not token:
                        if data.get("isLast") is False:
                            raise JiraConnectionError("Incomplete Jira search: missing continuation")
                        return
                    if not all_pages:
                        logger.warning("Jira UI search truncated after %d issues", len(seen))
                        return
                    if not isinstance(token, str) or token in cursors:
                        raise JiraConnectionError("Incomplete Jira search: invalid or repeated cursor")
                    cursors.add(token)
                    payload = {**payload, "nextPageToken": token}
        except (httpx.ConnectError, httpx.TimeoutException) as exc:
            raise JiraConnectionError(f"Incomplete Jira search on page {len(cursors) + 1}: {exc}") from exc

    async def search_project_issues(
        self, project_key: str, status_name: str, *, all_pages: bool = False
    ) -> list[EpicChildSummary]:
        """One page for the UI. Watchers opt into the complete ranked queue."""
        if not re.match(r"^[A-Z][A-Z0-9_]*$", project_key):
            raise ValueError(f"Invalid Jira project key: {project_key}")
        # Status names are user-facing strings (e.g. "In Progress"); escape any
        # quotes/backslashes before interpolating into JQL.
        escaped_status = status_name.replace("\\", "\\\\").replace('"', '\\"')

        # customfield_10007 is the Sprint field on this Jira instance — an array
        # of sprint objects with state in {active, closed, future}. Used to mute
        # rows that aren't in the active sprint, only while the project runs
        # one (`project_sprint_mode`, n48).
        main_payload = {
            "jql": f'project = {project_key} AND status = "{escaped_status}" ORDER BY Rank ASC, created ASC',
            "fields": ["summary", "issuetype", "status", "parent", "customfield_10007", "assignee"],
            "maxResults": 100,
        }
        async def search():
            return [row async for row in self._search_issues(main_payload, all_pages=all_pages)]

        issues, mode = await asyncio.gather(search(), self.project_sprint_mode(project_key))
        project_uses_sprints = mode.uses_sprints

        results: list[EpicChildSummary] = []
        for issue in issues:
            fields = issue.get("fields") or {}
            status_field = fields.get("status") or {}
            parent_field = fields.get("parent") or {}
            sprint_field = fields.get("customfield_10007")
            assignee_field = fields.get("assignee") or {}
            assignee_avatars = assignee_field.get("avatarUrls") or {}
            if not project_uses_sprints:
                in_active_sprint: bool | None = None
            elif not sprint_field:
                # Project runs a sprint but this ticket has no sprint set → backlog.
                in_active_sprint = False
            else:
                in_active_sprint = any(
                    (s or {}).get("state") == "active" for s in sprint_field
                )
            results.append(
                EpicChildSummary(
                    key=issue.get("key", ""),
                    summary=fields.get("summary") or "",
                    issue_type=(fields.get("issuetype") or {}).get("name") or "Unknown",
                    status=status_field.get("name"),
                    status_category=(status_field.get("statusCategory") or {}).get("key"),
                    parent_key=parent_field.get("key") or None,
                    in_active_sprint=in_active_sprint,
                    assignee_name=assignee_field.get("displayName") or None,
                    assignee_account_id=assignee_field.get("accountId") or None,
                    assignee_avatar_url=(
                        assignee_avatars.get("24x24")
                        or next(iter(assignee_avatars.values()), None)
                    ),
                )
            )
        return results

    async def search_keys_entered_status(
        self,
        project_key: str,
        status_name: str,
        *,
        within_hours: int,
        settle_minutes: int = 0,
        within_minutes: int | None = None,
    ) -> list[str]:
        """Keys in `status_name` now that moved into it in the last `within_hours`.

        "Moved into", not "sitting in": a ticket that has been in the column
        for a week was there before anything here was watching it, and acting
        on it now would act on a choice someone already made by hand.

        `settle_minutes` leaves out a move made in the last few minutes. The
        exclusion is `NOT ... AFTER`, not `DURING`: DURING rounds a relative
        bound, and on 2026-10-16 matched a move made before its own start.
        """
        if not re.match(r"^[A-Z][A-Z0-9_]*$", project_key):
            raise ValueError(f"Invalid Jira project key: {project_key}")
        escaped = status_name.replace("\\", "\\\\").replace('"', '\\"')
        # `within_minutes`, when given, replaces the hour window: the watcher's
        # related-ticket wait is measured in minutes.
        window = (
            f"{max(1, int(within_minutes))}m"
            if within_minutes is not None
            else f"{max(1, int(within_hours))}h"
        )
        settle = (
            f'AND NOT status CHANGED TO "{escaped}" AFTER -{int(settle_minutes)}m '
            if settle_minutes > 0
            else ""
        )
        payload = {
            "jql": (
                f'project = {project_key} AND status = "{escaped}" '
                f'AND status CHANGED TO "{escaped}" AFTER -{window} '
                f"{settle}ORDER BY updated DESC"
            ),
            "fields": ["summary"],
            "maxResults": 100,
        }
        return [issue["key"] async for issue in self._search_issues(payload)]

    async def left_status_recently(
        self, issue_key: str, status_name: str, *, within_hours: int
    ) -> bool:
        """Whether `issue_key` moved out of `status_name` in the last `within_hours`.

        `CHANGED FROM ... AFTER`, never `WAS ... DURING`: DURING rounds a
        relative bound (see `search_keys_entered_status`). Raises on a failed
        search, so a caller cannot read "could not ask" as "no".
        """
        if not re.match(r"^[A-Z][A-Z0-9_]*-\d+$", issue_key.upper()):
            raise ValueError(f"Invalid Jira issue key: {issue_key}")
        escaped = status_name.replace("\\", "\\\\").replace('"', '\\"')
        payload = {
            "jql": (
                f'key = {issue_key.upper()} '
                f'AND status CHANGED FROM "{escaped}" AFTER -{max(1, int(within_hours))}h'
            ),
            "fields": ["summary"],
            "maxResults": 1,
        }
        url = f"{self.base_url}/rest/api/3/search/jql"
        headers = {**self._headers(), "Content-Type": "application/json"}
        try:
            async with retrying_client(timeout=20) as client:
                r = await client.post(url, headers=headers, json=payload)
        except (httpx.ConnectError, httpx.TimeoutException) as exc:
            raise JiraConnectionError(f"Failed to reach Jira: {exc}") from exc
        if r.status_code == 401:
            error_message, error_type = self._parse_auth_error(r)
            raise JiraAuthError(error_message, status_code=401, error_type=error_type)
        if r.status_code == 403:
            raise JiraAuthError(
                "Jira access forbidden. Check permissions for searching issues.",
                status_code=403,
                error_type="insufficient_permissions",
            )
        r.raise_for_status()
        await self._ensure_authenticated(r)
        return any(i.get("key") for i in (r.json().get("issues") or []))

    async def _fetch_issue_base_data(self, issue_key: str) -> tuple[dict, str]:
        """
        Single Jira `/rest/api/3/issue/{key}` GET. Shared by get_issue (full,
        with enrichment) and get_issue_basic (fast path, no enrichment) so both
        rely on identical field selection, expansion, and error mapping.
        Returns (raw response JSON, story-points field key for downstream parse).
        """
        url = f"{self.base_url}/rest/api/3/issue/{issue_key}"
        story_points_field = settings.jira_story_points_field or ""
        base_fields = "summary,description,labels,issuetype,attachment,parent,issuelinks,assignee,status"
        fields_param = f"{base_fields},{story_points_field}" if story_points_field else base_fields
        params = {"fields": fields_param, "expand": "renderedFields,changelog"}

        try:
            async with retrying_client(timeout=20) as client:
                r = await client.get(url, headers=self._headers(), params=params)
        except (httpx.ConnectError, httpx.TimeoutException) as exc:
            raise JiraConnectionError(f"Failed to reach Jira: {exc}") from exc

        if r.status_code == 404:
            await self._ensure_authenticated(r)
            raise JiraNotFoundError(f"Issue not found: {issue_key}")
        if r.status_code == 401:
            error_message, error_type = self._parse_auth_error(r)
            raise JiraAuthError(error_message, status_code=401, error_type=error_type)
        if r.status_code == 403:
            raise JiraAuthError(
                "Jira access forbidden. Check permissions for this issue or verify your account has proper access.",
                status_code=403,
                error_type="insufficient_permissions",
            )
        r.raise_for_status()
        return r.json(), story_points_field

    async def get_issue_basic(self, issue_key: str) -> JiraIssue:
        """
        Fast-path counterpart to get_issue: the same base Jira fetch and
        field parse, but skips the network-heavy enrichment (dev status API,
        comments, Figma, parent issue, children, linked issues, bounce
        history, text-linked PR scan). Enrichment-derived fields on the
        returned JiraIssue are left as None so callers/UIs can treat them
        as "not yet loaded" and re-render when the full get_issue lands.
        Wall-clock is roughly one Jira REST round-trip (~200-500ms).
        """
        data, story_points_field = await self._fetch_issue_base_data(issue_key)
        fields = data.get("fields", {})
        summary = fields.get("summary") or ""
        description = fields.get("description")
        labels = fields.get("labels", [])
        issue_type = fields.get("issuetype", {}).get("name", "Unknown")
        story_points_raw = fields.get(story_points_field) if story_points_field else None
        try:
            story_points = float(story_points_raw) if story_points_raw is not None else None
        except (TypeError, ValueError):
            story_points = None
        assignee_field = fields.get("assignee") or {}
        assignee = assignee_field.get("displayName") or assignee_field.get("emailAddress")
        assignee_account_id = assignee_field.get("accountId")
        status_field = fields.get("status") or {}
        status_name = status_field.get("name")
        status_category = (status_field.get("statusCategory") or {}).get("key")

        assignee_history: list[str] = []
        assignee_history_account_ids: list[str | None] = []
        seen_assignees: set[str] = set()
        for history in data.get("changelog", {}).get("histories", []):
            for item in history.get("items", []):
                if item.get("field") == "assignee":
                    for name, acct in (
                        (item.get("fromString"), item.get("from")),
                        (item.get("toString"), item.get("to")),
                    ):
                        if name and name not in seen_assignees:
                            seen_assignees.add(name)
                            assignee_history.append(name)
                            assignee_history_account_ids.append(acct)
        if assignee and assignee not in seen_assignees:
            assignee_history.append(assignee)
            assignee_history_account_ids.append(assignee_account_id)

        description_str = extract_text_from_adf(description)
        analysis = analyze_description(description_str, issue_type=issue_type)
        attachments = self._extract_image_attachments(fields.get("attachment", []))

        return JiraIssue(
            key=data["key"],
            summary=summary,
            description=description_str if description_str else None,
            description_analysis=analysis,
            labels=labels,
            issue_type=issue_type,
            assignee=assignee,
            assignee_account_id=assignee_account_id,
            assignee_history=assignee_history if assignee_history else None,
            assignee_history_account_ids=(
                assignee_history_account_ids if assignee_history_account_ids else None
            ),
            attachments=attachments if attachments else None,
            status=status_name,
            status_category=status_category,
            story_points=story_points,
            # Enrichment fields intentionally left None — the /issue/{key}/basic
            # caller renders these sections as "loading" until the full fetch
            # replaces this issue.
        )

    async def get_issue(self, issue_key: str) -> JiraIssue:
        data, story_points_field = await self._fetch_issue_base_data(issue_key)
        fields = data.get("fields", {})
        summary = fields.get("summary") or ""
        description = fields.get("description")  # Jira Cloud often returns ADF (dict)
        labels = fields.get("labels", [])
        issue_type = fields.get("issuetype", {}).get("name", "Unknown")
        story_points_raw = (
            fields.get(story_points_field) if story_points_field else None
        )
        try:
            story_points = float(story_points_raw) if story_points_raw is not None else None
        except (TypeError, ValueError):
            story_points = None
        assignee_field = fields.get("assignee") or {}
        assignee = assignee_field.get("displayName") or assignee_field.get("emailAddress")
        assignee_account_id = assignee_field.get("accountId")

        status_field = fields.get("status") or {}
        status_name = status_field.get("name")
        status_category = (status_field.get("statusCategory") or {}).get("key")

        # Extract all unique assignees from changelog (ordered by first appearance).
        # Track accountIds in a parallel list so the frontend can render @mentions
        # for prior assignees, not just display-name chips.
        assignee_history: list[str] = []
        assignee_history_account_ids: list[str | None] = []
        seen_assignees: set[str] = set()
        for history in data.get("changelog", {}).get("histories", []):
            for item in history.get("items", []):
                if item.get("field") == "assignee":
                    for name, acct in (
                        (item.get("fromString"), item.get("from")),
                        (item.get("toString"), item.get("to")),
                    ):
                        if name and name not in seen_assignees:
                            seen_assignees.add(name)
                            assignee_history.append(name)
                            assignee_history_account_ids.append(acct)
        # Ensure current assignee is always included
        if assignee and assignee not in seen_assignees:
            assignee_history.append(assignee)
            assignee_history_account_ids.append(assignee_account_id)

        # Extract readable text from ADF format
        description_str = extract_text_from_adf(description)

        # Analyze description quality (type-aware: bugs vs. stories have different gaps)
        analysis = analyze_description(description_str, issue_type=issue_type)

        # The next block of enrichments are network-bound and independent of one
        # another — dev-status API, comments, Figma, parent issue, children.
        # Run them concurrently so wall-clock is max(single call) instead of
        # sum(all calls). Each helper is wrapped so a failure in one doesn't
        # torpedo the gather; the surrounding try/except-and-warn pattern from
        # the sequential version is preserved per-call.
        issue_id = data["id"]

        parent_data = fields.get("parent")
        parent_key: str | None = None
        if parent_data:
            candidate = parent_data.get("key")
            if candidate and isinstance(candidate, str) and candidate.strip():
                parent_key = candidate
            elif candidate is not None:
                logger.warning(
                    f"Invalid parent key received: '{candidate}' "
                    f"(type: {type(candidate).__name__})"
                )

        async def _fetch_figma_context():
            """(context, unavailable). The flag is the point.

            "No design was linked" and "a design was linked and we could not
            read it" both used to arrive as None, so a plan generated with an
            expired token looked exactly like a plan for a ticket that had no
            designs. Only the second one means the plan cannot check visual
            fidelity — and only the tester can be told that.
            """
            # A linked design that came back empty is still a design we could
            # not read — 404, 429, a file the token cannot see, or no token.
            context, status = await self._read_figma(description_str, "ticket")
            return context, status

        async def _fetch_comments():
            """(comments, unavailable). Same shape as the Figma fetch above.

            This used to return [] on any failure, which is also what a ticket
            with no comments returns. A throttle or a 5xx therefore told the
            generator the ticket had nothing to say — and a bounce reason or a
            reproduction step lives in exactly those comments.
            """
            try:
                return await self.get_comments(issue_key), False
            except Exception as e:
                logger.warning(f"Failed to fetch comments for {issue_key}: {e}")
                return [], True

        async def _fetch_parent():
            if not parent_key:
                return None
            logger.info(f"Fetching parent issue {parent_key} for additional context")
            return await self._get_parent_issue(parent_key)

        (
            dev_status,
            comments_data,
            figma_context,
            parent_issue,
            children,
        ) = await asyncio.gather(
            self._get_development_info(issue_id, issue_key),
            _fetch_comments(),
            _fetch_figma_context(),
            _fetch_parent(),
            self._get_children(issue_key),
        )
        development_info, dev_status_unavailable = dev_status
        figma_context, figma_status = figma_context
        own_status = figma_status
        parent_status = parent_issue.figma_status if parent_issue else None
        # The ticket's own link wins; a parent's design stands in when the
        # ticket links none.
        if not figma_status and parent_status:
            figma_status = dict(parent_status)
        elif figma_status and parent_status and parent_status.get("included") \
                and not figma_status.get("included"):
            figma_status = {**figma_status, "included": True,
                            "source": parent_status.get("source"),
                            "included_from": "parent"}
        # The prompt's "design unavailable" warning: the ticket's own linked
        # design is unreadable (even if the parent's was read — it is a
        # different design), or, with no own link, the parent's is.
        lead = own_status or parent_status
        figma_unavailable = bool(lead and lead.get("linked") and not lead.get("included"))
        comments_data, comments_unavailable = comments_data

        # Merge Figma context into development_info (matches the pre-parallel
        # ordering: enrich if dev_info exists, otherwise wrap it in a fresh
        # DevelopmentInfo so downstream consumers don't need a None-check).
        if figma_context:
            if development_info:
                development_info.figma_context = figma_context
                logger.info(f"Enriched with Figma design context: {figma_context.file_name}")
            else:
                development_info = DevelopmentInfo(
                    commits=[],
                    pull_requests=[],
                    branches=[],
                    repository_context=None,
                    figma_context=figma_context,
                )
                logger.info(f"Added Figma design context: {figma_context.file_name}")

        filtered_comments = None
        if comments_data:
            filtered_comments = self._filter_testing_comments(comments_data)
            if filtered_comments:
                logger.info(f"Found {len(filtered_comments)} relevant comments for {issue_key}")

        if parent_issue:
            resources = []
            if parent_issue.figma_context:
                resources.append(f"Figma: {parent_issue.figma_context.file_name}")
            if parent_issue.attachments:
                resources.append(f"{len(parent_issue.attachments)} images")
            if resources:
                logger.info(f"Parent {parent_key} has: {', '.join(resources)}")

        if children:
            logger.info(f"{issue_key} has {len(children)} direct child ticket(s) for context")

        # Extract image attachments (PNG, JPG, JPEG, GIF)
        attachments = self._extract_image_attachments(fields.get("attachment", []))

        # Detect QA/UAT → ToDo bounce-backs from the changelog. Reason text is
        # pulled from the unfiltered comment list since bounce reasons may not
        # match the testing-comment keyword filter. Pass known dev names
        # (current + prior assignees) so the reviewed-state fallback can
        # prefer a reviewer's actual complaint over the dev's own reply.
        dev_names = frozenset(
            n for n in ([assignee] + list(assignee_history)) if n
        )
        bounce_history = _extract_bounce_history(
            data.get("changelog", {}).get("histories", []),
            comments_data,
            dev_names=dev_names or None,
        )
        if bounce_history:
            logger.info(
                f"Detected {len(bounce_history)} bounce-back event(s) for {issue_key}"
            )

        # Fallback PR discovery: scan description and comments for GitHub PR URLs.
        # Catches PRs pasted as plain links in text when Jira-GitHub integration is absent.
        # Depends on dev_info (for the dedup set) + comments — must run after the gather.
        existing_pr_urls = {
            pr.url
            for pr in (development_info.pull_requests if development_info else [])
            if pr.url
        }
        text_linked_prs = await self._find_prs_from_text(
            description if description is not None else description_str,
            comments_data, existing_pr_urls
        )
        if text_linked_prs:
            if development_info:
                development_info.pull_requests.extend(text_linked_prs)
            else:
                development_info = DevelopmentInfo(
                    commits=[],
                    pull_requests=text_linked_prs,
                    branches=[],
                )
            logger.info(f"Found {len(text_linked_prs)} text-linked PR(s) for {issue_key}")

        # Fetch linked issues (blocks, blocked by, causes, caused by)
        # These provide horizontal dependency context to complement parent hierarchy
        linked_issues = None
        issue_links = fields.get("issuelinks", [])
        link_keys = _issue_link_keys(issue_links)
        if issue_links:
            linked_issues = await self._get_linked_issues(issue_links)
            if linked_issues:
                link_summary = []
                if linked_issues.blocks:
                    link_summary.append(f"blocks {len(linked_issues.blocks)}")
                if linked_issues.blocked_by:
                    link_summary.append(f"blocked by {len(linked_issues.blocked_by)}")
                if linked_issues.causes:
                    link_summary.append(f"causes {len(linked_issues.causes)}")
                if linked_issues.caused_by:
                    link_summary.append(f"caused by {len(linked_issues.caused_by)}")
                if link_summary:
                    logger.info(f"{issue_key} has links: {', '.join(link_summary)}")

        return JiraIssue(
            key=data["key"],
            summary=summary,
            description=description_str if description_str else None,
            description_analysis=analysis,
            labels=labels,
            issue_type=issue_type,
            assignee=assignee,
            assignee_account_id=assignee_account_id,
            assignee_history=assignee_history if assignee_history else None,
            assignee_history_account_ids=(
                assignee_history_account_ids if assignee_history_account_ids else None
            ),
            development_info=development_info,
            dev_status_unavailable=dev_status_unavailable,
            figma_unavailable=figma_unavailable,
            figma_status=figma_status,
            comments_unavailable=comments_unavailable,
            attachments=attachments if attachments else None,
            comments=filtered_comments if filtered_comments else None,
            parent=parent_issue,
            children=children if children else None,
            linked_issues=linked_issues,
            link_keys=link_keys or None,
            status=status_name,
            status_category=status_category,
            bounce_history=bounce_history if bounce_history else None,
            story_points=story_points,
        )

    async def _create_comment(
        self,
        issue_key: str,
        comment_text: str,
        kind: PlanCommentKind = PlanCommentKind.single,
    ) -> dict:
        """POST one comment body to Jira and return the created comment."""
        url = f"{self.base_url}/rest/api/3/issue/{issue_key}/comment"

        payload = {
            "body": _comment_body_adf(comment_text, kind)
        }

        headers = {
            **self._headers(),
            "Content-Type": "application/json"
        }

        try:
            async with retrying_client(timeout=20) as client:
                r = await client.post(url, headers=headers, json=payload)
        except (httpx.ConnectError, httpx.TimeoutException) as exc:
            raise JiraConnectionError(f"Failed to reach Jira: {exc}") from exc

        if r.status_code == 404:
            await self._ensure_authenticated(r)
            raise JiraNotFoundError(f"Issue not found: {issue_key}")
        if r.status_code == 401:
            error_message, error_type = self._parse_auth_error(r)
            raise JiraAuthError(error_message, status_code=401, error_type=error_type)
        if r.status_code == 403:
            raise JiraAuthError(
                "Jira access forbidden. Check permissions for this issue or verify your account has proper access.",
                status_code=403,
                error_type="insufficient_permissions",
            )
        if r.status_code == 400 and "CONTENT_LIMIT_EXCEEDED" in r.text:
            raise JiraContentLimitError(
                "Test plan is too large for a single Jira comment "
                "(Jira's limit is ~32KB). Try shortening the plan or "
                "splitting it across multiple tickets."
            )
        r.raise_for_status()

        return r.json()

    async def post_comment(
        self,
        issue_key: str,
        comment_text: str,
        version_note: str | None = None,
        kind: PlanCommentKind = PlanCommentKind.single,
        adopt_legacy_batch: bool = False,
    ) -> dict:
        """
        Post a test plan to a Jira issue, updating the existing plan comment(s) if found.

        A plan too large for one Jira comment is split across consecutive comments
        rather than cut off, up to `JIRA_COMMENT_MAX_PARTS`. Existing test plan
        comments (identified by marker text) are reused in order, so regenerating a
        plan updates the same comments instead of piling up duplicates; parts left
        over from a longer previous plan are deleted.

        Args:
            issue_key: The Jira issue key (e.g., "PROJ-123")
            comment_text: Plain text comment to post
            version_note: Short version line for the marker paragraph, from
                `plan_version_note`. Riding on the marker keeps it outside the
                collapsed body, which is the only place a reader sees without
                clicking — the point being that an update-in-place post is
                otherwise indistinguishable from the one it replaced.
            kind: Which comment slot to write. A ticket holds one slot per
                kind, so a batch plan posted here leaves the ticket's own
                single-ticket plan untouched, and vice versa. Reuse is scoped
                to the same kind for the same reason.
            adopt_legacy_batch: Let a batch or pointer post take over a
                plain-marked comment that carries the old multi-ticket footer.
                Those were written before batch plans had a marker of their
                own, so they sit in the single-ticket slot and would otherwise
                be overwritten by the next single-ticket post. Off by default:
                adoption rewrites the comment, so it happens only where the
                caller knows the plan is going somewhere.

        Returns:
            dict: Jira's response for the FIRST comment, plus:
                  "updated": true if existing plan comments were reused
                  "truncated": true if the plan still had to be cut to fit
                  "parts": how many comments the plan was meant to occupy
                  "posted_parts": how many of them actually landed
                  "part_comment_ids": the ids of the comments that landed
                  "stale_parts_left": leftover parts from a longer previous
                      plan that could not be deleted
                  "part_error": why posting stopped early, if it did
                  "adopted_legacy": true if this post took over a pre-split
                      batch comment instead of writing a new one

        Raises:
            JiraNotFoundError: If the issue doesn't exist
            JiraAuthError: If authentication fails or permissions are insufficient
            JiraConnectionError: If Jira is unreachable
        """
        marked_text = f"{_marker_line(version_note, kind)}\n\n{comment_text}"
        attachment_name = plan_attachment_filename(issue_key, kind)
        attachment_id: str | None = None
        attachment_error: str | None = None
        text_to_post = marked_text
        if kind in _COLLAPSED_KINDS and _adf_size(marked_text, kind) > JIRA_COMMENT_MAX_BYTES:
            try:
                uploaded = await self.upload_attachments(
                    issue_key,
                    [(attachment_name, marked_text.encode("utf-8"), "text/markdown")],
                )
                attachment_id = str(uploaded[0]["id"]) if uploaded and uploaded[0].get("id") else None
                if attachment_id is None:
                    attachment_error = "Jira accepted the upload but returned no attachment id"
            except Exception as e:
                attachment_error = str(e) or type(e).__name__
            if attachment_id:
                line = _plan_attachment_line(
                    attachment_name,
                    f"{self.base_url}/secure/attachment/{attachment_id}/{attachment_name}",
                )
                # Shed detail until the index is one comment: expected results
                # first, then everything but the banners and the markable ids.
                for options in ({}, {"keep_expected": False}, {"keep_expected": False, "minimal": True}):
                    text_to_post = _plan_index_text(marked_text, line, **options)
                    if _adf_size(text_to_post, kind) <= JIRA_COMMENT_MAX_BYTES:
                        break
            else:
                # Without the attachment an index would point at nothing, so
                # the plan goes up whole, split the old way, and the caller is
                # told why it is not one comment.
                logger.warning(
                    "Could not attach the full test plan to %s, splitting instead: %s",
                    issue_key, attachment_error,
                )
        parts, truncated = _split_marked_text_into_parts(text_to_post, version_note, kind)
        if truncated:
            logger.warning(
                "Test plan for %s exceeded %d Jira comments and was truncated",
                issue_key,
                JIRA_COMMENT_MAX_PARTS,
            )
        elif len(parts) > 1:
            logger.info(
                "Test plan for %s does not fit one Jira comment; posting %d parts",
                issue_key,
                len(parts),
            )

        # Reuse the existing comments of this kind, in the order Jira returns
        # them, so a regenerated plan lands where the last one did instead of
        # alongside it. Scoped to the kind: a batch post that reused the
        # single-ticket comments would destroy the plan written for this ticket
        # alone, which is the whole reason the kinds are separate.
        existing_ids: list[str] = []
        adopted_legacy = False
        try:
            comments = await self.get_comments(issue_key)
            for comment in comments:
                if _comment_marker_kind(comment) is kind:
                    comment_id = comment.get("id")
                    if comment_id:
                        existing_ids.append(str(comment_id))
            if not existing_ids and adopt_legacy_batch and kind is not PlanCommentKind.single:
                # Nothing in this kind's slot yet, but the ticket may still be
                # carrying a batch plan from before the split — plain marker,
                # multi-ticket footer. Taking it over converts it in place; the
                # alternative is leaving it under the single-ticket marker for
                # the next single-ticket post to overwrite.
                for comment in comments:
                    if _is_legacy_batch_comment(comment):
                        comment_id = comment.get("id")
                        if comment_id:
                            existing_ids.append(str(comment_id))
                if existing_ids:
                    adopted_legacy = True
                    logger.info(
                        "Adopting %d pre-split batch comment(s) on %s as the %s slot",
                        len(existing_ids), issue_key, kind.value,
                    )
        except Exception as e:
            # If fetching/checking existing comments fails, fall back to creating new
            logger.warning(f"Failed to check for existing comments on {issue_key}: {e}")
            existing_ids = []
            adopted_legacy = False

        results: list[dict] = []
        part_error: str | None = None
        for index, part in enumerate(parts):
            try:
                if index < len(existing_ids):
                    logger.info(
                        "Updating existing test plan comment %s on %s",
                        existing_ids[index],
                        issue_key,
                    )
                    results.append(
                        await self.update_comment(issue_key, existing_ids[index], part, kind)
                    )
                else:
                    results.append(await self._create_comment(issue_key, part, kind))
            except Exception as e:
                if not results:
                    # Nothing landed — this is a plain failed post, report it as one.
                    # The file uploaded for it would be an orphan nothing links to.
                    if attachment_id:
                        try:
                            await self.delete_attachment(attachment_id)
                        except Exception as cleanup_error:
                            logger.warning(
                                "Could not remove orphaned plan attachment %s on %s: %s",
                                attachment_id, issue_key, cleanup_error,
                            )
                    raise
                # Some of the plan is already on the ticket. Reporting a bare
                # failure here would be a lie in the other direction, so stop
                # and let the caller say how far the post got.
                logger.warning(
                    "Test plan post to %s stopped after part %d of %d: %s",
                    issue_key, index, len(parts), e,
                )
                part_error = str(e)
                break

        # Drop parts left behind by a longer previous plan, so the ticket doesn't
        # keep showing cases the current plan no longer contains.
        stale_left = 0
        for stale_id in existing_ids[len(results):] if part_error is None else []:
            try:
                await self.delete_comment(issue_key, stale_id)
            except Exception as e:
                stale_left += 1
                logger.warning(
                    "Could not delete stale test plan comment %s on %s: %s",
                    stale_id, issue_key, e,
                )

        # The file behind the previous version goes once this one has landed —
        # or, if this plan fit inline, because nothing links to it any more.
        if kind in _COLLAPSED_KINDS and part_error is None:
            await self._delete_plan_attachments(
                issue_key, attachment_name, keep_id=attachment_id
            )

        result = dict(results[0])
        result["attachment_filename"] = attachment_name if attachment_id else None
        result["attachment_id"] = attachment_id
        result["attachment_error"] = attachment_error
        result["updated"] = bool(existing_ids)
        result["truncated"] = truncated
        result["parts"] = len(parts)
        result["posted_parts"] = len(results)
        result["part_comment_ids"] = [str(r.get("id")) for r in results if r.get("id")]
        result["stale_parts_left"] = stale_left
        result["part_error"] = part_error
        result["version_note"] = version_note
        result["kind"] = kind.value
        result["adopted_legacy"] = adopted_legacy
        return result

    async def upload_attachments(
        self,
        issue_key: str,
        files: list[tuple[str, bytes, str]],
    ) -> list[dict]:
        """Upload files as Jira attachments and return Jira's response objects.

        Each file is `(filename, content_bytes, mime_type)`. Jira's
        attachment endpoint requires `X-Atlassian-Token: no-check`
        (CSRF nonce bypass — this is the documented call site, not a
        workaround). httpx sets the multipart boundary automatically as
        long as we don't preset `Content-Type`. Each returned object has
        an `id` that can be inlined into an ADF `media` node so the
        image renders directly in a comment body.
        """
        if not files:
            return []
        url = f"{self.base_url}/rest/api/3/issue/{issue_key}/attachments"
        headers = {**self._headers(), "X-Atlassian-Token": "no-check"}
        files_payload = [
            ("file", (name, content, mime_type))
            for name, content, mime_type in files
        ]
        try:
            async with retrying_client(timeout=60) as client:
                r = await client.post(url, headers=headers, files=files_payload)
        except (httpx.ConnectError, httpx.TimeoutException) as exc:
            raise JiraConnectionError(f"Failed to reach Jira: {exc}") from exc

        if r.status_code == 404:
            await self._ensure_authenticated(r)
            raise JiraNotFoundError(f"Issue not found: {issue_key}")
        if r.status_code == 401:
            error_message, error_type = self._parse_auth_error(r)
            raise JiraAuthError(error_message, status_code=401, error_type=error_type)
        if r.status_code == 403:
            raise JiraAuthError(
                "Jira access forbidden. Check permissions for this issue or verify your account has proper access.",
                status_code=403,
                error_type="insufficient_permissions",
            )
        r.raise_for_status()
        return _uploads_in_request_order(r.json(), files)

    async def resolve_media_id(self, attachment_id: str) -> str | None:
        """Return the Atlassian media-services UUID for a Jira attachment.

        `POST /rest/api/3/issue/{key}/attachments` only echoes the
        numeric attachment id, but ADF `mediaSingle` requires the
        media-services UUID to render an attachment inline in a
        comment. The public workaround is to GET
        `/rest/api/3/attachment/content/{id}` with redirects
        disabled — Jira responds 303 with a `Location` header pointing
        at `https://api.media.atlassian.com/file/<UUID>/binary?...` —
        and parse the UUID out of the path. Confirmed by two production
        implementations (upex-galaxy/agentic-qa-boilerplate,
        MarcinSufa/claude-watch-video) and Sam Watkins' 2022 Atlassian
        community answer.

        Returns None on any failure (auth, timeout, missing header,
        unrecognized path shape). Callers fall back to a plain-text
        `📷 <filename>` callout in that case so the comment still posts.
        """
        if not attachment_id:
            return None
        url = f"{self.base_url}/rest/api/3/attachment/content/{attachment_id}"
        headers = self._headers()
        try:
            async with retrying_client(timeout=15, follow_redirects=False) as client:
                r = await client.get(url, headers=headers)
        except (httpx.ConnectError, httpx.TimeoutException) as exc:
            logger.warning(
                "resolve_media_id: network error for attachment %s: %s",
                attachment_id,
                exc,
            )
            return None
        # 303 See Other is the documented behavior; some tenants return 302.
        if r.status_code not in (301, 302, 303, 307, 308):
            logger.warning(
                "resolve_media_id: unexpected status %s for attachment %s",
                r.status_code,
                attachment_id,
            )
            return None
        location = r.headers.get("Location") or r.headers.get("location") or ""
        match = re.search(r"/file/([0-9a-fA-F-]{8,})/", location)
        if not match:
            logger.warning(
                "resolve_media_id: no UUID in redirect for attachment %s (Location=%r)",
                attachment_id,
                location[:200],
            )
            return None
        return match.group(1)

    async def enrich_attachments_with_media_ids(
        self, uploaded: list[dict]
    ) -> list[ImageAttachment]:
        """Fold media-services UUIDs into a list of freshly-uploaded attachments.

        Takes the raw dicts returned by `upload_attachments`, resolves
        each attachment's UUID in parallel, and returns
        `ImageAttachment` refs ready to hand to `post_qa_pass_comment`
        / `post_qa_fail_comment`. Attachments whose UUID can't be
        resolved come through with `media_id=None`; the comment builder
        renders those as plain-text `📷 <filename>` callouts.
        """
        refs: list[tuple[str, str, str | None]] = []
        ids: list[str | None] = []
        for entry in uploaded or []:
            if not isinstance(entry, dict):
                continue
            url = (entry.get("content") or "").strip()
            filename = (entry.get("filename") or "").strip() or "screenshot"
            att_id = str(entry.get("id") or "").strip() or None
            if not url:
                continue
            refs.append((filename, url, None))
            ids.append(att_id)
        if not refs:
            return []

        async def _resolve(att_id: str | None) -> str | None:
            return await self.resolve_media_id(att_id) if att_id else None

        media_ids = await asyncio.gather(*[_resolve(att_id) for att_id in ids])
        return [
            ImageAttachment(filename=f, url=u, media_id=mid)
            for (f, u, _), mid in zip(refs, media_ids)
        ]

    async def signoff_status(self, issue_key: str) -> tuple[str | None, str | None]:
        fields = await self._get_fields(issue_key, "status,assignee")
        return (fields.get("status") or {}).get("name"), (fields.get("assignee") or {}).get("accountId")

    async def _send_qa_comment(self, url, headers, body, signoff_id):
        payload = {"body": body}
        if signoff_id:
            payload["properties"] = [{"key": "jira-testplan-bot.signoff", "value": signoff_id}]
        # A lost response to a POST is ambiguous. The script reconciles
        # these comments by operation id instead of blindly retrying it.
        client_factory = httpx.AsyncClient if signoff_id else retrying_client
        async with client_factory(timeout=20) as client:
            return await client.post(url, headers=headers, json=payload)

    async def find_signoff_comment(self, issue_key: str, operation_id: str) -> dict | None:
        url = f"{self.base_url}/rest/api/3/issue/{issue_key}/comment"
        start = 0
        async with retrying_client(timeout=20) as client:
            while True:
                response = await client.get(url, headers=self._headers(), params={
                    "startAt": start, "maxResults": 100, "expand": "properties"})
                response.raise_for_status()
                await self._ensure_authenticated(response)
                data = response.json()
                comments = data["comments"]
                for comment in comments:
                    if any(p.get("key") == "jira-testplan-bot.signoff" and p.get("value") == operation_id
                           for p in comment.get("properties") or []):
                        return comment
                if data["startAt"] != start or (not comments and start < data["total"]):
                    raise JiraConnectionError("Could not verify earlier sign-off comments")
                start += len(comments)
                if start >= data["total"]:
                    return None

    async def post_qa_pass_comment(
        self,
        issue_key: str,
        loom_urls: list[str] | None,
        summary: str | None,
        environments: list[str] | None = None,
        mention_account_ids: list[str] | None = None,
        image_attachments: "list[ImageAttachment | tuple[str, str] | tuple[str, str, str | None]] | None" = None,
        pr_loom_urls: list[str] | None = None,
        *, signoff_id: str | None = None,
    ) -> dict | None:
        """Post a QA→UAT pass comment with optional environments / Looms / summary / images.

        `pr_loom_urls` are looms harvested from a merged PR's description
        that the tester opted in to including — rendered with a distinct
        "(from merged PR)" prefix. Returns None when no fields are
        populated (nothing to post). Always creates a new comment — these
        are point-in-time records of each QA pass, not a single living
        document like the test plan.
        """
        body = _build_qa_pass_adf(
            loom_urls,
            summary,
            environments,
            mention_account_ids,
            image_attachments,
            pr_loom_urls,
        )
        if body is None:
            return None

        url = f"{self.base_url}/rest/api/3/issue/{issue_key}/comment"
        headers = {**self._headers(), "Content-Type": "application/json"}

        try:
            r = await self._send_qa_comment(url, headers, body, signoff_id)
        except (httpx.ConnectError, httpx.TimeoutException) as exc:
            raise JiraConnectionError(f"Failed to reach Jira: {exc}") from exc

        if r.status_code == 404:
            await self._ensure_authenticated(r)
            raise JiraNotFoundError(f"Issue not found: {issue_key}")
        if r.status_code == 401:
            error_message, error_type = self._parse_auth_error(r)
            raise JiraAuthError(error_message, status_code=401, error_type=error_type)
        if r.status_code == 403:
            raise JiraAuthError(
                "Jira access forbidden. Check permissions for this issue or verify your account has proper access.",
                status_code=403,
                error_type="insufficient_permissions",
            )
        r.raise_for_status()
        return r.json()

    async def post_qa_fail_comment(
        self,
        issue_key: str,
        reason: str | None,
        loom_urls: list[str] | None,
        image_attachments: "list[ImageAttachment | tuple[str, str] | tuple[str, str, str | None]] | None" = None,
        mention_account_ids: list[str] | None = None,
        target_status: str | None = None,
        *, signoff_id: str | None = None,
    ) -> dict | None:
        """Post a QA fail-back comment (target column = To Do or In Progress).

        Returns None when no reason is supplied (nothing to post — the
        caller still runs the transition). Always creates a new comment.
        `target_status` names the column the ticket is being returned to
        so the marker line matches; defaults to "To Do" for backwards
        compatibility with callers that predate the two-way fail-back.
        """
        body = _build_qa_fail_adf(
            reason,
            loom_urls,
            image_attachments,
            mention_account_ids,
            target_status,
        )
        if body is None:
            return None

        url = f"{self.base_url}/rest/api/3/issue/{issue_key}/comment"
        headers = {**self._headers(), "Content-Type": "application/json"}

        try:
            r = await self._send_qa_comment(url, headers, body, signoff_id)
        except (httpx.ConnectError, httpx.TimeoutException) as exc:
            raise JiraConnectionError(f"Failed to reach Jira: {exc}") from exc

        if r.status_code == 404:
            await self._ensure_authenticated(r)
            raise JiraNotFoundError(f"Issue not found: {issue_key}")
        if r.status_code == 401:
            error_message, error_type = self._parse_auth_error(r)
            raise JiraAuthError(error_message, status_code=401, error_type=error_type)
        if r.status_code == 403:
            raise JiraAuthError(
                "Jira access forbidden. Check permissions for this issue or verify your account has proper access.",
                status_code=403,
                error_type="insufficient_permissions",
            )
        r.raise_for_status()
        return r.json()

    async def upsert_uat_results_comment(
        self, issue_key: str, text: str, comment_id: str | None = None
    ) -> dict:
        """Write the ticket's UAT results comment, editing the existing one.

        `text` starts with `UAT_RESULTS_MARKER`. The comment to edit is
        `comment_id` when the run already recorded one, else the ticket's first
        comment whose opening line carries the marker; otherwise a new comment
        is created. Returns {"id", "updated"}.
        """
        if not comment_id:
            for c in await self.get_comments(issue_key):
                if UAT_RESULTS_MARKER in _first_paragraph_text(c):
                    comment_id = str(c.get("id"))
                    break
        headers = {**self._headers(), "Content-Type": "application/json"}
        payload = {"body": markdown_to_adf(text)}
        base = f"{self.base_url}/rest/api/3/issue/{issue_key}/comment"
        try:
            async with retrying_client(timeout=20) as client:
                r = None
                if comment_id:
                    r = await client.put(f"{base}/{comment_id}", headers=headers, json=payload)
                    if r.status_code == 404:
                        # Deleted by hand since the last run: write a new one.
                        r = None
                updated = r is not None
                if r is None:
                    r = await client.post(base, headers=headers, json=payload)
        except (httpx.ConnectError, httpx.TimeoutException) as exc:
            raise JiraConnectionError(f"Failed to reach Jira: {exc}") from exc

        if r.status_code == 404:
            await self._ensure_authenticated(r)
            raise JiraNotFoundError(f"Issue not found: {issue_key}")
        if r.status_code == 401:
            error_message, error_type = self._parse_auth_error(r)
            raise JiraAuthError(error_message, status_code=401, error_type=error_type)
        if r.status_code == 403:
            raise JiraAuthError(
                "Jira access forbidden. Check permissions for this issue or verify your account has proper access.",
                status_code=403,
                error_type="insufficient_permissions",
            )
        r.raise_for_status()
        return {"id": str(r.json().get("id")), "updated": updated}

    async def get_comments(self, issue_key: str) -> list[dict]:
        """
        Fetch all comments for a Jira issue.

        Args:
            issue_key: The Jira issue key (e.g., "PROJ-123")

        Returns:
            list[dict]: List of comment objects from Jira API

        Raises:
            JiraNotFoundError: If the issue doesn't exist
            JiraAuthError: If authentication fails or permissions are insufficient
            JiraConnectionError: If Jira is unreachable
        """
        url = f"{self.base_url}/rest/api/3/issue/{issue_key}/comment"

        try:
            async with retrying_client(timeout=20) as client:
                r = await client.get(url, headers=self._headers())
        except (httpx.ConnectError, httpx.TimeoutException) as exc:
            raise JiraConnectionError(f"Failed to reach Jira: {exc}") from exc

        if r.status_code == 404:
            await self._ensure_authenticated(r)
            raise JiraNotFoundError(f"Issue not found: {issue_key}")
        if r.status_code == 401:
            error_message, error_type = self._parse_auth_error(r)
            raise JiraAuthError(error_message, status_code=401, error_type=error_type)
        if r.status_code == 403:
            raise JiraAuthError(
                "Jira access forbidden. Check permissions for this issue or verify your account has proper access.",
                status_code=403,
                error_type="insufficient_permissions",
            )
        r.raise_for_status()

        response_data = r.json()
        return response_data.get("comments", [])

    async def update_comment(
        self,
        issue_key: str,
        comment_id: str,
        comment_text: str,
        kind: PlanCommentKind = PlanCommentKind.single,
    ) -> dict:
        """
        Update an existing comment on a Jira issue.

        Args:
            issue_key: The Jira issue key (e.g., "PROJ-123")
            comment_id: The ID of the comment to update
            comment_text: Plain text comment to replace with

        Returns:
            dict: Response from Jira API with updated comment metadata

        Raises:
            JiraNotFoundError: If the issue or comment doesn't exist
            JiraAuthError: If authentication fails or permissions are insufficient
            JiraConnectionError: If Jira is unreachable
        """
        url = f"{self.base_url}/rest/api/3/issue/{issue_key}/comment/{comment_id}"

        payload = {
            "body": _comment_body_adf(comment_text, kind)
        }

        headers = {
            **self._headers(),
            "Content-Type": "application/json"
        }

        try:
            async with retrying_client(timeout=20) as client:
                r = await client.put(url, headers=headers, json=payload)
        except (httpx.ConnectError, httpx.TimeoutException) as exc:
            raise JiraConnectionError(f"Failed to reach Jira: {exc}") from exc

        if r.status_code == 404:
            await self._ensure_authenticated(r)
            raise JiraNotFoundError(f"Comment not found: {comment_id} on issue {issue_key}")
        if r.status_code == 401:
            error_message, error_type = self._parse_auth_error(r)
            raise JiraAuthError(error_message, status_code=401, error_type=error_type)
        if r.status_code == 403:
            raise JiraAuthError(
                "Jira access forbidden. Check permissions for this comment or verify your account has proper access.",
                status_code=403,
                error_type="insufficient_permissions",
            )
        if r.status_code == 400 and "CONTENT_LIMIT_EXCEEDED" in r.text:
            raise JiraContentLimitError(
                "Test plan is too large for a single Jira comment "
                "(Jira's limit is ~32KB). Try shortening the plan or "
                "splitting it across multiple tickets."
            )
        r.raise_for_status()

        return r.json()

    async def last_entered_status(self, issue_key: str, status_name: str) -> dict | None:
        """When and by whom the issue last moved into `status_name`, from its changelog.

        Returns ``{"at": iso, "by": display name, "by_account_id": id}`` or
        None when the changelog shows no such move.
        """
        url = f"{self.base_url}/rest/api/3/issue/{issue_key}"
        params = {"fields": "status", "expand": "changelog"}
        try:
            async with retrying_client(timeout=20) as client:
                r = await client.get(url, headers=self._headers(), params=params)
        except (httpx.ConnectError, httpx.TimeoutException) as exc:
            raise JiraConnectionError(f"Failed to reach Jira: {exc}") from exc
        if r.status_code == 404:
            await self._ensure_authenticated(r)
            raise JiraNotFoundError(f"Issue not found: {issue_key}")
        r.raise_for_status()
        latest = None
        for history in r.json().get("changelog", {}).get("histories", []):
            for item in history.get("items", []):
                if item.get("field") == "status" and (item.get("toString") or "") == status_name:
                    at = history.get("created") or ""
                    if latest is None or at > latest["at"]:
                        author = history.get("author") or {}
                        latest = {"at": at, "by": author.get("displayName"),
                                  "by_account_id": author.get("accountId")}
        return latest

    async def status_moves(self, issue_key: str) -> dict:
        """The issue's current status and every status move in its changelog.

        Returns ``{"status": name, "moves": [{"at": iso, "from": name, "to": name}]}``,
        oldest first. Raises the Jira errors, so a caller cannot read "could
        not ask" as "never moved".
        """
        url = f"{self.base_url}/rest/api/3/issue/{issue_key}"
        params = {"fields": "status", "expand": "changelog"}
        try:
            async with retrying_client(timeout=20) as client:
                r = await client.get(url, headers=self._headers(), params=params)
        except (httpx.ConnectError, httpx.TimeoutException) as exc:
            raise JiraConnectionError(f"Failed to reach Jira: {exc}") from exc
        if r.status_code == 404:
            await self._ensure_authenticated(r)
            raise JiraNotFoundError(f"Issue not found: {issue_key}")
        r.raise_for_status()
        data = r.json()
        moves = []
        for history in data.get("changelog", {}).get("histories", []):
            for item in history.get("items", []):
                if item.get("field") == "status":
                    moves.append({"at": history.get("created") or "",
                                  "from": item.get("fromString") or "",
                                  "to": item.get("toString") or ""})
        moves.sort(key=lambda m: m["at"])
        status = ((data.get("fields") or {}).get("status") or {}).get("name")
        return {"status": status, "moves": moves}

    async def intake_snapshot(self, issue_key: str, status_name: str) -> dict:
        """Status, assignee and who changed the assignee since the issue last
        entered `status_name`, from one read (auto-intake, n31).

        Returns ``{"issue_id", "issue_type", "status", "status_category", "assignee_account_id",
        "assignee_name", "entered_at", "entered_by", "entered_by_account_id",
        "prior_assignee_account_id", "assignee_changes"}``, where
        ``assignee_changes`` lists ``{"at", "from_account_id", "to_account_id",
        "to_name", "by", "by_account_id"}`` for each assignee change made after
        the move into `status_name` (in a later changelog entry than the move
        itself). ``entered_by*`` is who made that move and
        ``prior_assignee_account_id`` the last person assigned up to and
        including it (the developer, even one who unassigned themselves);
        auto-intake reads both as the ticket's developer (n58). Raises the Jira
        error family when the issue cannot be read, never returns a guess.
        """
        url = f"{self.base_url}/rest/api/3/issue/{issue_key}"
        params = {"fields": "status,assignee,issuetype", "expand": "changelog"}
        try:
            async with retrying_client(timeout=20) as client:
                r = await client.get(url, headers=self._headers(), params=params)
        except (httpx.ConnectError, httpx.TimeoutException) as exc:
            raise JiraConnectionError(f"Failed to reach Jira: {exc}") from exc
        if r.status_code == 404:
            await self._ensure_authenticated(r)
            raise JiraNotFoundError(f"Issue not found: {issue_key}")
        if r.status_code == 401:
            error_message, error_type = self._parse_auth_error(r)
            raise JiraAuthError(error_message, status_code=401, error_type=error_type)
        r.raise_for_status()
        data = r.json()
        fields = data.get("fields") or {}
        status = fields.get("status") or {}
        category = status.get("statusCategory") or {}
        assignee = fields.get("assignee") or {}
        histories = sorted(
            (data.get("changelog") or {}).get("histories") or [],
            key=lambda h: h.get("created") or "",
        )
        wanted = status_name.strip().lower()
        entered_idx = None
        for i, history in enumerate(histories):
            if any(item.get("field") == "status"
                   and (item.get("toString") or "").strip().lower() == wanted
                   for item in history.get("items") or []):
                entered_idx = i
        changes = []
        prior = None
        entered_by = {}
        if entered_idx is not None:
            entered_by = histories[entered_idx].get("author") or {}
            for history in histories[:entered_idx + 1]:
                for item in history.get("items") or []:
                    if item.get("field") == "assignee" and (item.get("to") or item.get("from")):
                        prior = item.get("to") or item.get("from")
            for history in histories[entered_idx + 1:]:
                author = history.get("author") or {}
                for item in history.get("items") or []:
                    if item.get("field") == "assignee":
                        changes.append({
                            "at": history.get("created"),
                            "from_account_id": item.get("from"),
                            "to_account_id": item.get("to"),
                            "to_name": item.get("toString"),
                            "by": author.get("displayName"),
                            "by_account_id": author.get("accountId"),
                        })
            if prior is None and changes:
                prior = changes[0].get("from_account_id")
        return {
            "issue_id": data.get("id"),
            "issue_type": (fields.get("issuetype") or {}).get("name"),
            "status": status.get("name"),
            "status_category": category.get("key") if isinstance(category, dict) else None,
            "assignee_account_id": assignee.get("accountId"),
            "assignee_name": assignee.get("displayName"),
            "entered_at": histories[entered_idx].get("created") if entered_idx is not None else None,
            "entered_by": entered_by.get("displayName"),
            "entered_by_account_id": entered_by.get("accountId"),
            "prior_assignee_account_id": prior,
            "assignee_changes": changes,
        }

    async def get_attachments(self, issue_key: str) -> list[dict]:
        """The issue's attachments as Jira lists them (id, filename, …)."""
        url = f"{self.base_url}/rest/api/3/issue/{issue_key}?fields=attachment"
        try:
            async with retrying_client(timeout=20) as client:
                r = await client.get(url, headers=self._headers())
        except (httpx.ConnectError, httpx.TimeoutException) as exc:
            raise JiraConnectionError(f"Failed to reach Jira: {exc}") from exc
        if r.status_code == 404:
            await self._ensure_authenticated(r)
            raise JiraNotFoundError(f"Issue not found: {issue_key}")
        r.raise_for_status()
        return (r.json().get("fields") or {}).get("attachment") or []

    async def delete_attachment(self, attachment_id: str) -> None:
        """Delete one attachment. Already gone (404) counts as deleted."""
        url = f"{self.base_url}/rest/api/3/attachment/{attachment_id}"
        try:
            async with retrying_client(timeout=20) as client:
                r = await client.delete(url, headers=self._headers())
        except (httpx.ConnectError, httpx.TimeoutException) as exc:
            raise JiraConnectionError(f"Failed to reach Jira: {exc}") from exc
        if r.status_code == 404:
            await self._ensure_authenticated(r)
            return
        r.raise_for_status()

    async def download_attachment_text(self, attachment_id: str) -> str:
        """The content of a text attachment, e.g. the full plan behind an index."""
        url = f"{self.base_url}/rest/api/3/attachment/content/{attachment_id}"
        try:
            async with retrying_client(timeout=30) as client:
                r = await client.get(url, headers=self._headers(), follow_redirects=True)
        except (httpx.ConnectError, httpx.TimeoutException) as exc:
            raise JiraConnectionError(f"Failed to reach Jira: {exc}") from exc
        if r.status_code == 404:
            await self._ensure_authenticated(r)
            raise JiraNotFoundError(f"Attachment not found: {attachment_id}")
        r.raise_for_status()
        return r.content.decode("utf-8")

    async def _delete_plan_attachments(
        self, issue_key: str, filename: str, keep_id: str | None
    ) -> None:
        """Remove earlier copies of a plan file, keeping `keep_id`.

        Best effort: a leftover file is clutter, not a wrong plan — the comment
        links to the current one by id — so a failure here is logged and the
        post still reports what it did."""
        try:
            for att in await self.get_attachments(issue_key):
                att_id = str(att.get("id") or "")
                if att.get("filename") == filename and att_id and att_id != keep_id:
                    await self.delete_attachment(att_id)
        except Exception as e:
            logger.warning(
                "Could not clear earlier %s attachments on %s: %s", filename, issue_key, e
            )

    async def delete_comment(self, issue_key: str, comment_id: str) -> None:
        """Delete a comment from a Jira issue.

        Used to clear test plan parts left over when a regenerated plan needs
        fewer comments than the one it replaces. A comment that is already gone
        (404) counts as deleted — the goal is its absence, not the delete call.
        """
        url = f"{self.base_url}/rest/api/3/issue/{issue_key}/comment/{comment_id}"

        try:
            async with retrying_client(timeout=20) as client:
                r = await client.delete(url, headers=self._headers())
        except (httpx.ConnectError, httpx.TimeoutException) as exc:
            raise JiraConnectionError(f"Failed to reach Jira: {exc}") from exc

        if r.status_code == 404:
            await self._ensure_authenticated(r)
            return
        if r.status_code == 401:
            error_message, error_type = self._parse_auth_error(r)
            raise JiraAuthError(error_message, status_code=401, error_type=error_type)
        if r.status_code == 403:
            raise JiraAuthError(
                "Jira access forbidden. Check permissions for this comment or verify your account has proper access.",
                status_code=403,
                error_type="insufficient_permissions",
            )
        r.raise_for_status()

    # The configured user's accountId is fixed for the lifetime of the
    # process — cache it on the class so repeated issue fetches don't
    # each pay a /myself round-trip.
    _my_account_id_cache: str | None = None

    async def get_my_account_id(self) -> str:
        """Return the accountId of the configured Jira user (via /myself)."""
        if JiraClient._my_account_id_cache:
            return JiraClient._my_account_id_cache
        url = f"{self.base_url}/rest/api/3/myself"
        try:
            async with retrying_client(timeout=20) as client:
                r = await client.get(url, headers=self._headers())
        except (httpx.ConnectError, httpx.TimeoutException) as exc:
            raise JiraConnectionError(f"Failed to reach Jira: {exc}") from exc

        if r.status_code == 401:
            error_message, error_type = self._parse_auth_error(r)
            raise JiraAuthError(error_message, status_code=401, error_type=error_type)
        r.raise_for_status()
        account_id = r.json()["accountId"]
        JiraClient._my_account_id_cache = account_id
        return account_id

    async def get_sibling_subtasks_info(self, issue_key: str) -> dict | None:
        """Fetch the parent of `issue_key` and its current list of subtasks.

        Used to decide whether passing the last sibling subtask to UAT should
        also move the parent. Returns None when the issue has no parent.

        Two GETs: one to read the issue's `parent` reference, one to read the
        parent's `subtasks` field (each entry includes status name + category).
        """
        url = f"{self.base_url}/rest/api/3/issue/{issue_key}"
        params = {"fields": "parent"}
        try:
            async with retrying_client(timeout=20) as client:
                r = await client.get(url, headers=self._headers(), params=params)
        except (httpx.ConnectError, httpx.TimeoutException) as exc:
            raise JiraConnectionError(f"Failed to reach Jira: {exc}") from exc

        if r.status_code == 404:
            await self._ensure_authenticated(r)
            raise JiraNotFoundError(f"Issue not found: {issue_key}")
        if r.status_code == 401:
            error_message, error_type = self._parse_auth_error(r)
            raise JiraAuthError(error_message, status_code=401, error_type=error_type)
        r.raise_for_status()

        parent = (r.json().get("fields") or {}).get("parent") or {}
        parent_key = parent.get("key")
        if not parent_key:
            return None
        parent_issue_type = (
            (parent.get("fields") or {}).get("issuetype") or {}
        ).get("name", "")

        url2 = f"{self.base_url}/rest/api/3/issue/{parent_key}"
        params2 = {"fields": "subtasks"}
        try:
            async with retrying_client(timeout=20) as client:
                r2 = await client.get(url2, headers=self._headers(), params=params2)
        except (httpx.ConnectError, httpx.TimeoutException) as exc:
            raise JiraConnectionError(f"Failed to reach Jira: {exc}") from exc

        if r2.status_code == 404:
            raise JiraNotFoundError(f"Issue not found: {parent_key}")
        if r2.status_code == 401:
            error_message, error_type = self._parse_auth_error(r2)
            raise JiraAuthError(error_message, status_code=401, error_type=error_type)
        r2.raise_for_status()

        subtasks = (r2.json().get("fields") or {}).get("subtasks") or []
        return {
            "parent_key": parent_key,
            "parent_issue_type": parent_issue_type,
            "subtasks": subtasks,
        }

    async def get_subtasks_of(self, issue_key: str) -> list[dict]:
        """Return the direct subtasks of `issue_key` (empty list if none).

        Used by the parent → subtasks cascade in `run_workflow_action`. Each
        entry mirrors what Jira returns under `fields.subtasks` — at minimum
        `key` and `fields.status` — which is enough to decide whether the
        subtask still needs to be moved.
        """
        url = f"{self.base_url}/rest/api/3/issue/{issue_key}"
        params = {"fields": "subtasks"}
        try:
            async with retrying_client(timeout=20) as client:
                r = await client.get(url, headers=self._headers(), params=params)
        except (httpx.ConnectError, httpx.TimeoutException) as exc:
            raise JiraConnectionError(f"Failed to reach Jira: {exc}") from exc

        if r.status_code == 404:
            await self._ensure_authenticated(r)
            raise JiraNotFoundError(f"Issue not found: {issue_key}")
        if r.status_code == 401:
            error_message, error_type = self._parse_auth_error(r)
            raise JiraAuthError(error_message, status_code=401, error_type=error_type)
        r.raise_for_status()

        return (r.json().get("fields") or {}).get("subtasks") or []

    async def get_issue_status(self, issue_key: str) -> str | None:
        """Return the current status name of `issue_key`, or None if missing."""
        return (await self._get_status_field(issue_key)).get("name")

    async def get_issue_status_detail(self, issue_key: str) -> tuple[str | None, str | None]:
        """`(status name, status category key)` — the key is "new",
        "indeterminate" or "done", which a team's own status names are not."""
        status = await self._get_status_field(issue_key)
        category = status.get("statusCategory") or {}
        return status.get("name"), (category.get("key") if isinstance(category, dict) else None)

    async def get_issue_summary(self, issue_key: str) -> str | None:
        """The issue's title (``summary``), or None when it has none."""
        return (await self._get_fields(issue_key, "summary")).get("summary") or None

    async def _get_status_field(self, issue_key: str) -> dict:
        return (await self._get_fields(issue_key, "status")).get("status") or {}

    async def _get_fields(self, issue_key: str, fields: str) -> dict:
        url = f"{self.base_url}/rest/api/3/issue/{issue_key}"
        params = {"fields": fields}
        try:
            async with retrying_client(timeout=20) as client:
                r = await client.get(url, headers=self._headers(), params=params)
        except (httpx.ConnectError, httpx.TimeoutException) as exc:
            raise JiraConnectionError(f"Failed to reach Jira: {exc}") from exc

        if r.status_code == 404:
            await self._ensure_authenticated(r)
            raise JiraNotFoundError(f"Issue not found: {issue_key}")
        if r.status_code == 401:
            error_message, error_type = self._parse_auth_error(r)
            raise JiraAuthError(error_message, status_code=401, error_type=error_type)
        r.raise_for_status()

        return r.json().get("fields") or {}

    async def list_transitions(self, issue_key: str) -> list[dict]:
        """List available transitions from the issue's current status."""
        url = f"{self.base_url}/rest/api/3/issue/{issue_key}/transitions"
        try:
            async with retrying_client(timeout=20) as client:
                r = await client.get(url, headers=self._headers())
        except (httpx.ConnectError, httpx.TimeoutException) as exc:
            raise JiraConnectionError(f"Failed to reach Jira: {exc}") from exc

        if r.status_code == 404:
            await self._ensure_authenticated(r)
            raise JiraNotFoundError(f"Issue not found: {issue_key}")
        if r.status_code == 401:
            error_message, error_type = self._parse_auth_error(r)
            raise JiraAuthError(error_message, status_code=401, error_type=error_type)
        r.raise_for_status()
        return r.json().get("transitions", [])

    async def transition_issue(self, issue_key: str, transition_id: str) -> None:
        """Execute a workflow transition on an issue."""
        url = f"{self.base_url}/rest/api/3/issue/{issue_key}/transitions"
        headers = {**self._headers(), "Content-Type": "application/json"}
        payload = {"transition": {"id": transition_id}}
        try:
            async with retrying_client(timeout=20) as client:
                r = await client.post(url, headers=headers, json=payload)
        except (httpx.ConnectError, httpx.TimeoutException) as exc:
            raise JiraConnectionError(f"Failed to reach Jira: {exc}") from exc

        if r.status_code == 404:
            await self._ensure_authenticated(r)
            raise JiraNotFoundError(f"Issue not found: {issue_key}")
        if r.status_code == 401:
            error_message, error_type = self._parse_auth_error(r)
            raise JiraAuthError(error_message, status_code=401, error_type=error_type)
        if r.status_code == 403:
            raise JiraAuthError(
                "Jira access forbidden. Check permissions for transitioning this issue.",
                status_code=403,
                error_type="insufficient_permissions",
            )
        r.raise_for_status()

    async def add_human_tested_label(self, issue_key: str, attestation: dict[str, str]) -> None:
        """Add the label and record the attestation with the same issue edit."""
        url = f"{self.base_url}/rest/api/3/issue/{issue_key}"
        headers = {**self._headers(), "Content-Type": "application/json"}
        payload = {
            "update": {"labels": [{"add": settings.human_tested_label}]},
            "properties": [{"key": "jira-testplan-bot.human-tested", "value": attestation}],
        }
        async with retrying_client(timeout=20) as client:
            response = await client.put(url, headers=headers, json=payload)
        response.raise_for_status()

    async def assign_issue(self, issue_key: str, account_id: str | None) -> None:
        """Assign an issue to the given accountId. Pass None to unassign."""
        url = f"{self.base_url}/rest/api/3/issue/{issue_key}/assignee"
        headers = {**self._headers(), "Content-Type": "application/json"}
        payload = {"accountId": account_id}
        try:
            async with retrying_client(timeout=20) as client:
                r = await client.put(url, headers=headers, json=payload)
        except (httpx.ConnectError, httpx.TimeoutException) as exc:
            raise JiraConnectionError(f"Failed to reach Jira: {exc}") from exc

        if r.status_code == 404:
            await self._ensure_authenticated(r)
            raise JiraNotFoundError(f"Issue not found: {issue_key}")
        if r.status_code == 401:
            error_message, error_type = self._parse_auth_error(r)
            raise JiraAuthError(error_message, status_code=401, error_type=error_type)
        if r.status_code == 403:
            raise JiraAuthError(
                "Jira access forbidden. Check permissions for assigning this issue.",
                status_code=403,
                error_type="insufficient_permissions",
            )
        r.raise_for_status()

    async def get_prior_assignee_account_id(
        self, issue_key: str, exclude_account_id: str | None = None
    ) -> tuple[str | None, str | None]:
        """Return (accountId, displayName) of the most recent prior assignee from changelog.

        Walks the changelog newest-first; the most recent assignee change's `from`
        field is the person who had the ticket before the current assignee. Returns
        (None, None) if there's no prior assignee (e.g. ticket only ever had one
        assignee, or was just unassigned → assigned).

        `exclude_account_id` skips entries whose `from` matches it. Pass the
        bot's own account when reassigning out of testing — pull-to-testing
        always parks the ticket on the bot, so those entries aren't real
        developer ownership and shouldn't win as "prior assignee".
        """
        url = f"{self.base_url}/rest/api/3/issue/{issue_key}"
        params = {"fields": "assignee", "expand": "changelog"}
        try:
            async with retrying_client(timeout=20) as client:
                r = await client.get(url, headers=self._headers(), params=params)
        except (httpx.ConnectError, httpx.TimeoutException) as exc:
            raise JiraConnectionError(f"Failed to reach Jira: {exc}") from exc

        if r.status_code == 404:
            await self._ensure_authenticated(r)
            raise JiraNotFoundError(f"Issue not found: {issue_key}")
        if r.status_code == 401:
            error_message, error_type = self._parse_auth_error(r)
            raise JiraAuthError(error_message, status_code=401, error_type=error_type)
        r.raise_for_status()

        data = r.json()
        # Jira returns histories oldest-first; reverse to scan newest-first.
        # Walk all assignee changes and return the most recent non-null `from`.
        # We can't bail on the first assignee item: a "null -> me" entry (e.g.
        # picking up an unassigned ticket) hides earlier assignees behind it.
        histories = list(reversed(data.get("changelog", {}).get("histories", [])))
        for history in histories:
            for item in history.get("items", []):
                if item.get("field") != "assignee":
                    continue
                prior_id = item.get("from")
                if not prior_id:
                    continue
                if exclude_account_id and prior_id == exclude_account_id:
                    continue
                prior_name = item.get("fromString")
                if is_blocked_bot_display_name(prior_name):
                    continue
                return prior_id, prior_name
        return None, None

    async def _get_issue_internal_id(self, issue_key: str) -> str | None:
        """Fetch only the numeric internal ID for an issue key. Used by the
        dev-status API, which keys off issueId rather than issueKey.
        """
        url = f"{self.base_url}/rest/api/3/issue/{issue_key}"
        params = {"fields": "summary"}
        try:
            async with retrying_client(timeout=15) as client:
                r = await client.get(url, headers=self._headers(), params=params)
        except (httpx.ConnectError, httpx.TimeoutException) as exc:
            raise JiraConnectionError(f"Failed to reach Jira: {exc}") from exc

        if r.status_code == 404:
            await self._ensure_authenticated(r)
            raise JiraNotFoundError(f"Issue not found: {issue_key}")
        if r.status_code == 401:
            error_message, error_type = self._parse_auth_error(r)
            raise JiraAuthError(error_message, status_code=401, error_type=error_type)
        if r.status_code != 200:
            return None
        return r.json().get("id")

    async def _list_dev_status_pr_summaries(self, issue_id: str) -> list[dict]:
        """Return {"url", "status"} for each PR the dev-status API surfaces.

        Jira's dev-status API knows each PR's lifecycle state ("OPEN",
        "MERGED", "DECLINED", …) without a round-trip to GitHub. Callers
        that only need to filter by state can use this instead of
        fetching full PR details.

        Returns [] on any transport failure — callers treat it as
        "no PRs linked" and move on.
        """
        summary_url = (
            f"{self.base_url}/rest/dev-status/latest/issue/summary?issueId={issue_id}"
        )
        rows: list[dict] = []
        try:
            async with retrying_client(timeout=10) as client:
                summary_response = await client.get(summary_url, headers=self._headers())
                if summary_response.status_code != 200:
                    return []
                summary_info = summary_response.json().get("summary", {})
                pr_summary = summary_info.get("pullrequest", {}).get("byInstanceType", {})
                application_types = list(pr_summary.keys())

                for app_type in application_types:
                    pr_response = await client.get(
                        f"{self.base_url}/rest/dev-status/latest/issue/detail",
                        headers=self._headers(),
                        params={
                            "issueId": issue_id,
                            "applicationType": app_type,
                            "dataType": "pullrequest",
                        },
                    )
                    if pr_response.status_code != 200:
                        continue
                    for detail in pr_response.json().get("detail", []):
                        for pr in detail.get("pullRequests", []):
                            url = pr.get("url")
                            if url:
                                rows.append({
                                    "url": url,
                                    "status": pr.get("status") or "",
                                })
        except Exception as e:
            logger.warning(f"Dev-status PR summary lookup failed for issue {issue_id}: {e}")
            return []

        # De-dupe by URL, keeping the first-seen status.
        seen: set[str] = set()
        unique: list[dict] = []
        for row in rows:
            if row["url"] in seen:
                continue
            seen.add(row["url"])
            unique.append(row)
        return unique

    async def _list_dev_status_pr_urls(self, issue_id: str) -> list[str]:
        """Return GitHub PR URLs linked to an issue via the dev-status API.

        Slim variant of `_get_development_info` that skips commits, branches,
        and per-PR enrichment. Used when we only need to walk linked PRs.
        """
        summary_url = (
            f"{self.base_url}/rest/dev-status/latest/issue/summary?issueId={issue_id}"
        )
        urls: list[str] = []
        try:
            async with retrying_client(timeout=10) as client:
                summary_response = await client.get(summary_url, headers=self._headers())
                if summary_response.status_code != 200:
                    return []
                summary_info = summary_response.json().get("summary", {})
                pr_summary = summary_info.get("pullrequest", {}).get("byInstanceType", {})
                application_types = list(pr_summary.keys())

                for app_type in application_types:
                    pr_response = await client.get(
                        f"{self.base_url}/rest/dev-status/latest/issue/detail",
                        headers=self._headers(),
                        params={
                            "issueId": issue_id,
                            "applicationType": app_type,
                            "dataType": "pullrequest",
                        },
                    )
                    if pr_response.status_code != 200:
                        continue
                    for detail in pr_response.json().get("detail", []):
                        for pr in detail.get("pullRequests", []):
                            url = pr.get("url")
                            if url:
                                urls.append(url)
        except Exception as e:
            logger.warning(f"Dev-status PR lookup failed for issue {issue_id}: {e}")
            return []

        # De-dupe while preserving order.
        seen: set[str] = set()
        unique = []
        for u in urls:
            if u not in seen:
                seen.add(u)
                unique.append(u)
        return unique

    async def find_user(self, query: str) -> tuple[str | None, str | None]:
        """Search Jira users by email or display name.

        Returns the first active human user (skipping app/bot accounts) as
        (accountId, displayName), or (None, None) if no match.
        """
        if not query:
            return None, None
        url = f"{self.base_url}/rest/api/3/user/search"
        params = {"query": query, "maxResults": 5}
        try:
            async with retrying_client(timeout=15) as client:
                r = await client.get(url, headers=self._headers(), params=params)
        except (httpx.ConnectError, httpx.TimeoutException) as exc:
            raise JiraConnectionError(f"Failed to reach Jira: {exc}") from exc

        if r.status_code == 401:
            error_message, error_type = self._parse_auth_error(r)
            raise JiraAuthError(error_message, status_code=401, error_type=error_type)
        if r.status_code != 200:
            return None, None

        for user in r.json() or []:
            if user.get("accountType") and user.get("accountType") != "atlassian":
                continue
            if user.get("active") is False:
                continue
            return user.get("accountId"), user.get("displayName")
        return None, None

    async def search_users(
        self, query: str, max_results: int = 5
    ) -> list[dict[str, str]]:
        """Return up to `max_results` active human users matching `query`.

        Feeds the Pass-to-UAT "add someone else" picker so testers can @-mention
        or reassign to people outside the ticket's existing history. Same
        active/atlassian filter as `find_user`, but the caller wants a short
        list to render rather than a single hit.
        """
        if not query:
            return []
        url = f"{self.base_url}/rest/api/3/user/search"
        params = {"query": query, "maxResults": max(1, min(max_results, 20))}
        try:
            async with retrying_client(timeout=15) as client:
                r = await client.get(url, headers=self._headers(), params=params)
        except (httpx.ConnectError, httpx.TimeoutException) as exc:
            raise JiraConnectionError(f"Failed to reach Jira: {exc}") from exc

        if r.status_code == 401:
            error_message, error_type = self._parse_auth_error(r)
            raise JiraAuthError(error_message, status_code=401, error_type=error_type)
        if r.status_code != 200:
            return []

        results: list[dict[str, str]] = []
        for user in r.json() or []:
            if user.get("accountType") and user.get("accountType") != "atlassian":
                continue
            if user.get("active") is False:
                continue
            account_id = user.get("accountId")
            display_name = user.get("displayName")
            if not account_id or not display_name:
                continue
            if is_blocked_bot_display_name(display_name):
                continue
            results.append({"account_id": account_id, "display_name": display_name})
            if len(results) >= max_results:
                break
        return results

    async def get_top_pr_contributor_account_id(
        self, issue_key: str, exclude_account_id: str | None = None
    ) -> tuple[str | None, str | None]:
        """Find the Jira user who authored the linked PRs with the most code changes.

        Walks PRs surfaced by the dev-status API, scores each PR's author by
        `total_additions + total_deletions`, picks the top scorer, then maps
        the GitHub login back to a Jira accountId via (in order) commit
        author email, public profile email, public profile name, and login.

        Returns (None, None) if there are no linked PRs, the GitHub token
        isn't configured, or no Jira user matches the top contributor.

        `exclude_account_id` rejects matches resolving to that account (e.g.
        the bot itself) — name/login fallbacks are loose and could otherwise
        accidentally resolve to the bot user.
        """
        if not settings.github_token:
            return None, None

        issue_id = await self._get_issue_internal_id(issue_key)
        if not issue_id:
            return None, None

        pr_urls = await self._list_dev_status_pr_urls(issue_id)
        if not pr_urls:
            return None, None

        github_client = GitHubClient()
        # login -> {"changes": int, "pr_urls": list[str]} so we can later look
        # up a commit email from one of *this author's* PRs, not just any PR.
        author_stats: dict[str, dict] = {}
        for pr_url in pr_urls:
            if "github.com" not in pr_url:
                continue
            details = await github_client.fetch_pr_details(
                pr_url, include_patch=False, include_comments=False
            )
            if not details or not details.author:
                continue
            login = details.author
            changes = (details.total_additions or 0) + (details.total_deletions or 0)
            entry = author_stats.setdefault(login, {"changes": 0, "pr_urls": []})
            entry["changes"] += changes
            entry["pr_urls"].append(pr_url)

        if not author_stats:
            return None, None

        top_login, top_entry = max(
            author_stats.items(), key=lambda item: item[1]["changes"]
        )

        # The configured team mapping is the most reliable signal: GitHub
        # display names diverge from Jira ones, and some commit emails are
        # GitHub noreply addresses that no Jira search can resolve. Use it
        # before falling through to the loose email/name search.
        mapped = team_jira_user_for_github_login(top_login)
        if mapped:
            account_id, display_name = mapped
            if not exclude_account_id or account_id != exclude_account_id:
                return account_id, display_name

        # Build search queries in best-to-worst order. The first one that
        # resolves to a Jira user wins.
        queries: list[str] = []
        for pr_url in top_entry["pr_urls"]:
            commit_email = await github_client.fetch_pr_author_commit_email(pr_url)
            if commit_email:
                queries.append(commit_email)
                break

        profile = await github_client.fetch_user_profile(top_login)
        if profile:
            if profile.get("email"):
                queries.append(profile["email"])
            if profile.get("name"):
                queries.append(profile["name"])
        queries.append(top_login)

        for query in queries:
            account_id, display_name = await self.find_user(query)
            if not account_id:
                continue
            if exclude_account_id and account_id == exclude_account_id:
                continue
            if is_blocked_bot_display_name(display_name):
                continue
            return account_id, display_name
        return None, None
