"""
Analyze Jira issue descriptions for completeness — flag concrete gaps a QA tester
would have to chase the reporter/PM about (missing AC, missing repro steps, etc.).

Per-issue-type rules:
  - Bug: needs reproduction steps + expected-vs-actual behavior
  - everything else (Story/Task/Sub-task/Improvement/…): needs acceptance criteria

When the description is missing entirely, only the "Missing description" gap is
reported — the type-specific gaps would be noise.
"""

import re

from .models import DescriptionAnalysis

_AC_KEYWORDS = (
    "acceptance criteria",
    "ac:",
    "acceptance:",
    "should:",
    "must:",
    "given ",
    " when ",
    " then ",
)

_REPRO_KEYWORDS = (
    "steps to reproduce",
    "reproduction steps",
    "to reproduce",
    "repro:",
    "reproduce:",
    "repro steps",
)

_EXPECTED_ACTUAL_KEYWORDS = (
    "expected result",
    "expected behavior",
    "expected behaviour",
    "expected:",
    "actual result",
    "actual behavior",
    "actual behaviour",
    "actual:",
)


def analyze_description(
    description: str | None,
    issue_type: str | None = None,
) -> DescriptionAnalysis:
    """Detect concrete gaps in a Jira description for a QA reader."""
    clean_text = (description or "").strip()
    char_count = len(clean_text)
    word_count = len(clean_text.split()) if clean_text else 0

    if not clean_text:
        return DescriptionAnalysis(
            has_description=False,
            gaps=["Missing description"],
            char_count=0,
            word_count=0,
        )

    lower_text = clean_text.lower()
    gaps: list[str] = []
    issue_type_lower = (issue_type or "").lower()

    if issue_type_lower == "bug":
        if not any(k in lower_text for k in _REPRO_KEYWORDS):
            gaps.append("Missing reproduction steps")
        if not any(k in lower_text for k in _EXPECTED_ACTUAL_KEYWORDS):
            gaps.append("Missing expected vs. actual behavior")
    else:
        if not any(k in lower_text for k in _AC_KEYWORDS):
            gaps.append("Missing acceptance criteria")

    return DescriptionAnalysis(
        has_description=True,
        gaps=gaps,
        char_count=char_count,
        word_count=word_count,
    )


# Heading variants we treat as the start of an Acceptance Criteria block.
# Match must be the whole non-bullet content on a line (after stripping markdown
# heading markers and bold wrappers), case-insensitive.
_AC_HEADING_RE = re.compile(
    r"""^                       # start
        (?:\#{1,6}\s+)?         # optional markdown heading hashes
        \**\s*                  # optional bold markers
        (?:[a-z][\w/&-]{0,11}\s+){0,2}  # optional qualifier: "UX", "Functional", "Design"
        (?:acceptance\s+criteria|ac)   # heading text
        \s*\**                  # trailing bold markers
        \s*:?\s*                # optional trailing colon
        $""",
    re.IGNORECASE | re.VERBOSE,
)

# Headings that begin a *different* section — once we hit one, the AC block is over.
# We intentionally end at any new header line; AC blocks are usually short.
_NEXT_SECTION_RE = re.compile(r"^(?:\#{1,6}\s+|\*\*[^*]+\*\*\s*:?\s*$)")

# Stale-AC headings we explicitly skip per existing SYSTEM_PROMPT rule.
_STALE_AC_RE = re.compile(
    r"\b(?:og|old|original|previous|prior)\s+(?:ac|acceptance\s+criteria)\b",
    re.IGNORECASE,
)

# Well-known section names that ALWAYS terminate the AC block, even when they
# are immediately followed by their own bullet list. Without this denylist the
# "grouping sub-label" rule below (a heading followed by bullets keeps the AC
# block open) would wrongly swallow an "Out of Scope" or "Implementation Notes"
# bullet list as acceptance criteria.
_TERMINAL_AC_SECTION_RE = re.compile(
    r"""^(?:
        implementation\s+notes? | technical\s+notes? | dev(?:eloper)?\s+notes? |
        notes? | out\s+of\s+scope | in\s+scope | scope |
        design(?:\s+notes?)? | designs? | mock-?ups? | wireframes? |
        qa(?:\s+notes?)? | test(?:ing)?\s+notes? | test\s+plan |
        open\s+questions? | questions? | assumptions? | risks? |
        references? | resources? | links? | attachments? |
        background | context | overview | summary | description |
        tasks? | sub-?tasks? | dependencies | definition\s+of\s+done | dod
    )$""",
    re.IGNORECASE | re.VERBOSE,
)

# Bullet line with the text on the same line: "* Banner appears..." (markdown).
# Requires at least one non-whitespace character after the marker so this
# doesn't swallow bare-bullet lines (which are handled separately).
_BULLET_RE = re.compile(r"^\s*(?:[-*+•·]|\d+[.)])\s+(\S.*)$")

# Bullet marker alone on its own line: "• " or "- " with no following text.
# This is what Jira's ADF → plain-text conversion produces: each ``listItem``
# emits its bullet on one line and the inner paragraph text on the next.
_BARE_BULLET_RE = re.compile(r"^\s*(?:[-*+•·]|\d+[.)])\s*$")


_URL_LINE_RE = re.compile(r"^https?://\S+$")


def _looks_like_section_heading(stripped: str) -> bool:
    """Heuristic: short non-bullet line that looks like the start of a new section.

    Jira's ADF parser strips markdown ``##`` markers, so by the time the
    description reaches this code, "Implementation Notes" is indistinguishable
    from any other paragraph. We use a soft heuristic: a line is treated as a
    section heading when it's short, has no terminal punctuation, and is not
    a URL — which catches "Implementation Notes", "Notes", "Out of Scope", etc.
    without false-positives on AC bullets.
    """
    if not stripped:
        return False
    if _URL_LINE_RE.match(stripped):
        return False
    if len(stripped) > 60:
        return False
    if stripped.endswith((".", "!", "?", ",", ";")):
        return False
    # Markdown/bold headings — exact patterns
    if re.match(r"^\#{1,6}\s+", stripped):
        return True
    if re.match(r"^\*\*[^*]+\*\*\s*:?\s*$", stripped):
        return True
    # Short prose-like line ending with colon (e.g. "Notes:") — likely a heading
    if stripped.endswith(":") and len(stripped.split()) <= 6:
        return True
    # Short title-case-ish line of 1-5 words, no trailing punctuation — likely a heading
    words = stripped.split()
    if 1 <= len(words) <= 5 and stripped[0].isupper():
        # Avoid false positives on short single bullets like "Login works"
        # by requiring at least 2 words OR the line being followed by content.
        # Simplest test: most "heading" lines lack a verb. We approximate by
        # checking that the first word starts uppercase and the line doesn't
        # start with common AC verbs.
        first = words[0].lower()
        if first not in {
            "the", "a", "an", "when", "if", "user", "users",
            "verify", "ensure", "show", "shows", "display",
            "click", "clicking", "add", "adds", "edit", "save",
            "do", "don't", "should", "must", "all", "every",
        }:
            return True
    return False


# ─── compound / multi-verb AC facet extraction ───────────────────────────────
#
# A single AC bullet often enumerates several DISTINCT actions that each need
# their own test case, e.g.:
#   "A calculation being created, updated, or deleted is captured"
#       → created / updated / deleted   (three distinct mutations)
#   "A calculation being shared or sent (email/PDF) is captured"
#       → shared / sent / email / PDF   (two actions × two output channels)
#
# When the generator collapses these into a subset of cases (only created+
# updated, only the email half), coverage looks complete at the bullet level
# while a real behaviour ships untested. ``extract_ac_action_facets`` pulls the
# discrete facets out of one AC so coverage can be checked PER ACTION, not just
# per bullet. It is deliberately conservative: it fires only on clear action
# enumerations and slash-separated parentheticals, and returns ``[]`` (meaning
# "treat as a single behaviour") when in doubt. A clarifying field list such as
# "(name, email, phone, state/county)" is NOT split — those are attributes of
# one action, not separate actions.

# An action-like token: a gerund (-ing) or past participle (-ed), long enough
# to not be a stopword like "and"/"red". Captured so we can pull the literal.
_ACTION_WORD_RE = re.compile(r"^[a-z]{2,}(?:ing|ed)$")

# A few high-frequency irregular action words that don't end in -ing/-ed but
# routinely appear in enumerations alongside regular ones ("shared or sent").
_IRREGULAR_ACTION_WORDS = {"sent", "sold", "set", "built", "kept", "drawn"}

# Base-form action verbs. The suffix test above cannot see "User can add, edit,
# or delete a contact" — the most common way an AC enumerates actions — so
# without this list that line was read as ONE behaviour, got one case, and the
# coverage check had nothing to hold it to. Each verb here is a distinct thing
# a user does, with its own steps; verbs that describe an outcome (display,
# show, load) are deliberately absent, because "loads and displays" is one
# behaviour.
_BASE_ACTION_VERBS = {
    "add", "create", "edit", "update", "modify", "change", "delete", "remove",
    "rename", "archive", "unarchive", "restore", "duplicate", "copy", "clone",
    "move", "share", "send", "resend", "download", "upload", "print", "export",
    "import", "open", "close", "reopen", "save", "submit", "approve", "reject",
    "decline", "accept", "cancel", "sign", "void", "assign", "unassign",
    "reassign", "invite", "enable", "disable", "activate", "deactivate",
    "lock", "unlock", "publish", "unpublish", "attach", "detach", "link",
    "unlink", "merge", "pin", "unpin", "favorite", "unfavorite", "sort",
    "filter", "search", "reorder", "grant", "revoke", "view", "preview",
    "email", "complete", "upgrade", "downgrade", "hide", "unhide",
}

# Auxiliary / linking words that match the -ing/-ed shape but are NOT actions.
# Without this filter "a calculation being created" would yield two "facets"
# (being, created) and be mis-flagged as a compound AC.
_ACTION_STOPWORDS = {
    "being", "having", "doing", "used", "based", "related", "regarding",
    "concerning", "including", "involving", "resulting", "containing",
    "existing", "remaining", "corresponding", "following", "preceding",
    "given",
    # "added" used to be here for "added going forward". Runs now need a
    # connector between members, so that phrase no longer forms one, and
    # "added, edited, or deleted" keeps its first action.
    # Outcome words: "is saved and displayed" states one action and what the
    # user sees after it, not two actions.
    "displayed", "displaying", "shown", "showing", "rendered", "rendering",
    "reflected", "persisted", "recorded", "logged", "captured", "stored",
    "retained", "preserved", "populated", "highlighted", "loaded", "loading",
    "returned", "received", "visible", "prefilled", "prepopulated",
}

# A run right after one of these is a control's label ("click Save and Close",
# "the Add and Remove buttons"), not an enumeration of actions.
_LABEL_LEADS = {"click", "clicks", "clicking", "tap", "taps", "tapping",
                "press", "presses", "pressing", "hit", "the", "a", "an"}
_LABEL_TAILS = {"button", "buttons", "btn", "link", "links", "icon", "icons",
                "option", "options", "menu", "tab", "tabs", "cta", "toggle"}

# Pairs that name one combined control or flow, not two actions.
_ONE_FLOW_PAIRS = {
    frozenset({"save", "close"}), frozenset({"save", "continue"}),
    frozenset({"save", "exit"}), frozenset({"sign", "send"}),
    frozenset({"save", "send"}),
}

_CONNECTORS = {"or", "and", "&", "and/or", "nor"}


def _base_verb(token: str) -> str | None:
    """The base action verb a token is a form of ("adds" → "add"), or None."""
    t = token.strip().strip(".,;:()").lower()
    if t in _BASE_ACTION_VERBS:
        return t
    for suffix in ("es", "s"):  # pushes → push, adds → add
        if t.endswith(suffix) and t[: -len(suffix)] in _BASE_ACTION_VERBS:
            return t[: -len(suffix)]
    return None


def _is_action_word(token: str) -> bool:
    t = token.strip().strip(".,;:()").lower()
    if t in _ACTION_STOPWORDS:
        return False
    return (
        bool(_ACTION_WORD_RE.match(t))
        or t in _IRREGULAR_ACTION_WORDS
        or _base_verb(t) is not None
    )


def _parenthetical_groups(text: str) -> list[list[str]]:
    """Slash-separated variants in each parenthetical, e.g. "(email/PDF)" →
    [["email", "PDF"]]. A comma-bearing parenthetical is a field clarification
    ("(name, email, phone, state/county)"), not an enumeration of distinct
    actions, so it is ignored.
    """
    out: list[list[str]] = []
    for inner in re.findall(r"\(([^)]*)\)", text):
        if "," in inner:
            continue
        if "/" not in inner:
            continue
        parts = [p.strip() for p in inner.split("/") if p.strip()]
        # Require every part to be a short single word — avoids splitting
        # phrases like "(per user / per account basis)".
        if len(parts) >= 2 and all(len(p.split()) == 1 and len(p) <= 12 for p in parts):
            out.append(parts)
    return out


def _tokens_outside_parens(text: str) -> list[str]:
    """Whitespace tokens with parentheticals removed and an all-action slash
    token ("add/edit/delete") expanded into a comma enumeration."""
    bare = re.sub(r"\([^)]*\)", " ", text)
    out: list[str] = []
    for tok in bare.split():
        if tok.lower().strip(".,;:") == "and/or":
            out.append("or")
            continue
        if "/" in tok:
            trail = "," if tok.endswith(",") else ""
            parts = [p for p in tok.strip(".,;:").split("/") if p]
            if len(parts) >= 2 and all(_is_action_word(p) for p in parts):
                out.extend(p + "," for p in parts[:-1])
                out.append(parts[-1] + trail)
                continue
        out.append(tok)
    return out


def _verb_form(token: str) -> str:
    """"base" (add, adds), "past" (added, sent), "ing" (adding) or "any".

    A real enumeration is parallel — "add, edit, or delete", "created, updated,
    or deleted". A run that mixes forms is usually adjectives ("open and closed
    transactions"), so mixing forms ends the run.
    """
    t = token.strip().strip(".,;:()").lower()
    if t in _IRREGULAR_ACTION_WORDS:
        return "any"
    if _base_verb(t) is not None:
        return "base"
    return "ing" if t.endswith("ing") else "past"


def _action_runs(text: str) -> list[list[str]]:
    """Runs of 2+ action words joined by connectors ("add, edit, or delete").

    Every member after the first must be preceded by a connector — a comma, a
    slash, "or"/"and". Two action words side by side are a phrase ("deleting
    archived files", "click Save"), not an enumeration.
    """
    tokens = _tokens_outside_parens(text)
    runs: list[list[str]] = []
    run: list[str] = []
    lead = ""            # the token before the run's first member
    joined = False       # a connector has been seen since the last member
    run_form = "any"
    prev = ""

    def _close(tail: str) -> None:
        members = [m.strip(".,;:()") for m in run]
        if len(members) < 2:
            return
        if lead.strip(".,;:()").lower() in _LABEL_LEADS:
            return
        if tail.strip(".,;:()").lower() in _LABEL_TAILS:
            return
        bases = {(_base_verb(m) or m.lower()) for m in members}
        if len(members) == 2 and frozenset(bases) in _ONE_FLOW_PAIRS:
            return
        runs.append(members)

    for tok in tokens:
        bare = tok.strip(".,;:()").lower()
        if _is_action_word(tok):
            form = _verb_form(tok)
            if run and joined and (form == "any" or run_form in ("any", form)):
                run.append(tok)
                if run_form == "any":
                    run_form = form
            else:
                _close(tok)
                run, lead, run_form = [tok], prev, form
            joined = tok.endswith(",")
        elif bare in _CONNECTORS and run:
            joined = True
        elif bare == "" and run:
            pass
        else:
            _close(tok)
            run, joined = [], False
        prev = tok
    _close("")
    return runs


def extract_ac_action_groups(ac_text: str) -> list[list[str]]:
    """The enumerations in one AC bullet, as groups that each need one case
    per member.

    All action-verb enumerations form ONE group ("add or remove agents and
    grant or revoke admin" is four distinct actions). Each slash parenthetical
    is its own group: "shared or sent (email/PDF)" needs a case per action and
    a case per channel, but the email case may also be the "sent" case — the
    channel is a variant of an action, not a fifth action.

    Returns ``[]`` when the AC describes a single behaviour.
    """
    if not ac_text:
        return []
    seen: set[str] = set()

    def _dedupe(items) -> list[str]:
        out = []
        for raw in items:
            cleaned = raw.strip().strip(".,;:()").strip()
            if cleaned and cleaned.lower() not in seen:
                seen.add(cleaned.lower())
                out.append(cleaned)
        return out

    groups: list[list[str]] = []
    actions = _dedupe(m for run in _action_runs(ac_text) for m in run)
    if actions:
        groups.append(actions)
    for parts in _parenthetical_groups(ac_text):
        variants = _dedupe(parts)
        if variants:
            groups.append(variants)
    # Runs and parentheticals are 2+ members by construction; dedupe can only
    # shrink a group that repeats a word another group already took.
    return [g for g in groups if len(g) >= 2]


def extract_ac_action_facets(ac_text: str) -> list[str]:
    """Return the distinct action facets enumerated in one AC bullet.

    Returns ``[]`` when the AC describes a single behaviour (the common case).
    A non-empty result means the AC enumerates multiple actions that each need
    their own test case / assertion. Order-preserving and de-duplicated; the
    original surface form of each facet is kept (for display in the prompt).
    """
    facets = [f for g in extract_ac_action_groups(ac_text) for f in g]
    return facets if len(facets) >= 2 else []


def _next_nonblank_is_bullet(lines: list[str], start: int) -> bool:
    """True if the first non-blank line at/after ``start`` is a bullet.

    Used to decide whether a non-bullet line inside the AC block is a grouping
    sub-label (e.g. "Agent mobile app") that organizes the AC bullets into
    categories — those are followed by more bullets and must NOT terminate the
    block — versus the start of a genuinely different section.
    """
    j = start
    while j < len(lines) and not lines[j].strip():
        j += 1
    if j >= len(lines):
        return False
    line = lines[j]
    return bool(_BULLET_RE.match(line) or _BARE_BULLET_RE.match(line.strip()))


def _bullet_follows_within(lines: list[str], start: int, max_text_lines: int = 4) -> bool:
    """True if another bullet appears within a few text lines of ``start``.

    Inside an AC block, a non-bullet line is usually one of: a lead-in ("When
    I click Save ... I see…"), a grouping sub-label ("Forms user email"), or
    the second line of a multi-line bullet (a signature block, a second
    paragraph of email copy). All three are followed shortly by more bullets
    and must not end the block. SK-2627 lost every AC to the first of these;
    its signature bullet would have cut the rest off at the second.
    """
    seen = 0
    for j in range(start, len(lines)):
        line = lines[j]
        stripped = line.strip()
        if not stripped:
            continue
        if _BULLET_RE.match(line) or _BARE_BULLET_RE.match(stripped):
            return True
        bare = re.sub(r"^\#{1,6}\s+", "", stripped)
        bare = re.sub(r"^\*\*\s*", "", bare)
        bare = re.sub(r"\s*\*\*\s*:?\s*$", "", bare).strip().rstrip(":").strip()
        if _TERMINAL_AC_SECTION_RE.match(bare) or _STALE_AC_RE.search(stripped):
            return False
        seen += 1
        if seen > max_text_lines:
            return False
    return False


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def extract_acceptance_criteria(description: str | None) -> list[str]:
    """Pull the AC bullets out of a Jira description.

    Looks for the first ``Acceptance Criteria`` / ``AC`` heading and returns
    each bulleted or numbered item beneath it. Stops at the next section
    heading (markdown ``##``, bolded line, or short prose-like header — see
    ``_looks_like_section_heading``). Free-form paragraphs are ignored: real
    Jira ACs are virtually always bullets, and "no ACs found" is a far safer
    failure mode than capturing Figma URLs and "Implementation Notes" as ACs.

    Headings under ``OG AC`` / ``Old AC`` / ``Previous AC`` / etc. are skipped
    to match the existing SYSTEM_PROMPT rule about superseded requirements.

    A nested bullet is returned with its immediate parent in front of it,
    ``"Primary button “Check It Out” → Clicking this will ..."``. A sub-bullet
    usually qualifies its parent ("this", "it"), and once it is a standalone
    AC string nothing says which control it describes.
    """
    if not description:
        return []

    lines = description.splitlines()
    i = 0
    in_ac_block = False
    bullets: list[str] = []
    # (marker indent, bullet text) of the open ancestors of the next bullet.
    parents: list[tuple[int, str]] = []

    def _add_bullet(marker_line: str, text: str) -> None:
        depth = _indent(marker_line)
        while parents and parents[-1][0] >= depth:
            parents.pop()
        bullets.append(f"{parents[-1][1]} → {text}" if parents else text)
        parents.append((depth, text))

    while i < len(lines):
        raw = lines[i]
        stripped = raw.strip()

        # Strip markdown bold + heading markers, then check against AC heading.
        bare = re.sub(r"^\#{1,6}\s+", "", stripped)
        bare = re.sub(r"^\*\*\s*", "", bare)
        bare = re.sub(r"\s*\*\*\s*:?\s*$", "", bare).strip().rstrip(":").strip()

        if not in_ac_block:
            # Skip stale AC sections entirely — advance until we either hit
            # a clear section heading or the current AC heading.
            if _STALE_AC_RE.search(stripped):
                i += 1
                while i < len(lines):
                    nxt = lines[i].strip()
                    nxt_bare = re.sub(r"^\#{1,6}\s+", "", nxt)
                    nxt_bare = re.sub(r"^\*\*\s*", "", nxt_bare)
                    nxt_bare = re.sub(r"\s*\*\*\s*:?\s*$", "", nxt_bare).strip().rstrip(":").strip()
                    if _AC_HEADING_RE.match(nxt_bare) and not _STALE_AC_RE.search(nxt):
                        break
                    if _looks_like_section_heading(nxt) and not _STALE_AC_RE.search(nxt):
                        # A real section start outside an AC — stop skipping here
                        # so the outer loop can re-evaluate it.
                        break
                    i += 1
                continue
            if _AC_HEADING_RE.match(bare):
                in_ac_block = True
                i += 1
                continue
            i += 1
            continue

        # Inside AC block.
        if _STALE_AC_RE.search(stripped):
            break

        # Same-line bullet: "* Banner appears on buyer files".
        bullet_match = _BULLET_RE.match(raw)
        if bullet_match:
            text = bullet_match.group(1).strip()
            if text:
                _add_bullet(raw, text)
            i += 1
            continue

        # Bare bullet marker on its own line: "• " followed by the text on
        # the next non-empty line. This is the shape Jira's ADF → plain text
        # converter produces (one listItem = one "• " line + paragraph below).
        # Bullet content wins over the section-heading heuristic: a short
        # title-case bullet like "Banner appears..." would otherwise be
        # misclassified and abort the AC block.
        if _BARE_BULLET_RE.match(stripped):
            j = i + 1
            while j < len(lines) and not lines[j].strip():
                j += 1
            if j < len(lines):
                next_line = lines[j].strip()
                # If the next non-empty line is another bullet (the listItem
                # was empty) or a URL (smartlink), skip this bullet entirely.
                if (
                    not _BARE_BULLET_RE.match(next_line)
                    and not _BULLET_RE.match(lines[j])
                    and not _URL_LINE_RE.match(next_line)
                ):
                    _add_bullet(raw, next_line)
                    i = j + 1
                    continue
            i += 1
            continue

        # Empty line — keep going, the bullet list might continue after it.
        if not stripped:
            i += 1
            continue

        # Bare URL line — just noise (smartlinks, Figma proto links). Skip.
        if _URL_LINE_RE.match(stripped):
            i += 1
            continue

        # Non-bullet, non-empty, non-URL line. This is one of two things:
        #
        #   (a) A grouping sub-label that organizes the AC bullets into
        #       categories — e.g. "Agent mobile app", "Title rep web app",
        #       "Admin dashboard", "General". Larger Jira stories routinely
        #       group their ACs this way, and the labels sit *between* the AC
        #       heading and the bullets they introduce. These must NOT end the
        #       block — doing so drops every AC after the first label (the
        #       SK-2290 failure: extraction returned 0 ACs, disabling the
        #       entire coverage safety net).
        #
        #   (b) The start of a genuinely different section ("Implementation
        #       Notes", "Out of Scope") — this DOES end the AC block.
        #
        # Distinguish them: a grouping sub-label is a short heading-like line
        # that is immediately followed by more bullets and is not one of the
        # well-known post-AC section names. Anything else stops the block —
        # free-form prose mid-AC-block is uncommon enough that "stop early" is
        # safer than "capture noise".
        #
        #   (c) A prose lead-in ("When I click Save ... I see…") or a second
        #       line of a multi-line bullet. Both are followed by more bullets
        #       within a few lines; treating them as the end of the block cost
        #       SK-2627 every AC it had.
        if not _TERMINAL_AC_SECTION_RE.match(bare) and _bullet_follows_within(
            lines, i + 1
        ):
            i += 1
            continue
        break

    # De-duplicate while preserving order; drop ultra-short entries.
    seen: set[str] = set()
    deduped: list[str] = []
    for b in bullets:
        key = b.lower()
        if len(b) < 3 or key in seen:
            continue
        seen.add(key)
        deduped.append(b)
    return deduped



# ─── destination ACs ─────────────────────────────────────────────────────────
#
# An AC that says where using a control takes the user is a claim about the
# DESTINATION, and only a case that follows the control and checks where it
# landed can satisfy it. SK-2627's "Clicking this will open up a new tab ...
# and land them directly inside the Forms file" was signed off by signing in
# as the recipient and opening the file — proof of access, not of where the
# button goes. Both buttons linked to the bare app root.
#
# Detection is phrase-based and deliberately narrow: a subject-less "opens"
# ("opens the share modal") is left alone unless it names a tab, window,
# page, screen or flow, because nearly every interaction "opens" something.

_WHO = r"(?:them|him|her|you|the\s+user|users?|the\s+recipient|recipients?|the\s+agent|agents?)"
_WHERE = r"(?:directly\s+)?(?:in|on|inside|into|at|to|onto|back\s+to)\s+\S.*"

_DESTINATION_RES = (
    # "land them directly inside the Forms file", "lands on the checklist"
    re.compile(rf"\b(?:lands?|landing|landed)\s+(?:{_WHO}\s+)?({_WHERE})", re.IGNORECASE),
    # "takes them to the billing page", "brings the user back to ..."
    re.compile(
        rf"\b(?:takes?|taking|took|brings?|bringing|sends?|sending|routes?|routing|directs?|directing)\s+{_WHO}\s+({_WHERE})",
        re.IGNORECASE,
    ),
    # "redirects to /dashboard", "navigates to the summary screen"
    re.compile(
        rf"\b(?:redirect(?:s|ed|ing)?|navigat(?:es?|ed|ing))\s+(?:{_WHO}\s+)?((?:directly\s+)?(?:to|into|back\s+to)\s+\S.*)",
        re.IGNORECASE,
    ),
    # "opens the file in a new tab", "opens the pricing page"
    re.compile(
        r"\bopens?\s+(?:up\s+)?((?:the|a|an|their)\s+.*?\b(?:in\s+a\s+new\s+(?:tab|window)|page|screen|view|flow|url)\b.*)",
        re.IGNORECASE,
    ),
)


def extract_ac_destination(ac_text: str) -> str | None:
    """The place an AC says a control takes the user, or None.

    Returns the destination phrase as written ("directly inside the Forms
    file"), for use as the assertion a covering case must make.
    """
    if not ac_text:
        return None
    # A parent-qualified AC ("Primary button → Clicking this will ...") is
    # judged on its own clause; the parent is context, not the claim.
    clause = ac_text.rsplit(" → ", 1)[-1]
    for pattern in _DESTINATION_RES:
        m = pattern.search(clause)
        if m:
            return m.group(1).strip().rstrip(".;,")
    return None
