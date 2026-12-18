"""Test results to the team channel (goal N3).

The team agreed (Nov 3) that results go to the team channel *after* the Jira
post, never instead of it. So one short Slack message is built per sign-off,
and only once that sign-off's Jira post has succeeded:

* UAT review Approve & post (``uat_review._post`` reached ``posted``);
* Pass to UAT / Fail back from the ticket page (the pass or fail comment was
  posted);
* the pass-ticket script (the QA note was posted and the move verified).

Drafts, holds and failed Jira posts never get one.

What happens to it is ``RESULTS_SLACK_MODE``:

* ``off``: nothing is built or stored;
* ``draft`` (default): it is stored and shown on the ticket page, with Copy
  message and Mark posted by hand. Nothing reaches Slack;
* ``post``: it is also posted once to ``RESULTS_SLACK_CHANNEL``. A failed post
  is said on the card, keeps the draft, and is never retried by itself.
  Posting goes by ``RESULTS_SLACK_BOT_TOKEN`` (``chat.postMessage``) when a
  token is set, else by ``RESULTS_SLACK_WEBHOOK_URL`` (an incoming webhook or
  a Workflow Builder trigger), else fails. A webhook is a secret: it is never
  logged, shown or put in an error.

One message per ticket per sign-off: each sign-off has a stable id (the UAT
run, or the Jira comment the sign-off wrote), stored as the document id, so a
retried or resumed sign-off finds its entry and posts nothing new. A later
sign-off of a ticket that already has a message in the channel is an update,
threaded under the first message when its ts is known (the token poster
records it). A webhook gives no ts and cannot thread, so there the update is a
standalone message with ``Update: `` in front. Posting takes a per-ticket
lease (``ticket_lease_repository``, as the watcher does), so two sign-offs at
once cannot both post a full block. It never DMs anyone: a channel id that is
not a channel is refused.

``render`` is the one producer of the text. The ticket page shows a posted
message as it was posted, and an unposted one in the plain form, since that is
what Copy message pastes into Slack.

The format (Ram, Dec 14, after Kyle asked for cleaner posts)::

    ✅ *<ticket|SK-2321>* · <full ticket title>
    Passed → Ready for UAT · <comment|QA notes>

A sign-off past the deploy check ("Proceed anyway") adds ``Deploy not yet
confirmed`` before QA notes. A fail back reads ``❌ ...``, ``Failed → In
Progress``, adds ``Bug <SK-x>`` (or ``Bugs <SK-x>, <SK-y>``) when bugs were
filed, and one italic reason line under it. QA notes links the Jira comment,
or the ticket when there is no comment. No counts, testers or video line: the
Jira comment has those, and the stored facts keep them.

Slack link syntax only renders through ``chat.postMessage``. A Workflow
Builder webhook shows it literally (``<https://...|SK-3401>``, Dec 12), and so
does Slack's composer when a draft is copied by hand, so every other route
gets the plain form: ``✅ SK-2321 · <title>`` and ``QA notes: <bare url>`` at
the end of the second line, no bold or italics.
``tests/test_results_slack.py`` holds golden strings for each shape: change
them only with Ram's go.

What the text never does (the SK-3325 / SK-3381 drafts, Dec 10): name a person
or carry an email address into the channel.
"""

from __future__ import annotations

import json
import logging
import re
import time
import uuid
from typing import Any, Protocol

from fastapi import HTTPException
from pymongo.errors import DuplicateKeyError

from ..config import settings
from ..db.base import utcnow

logger = logging.getLogger(__name__)

COLLECTION = "results_slack"
CLAIMS = "results_slack_claims"
CLAIM_LEASE_SECONDS = 120

SOURCES = ("uat_review", "workflow", "pass_ticket")
# Entry states. ``superseded``: a newer sign-off of the same ticket replaced
# this draft before anyone posted it.
OPEN_STATES = ("draft", "post_failed")
POSTED_STATES = ("posted", "posted_by_hand")

PASS, FAIL = "✅", "❌"
# outcome -> (mark, "Passed → <status>"). Every outcome the sign-off routes
# produce maps onto Ram's two wordings, except the two that would be false
# under them: the UI's and UAT review's "Fail back to To Do" (the ticket goes
# to To Do, not In Progress) and a UAT approve with no move.
OUTCOMES = {
    "passed_uat": (PASS, "Passed → Ready for UAT"),
    "passed_release": (PASS, "Passed → Ready for Release"),
    "passed_done": (PASS, "Passed → Done"),
    # Only stored entries older than pass-ticket's per-target outcomes;
    # ``message_for`` resolves them from the sign-off id first.
    "passed": (PASS, "Passed"),
    "failed_in_progress": (FAIL, "Failed → In Progress"),
    # pass-ticket's --target progress.
    "failed": (FAIL, "Failed → In Progress"),
    "failed_todo": (FAIL, "Failed → To Do"),
    "needs_info": ("⏳", "Results posted → stays in testing"),
}
FAIL_OUTCOMES = ("failed_in_progress", "failed", "failed_todo")
ACTION_OUTCOMES = {
    "pass-to-uat": "passed_uat",
    "fail-to-in-progress": "failed_in_progress",
    "fail-to-todo": "failed_todo",
}

# Slack channel ids: C… public, G… private. D… (DM), U…/W… (a person) are
# refused: this feature never messages a person.
_CHANNEL_ID = re.compile(r"^[CG][A-Z0-9]{6,}$")
# Any email address. The message goes to a team channel: no line may carry
# one (SK-3325's deploy line printed the signer's), so ``render`` scrubs the
# finished text as a last guard.
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
FAIL_REASON_MAX = 220  # 1-2 Slack lines; a normal sentence keeps its ending (SK-3414)
DEPLOY_UNCONFIRMED = "Deploy not yet confirmed"
# Where the verdicts came from, as the stored facts say it, in this order.
TESTED_KINDS = ("Swarm", "local runner", "hand-tested")


def mode() -> str:
    m = (settings.results_slack_mode or "").strip().lower()
    return m if m in ("off", "draft", "post") else "draft"


def channel_label() -> str:
    name = (settings.results_slack_channel_name or "").strip().lstrip("#")
    return f"#{name}" if name else "the team channel"


def channel_ok(channel: str | None) -> bool:
    return bool(channel and _CHANNEL_ID.match(channel))


# ---------------------------------------------------------------------------
# Rendering (pure)
# ---------------------------------------------------------------------------


def _esc(text: Any) -> str:
    """Slack mrkdwn escaping for free text."""
    return str(text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _plain(text: Any) -> str:
    """Free text for a plain post (a webhook, or a draft copied by hand).
    Slack's entities would show literally there, so nothing is escaped; angle
    brackets become look-alikes so a classic webhook cannot read them as a
    link or a mention."""
    return str(text or "").replace("<", "‹").replace(">", "›")


def _link(url: str | None, label: str) -> str:
    if not url:
        return _esc(label)
    safe = str(url).replace(">", "%3E").replace("|", "%7C").replace(" ", "%20")
    return f"<{safe}|{_esc(label).replace('|', '¦')}>"


def jira_browse(key: str) -> str:
    return f"{settings.jira_url}/browse/{key}"


def comment_url(key: str, comment_id: Any) -> str | None:
    if not comment_id:
        return None
    return f"{jira_browse(key)}?focusedCommentId={comment_id}"


def counts_recorded(c: dict | None) -> bool:
    """Whether the bot holds any case verdict for this sign-off. A plan whose
    cases are all "not run" has none."""
    c = c or {}
    return bool(c.get("passed") or c.get("failed") or c.get("skipped"))


def _is_hand(t: str) -> bool:
    return str(t).lower().startswith("hand-tested")


def _cut(text: str, limit: int) -> str:
    """``text`` at most ``limit`` characters, cut at a word with "…"."""
    if len(text) <= limit:
        return text
    cut = text[:limit - 1]
    if " " in cut[limit // 2:]:
        cut = cut[:cut.rfind(" ")]
    return cut.rstrip(" ,;:-—–") + "…"


def full_title(title: Any) -> str:
    """The ticket title on one line, whole (Ram, Dec 14: never cut)."""
    return re.sub(r"\s+", " ", str(title or "")).strip()


# Lines of a fail note that are not the issue: the verdict header and the
# labelled fields around it.
_NOT_REASON = re.compile(
    r"^(?:qa failed\b|failed\b.*\bback\b|build(?:/env)?\s*:|env(?:ironment)?\s*:|steps?\s*:|"
    r"expected\s*:|repro(?: rate)?\s*:|passed\s*:|evidence\s*:|related\s*:|not covered\s*:|"
    r"attachments?\s*:|\d+\.\s)", re.I)
_REASON_LABEL = re.compile(
    r"^(?:(?:issue|reason|problem|bug|actual|summary|what failed|failure|failed)\s*:"
    # "Failed — <what broke>", but not the "Failed — back to In Progress" header.
    r"|failed\s*[—–-]+(?!\s*back\b))\s*(.+)$", re.I)
# Internal run metadata, never the issue (SK-3480, Dec 18: the post read
# "Result: 6 passed, 1 failed, 19 not run (run 267)."): a results / build /
# commit / run / evidence field, a "(run N)" id, a "Passed (6):" / "Not run
# (19):" tally, or a line of bare counts.
_METADATA = re.compile(
    r"^(?:results?|build|commit|run|evidence|counts?|(?:passed|not run|skipped)\s*(?:\(\d+\))?)\s*:", re.I)
_RUN_ID = re.compile(r"\(\s*run\s+#?\d+\s*\)", re.I)
_COUNT = re.compile(r"\d+\s*(?:passed|failed|not run|skipped|blocked|of\s+\d+|cases?|total)\b|\band\b", re.I)
# A checklist case id in front of the issue ("regression_checklist:3
# (reproduced 2 of 2): ..."): the channel gets the issue, not the id.
_CASE_PREFIX = re.compile(r"^[\w-]+:\d+(?:\s*\([^)]*\))?\s*:\s*(.+)$")
# The reason line when a fail note has nothing plain to say (never counts).
NEUTRAL_REASON = "See QA notes on the ticket"


def _is_metadata(line: str) -> bool:
    if _METADATA.match(line) or _RUN_ID.search(line):
        return True
    return len(re.findall(r"[A-Za-z]", _COUNT.sub("", line))) < 3


def one_line_reason(text: Any, limit: int = FAIL_REASON_MAX) -> str | None:
    """The fail back's one line, from the fail text a sign-off stored: an
    ``Issue:`` / ``Reason:`` / ``Failure:`` / ``Failed:`` line when there is
    one, else the first line that is not the verdict header, a labelled field
    or run metadata (counts, run ids, build, commit, evidence); its first
    sentence, a leading case id dropped, emails removed, cut at a word to
    ``limit``. None when nothing usable is left (callers that must print a
    line use ``NEUTRAL_REASON``, never the counts)."""
    lines = []
    for raw in str(text or "").splitlines():
        line = re.sub(r"^[\s#>*_\-•]+", "", raw).replace("**", "").replace("__", "")
        line = re.sub(r"^[^\w(\"'“]+", "", line).strip()  # leading emoji / marks
        if line:
            lines.append(line)
    pick = None
    for line in lines:
        m = _REASON_LABEL.match(line)
        if m and not _is_metadata(m.group(1)):
            pick = m.group(1)
            break
    if pick is None:
        # A labelled line left over carried only metadata ("Reason: Result: ...").
        pick = next((l for l in lines if not (_NOT_REASON.match(l) or _REASON_LABEL.match(l)
                                              or _is_metadata(l))), None)
    if not pick:
        return None
    m = _CASE_PREFIX.match(pick.strip())
    if m:
        pick = m.group(1)
    pick = re.split(r"(?<=[.!?])\s+(?=[A-Z0-9\"“(])", pick.strip())[0]
    pick = re.sub(r"\s+", " ", _EMAIL.sub("", pick)).strip(" :;,-—")
    if len(re.findall(r"[A-Za-z]", pick)) < 3:
        return None
    return _cut(pick, limit)


def flat_reason(text: Any, limit: int = FAIL_REASON_MAX) -> str | None:
    """A reason someone gave (``--reason``) or ``one_line_reason`` found, as
    one line: whitespace collapsed, emails removed, cut at a word. Never
    re-parsed, so a given reason is printed as given."""
    out = re.sub(r"\s+", " ", _EMAIL.sub("", str(text or ""))).strip(" :;,-—")
    return _cut(out, limit) if out else None


def scrub_emails(text: str) -> str:
    return _EMAIL.sub("(email removed)", text)


def render(f: dict, *, update: bool = False, rich: bool = True) -> str:
    """The Slack message for one sign-off (see the module docstring).

    ``rich``: Slack link syntax, bold key and italic reason, for
    ``chat.postMessage``. Otherwise the plain form, which reads the same in a
    Workflow Builder post and when pasted by hand.
    ``update``: a later sign-off of a ticket already in the channel that is
    *not* threaded under it, so it says ``Update: `` in front. A threaded
    reply needs no prefix: the thread says what it is about."""
    key = f["ticket_key"]
    outcome = f.get("outcome")
    mark, words = OUTCOMES.get(outcome, ("❔", str(outcome or "Signed off")))
    text = _esc if rich else _plain
    title = full_title(f.get("title"))
    head = f"{mark} *{_link(jira_browse(key), key)}*" if rich else f"{mark} {key}"
    if title:
        head += f" · {text(title)}"
    if update:
        head = "Update: " + head
    status = [text(words)]
    if str(f.get("deploy_note") or "").strip():
        status.append(DEPLOY_UNCONFIRMED)
    bugs = sorted({str(b) for b in f.get("bugs") or [] if b})
    if bugs:
        keys = [_link(jira_browse(b), b) if rich else _plain(b) for b in bugs]
        status.append(("Bug " if len(bugs) == 1 else "Bugs ") + ", ".join(keys))
    notes = f.get("comment_url") or jira_browse(key)
    status.append(_link(notes, "QA notes") if rich else f"QA notes: {notes}")
    lines = [head, " · ".join(status)]
    if outcome in FAIL_OUTCOMES:
        reason = flat_reason(f.get("reason"))
        if reason:
            # An underscore inside (user_id) would end the italics early.
            italic = rich and "_" not in reason
            lines.append(f"_{_esc(reason)}_" if italic else (_esc(reason) if rich else _plain(reason)))
    return scrub_emails("\n".join(lines))


# ---------------------------------------------------------------------------
# Facts: what each sign-off knows, read without writing anything
# ---------------------------------------------------------------------------


def person_name(value: Any) -> str | None:
    """A display name fit for the channel, or None. An email is not a name."""
    name = re.sub(r"\s+", " ", str(value or "")).strip()
    if not name or "@" in name:
        return None
    return name[:80]


def _tester_of(result, signer: str | None = None) -> tuple[str | None, bool]:
    """``(label, is_person)`` for one verdict."""
    from .uat_runs import is_swarm

    actor = (getattr(result, "actor", None) or {})
    kind = actor.get("kind")
    source = (getattr(result, "source", None) or "").lower()
    if kind == "agent":
        if is_swarm(result):
            return "Swarm", False
        if source == "router":
            return None, False
        return "local runner", False
    if kind == "human":
        # A person's mark is recorded as QA_ACTOR_EMAIL's user, the person
        # signing off; their name comes from the signer when the row has none.
        return person_name(actor.get("name")) or signer or "by hand", True
    if kind == "legacy_unknown":
        return "earlier checklist marks", False
    return None, False


def testers_for(results, attestation: dict | None, signer: str | None = None) -> list[str]:
    """Who produced the verdicts (passes and fails): Swarm and the local
    runner first, then people by name. With N2's hand-testing flag the people
    become one "Hand-tested by <name>". With no verdict from anyone, the
    person who signed off (``signer``, a display name) tested it."""
    signer = person_name(signer)
    seen, people = [], set()
    for r in results:
        if getattr(r, "status", None) not in ("passed", "failed"):
            continue
        t, is_person = _tester_of(r, signer)
        if t and t not in seen:
            seen.append(t)
        if t and is_person:
            people.add(t)
    if attestation:
        seen = [t for t in seen if t not in people]
        by = person_name(attestation.get("by")) or signer
        seen.append(f"Hand-tested by {by}" if by else "Hand-tested")
    elif not seen and signer:
        seen.append(signer)
    order = {"Swarm": 0, "local runner": 1}
    return sorted(seen, key=lambda t: 3 if _is_hand(t) else order.get(t, 2))


def tested_kinds(results, attestation: dict | None) -> list[str]:
    """Where the verdicts (passes and fails) came from, as the Tested by line
    says it: Swarm, the local runner, a person's marks or N2's hand-testing
    flag (hand-tested). Old checklist marks with no actor, a router's line and
    the signer's name say nothing about who tested and add nothing."""
    from .uat_runs import is_swarm

    out = set()
    for r in results:
        if getattr(r, "status", None) not in ("passed", "failed"):
            continue
        actor = getattr(r, "actor", None) or {}
        source = (getattr(r, "source", None) or "").lower()
        if actor.get("kind") == "agent":
            if is_swarm(r):
                out.add("Swarm")
            elif source != "router":
                out.add("local runner")
        elif actor.get("kind") == "human":
            out.add("hand-tested")
    if attestation:
        out.add("hand-tested")
    return [k for k in TESTED_KINDS if k in out]


# Display names looked up in Jira by email, per process. Only a name found is
# kept: a failed lookup is tried again next time, never stored as "no name".
_display_names: dict[str, str] = {}


async def _jira_display_name(email: str) -> str | None:
    from ..jira_client import JiraClient

    _account, name = await JiraClient().find_user(email)
    return name


async def signer_name(db) -> str | None:
    """The display name of the person signing off: ``QA_ACTOR_EMAIL``'s user
    (the one person this app records as human), else that email's Jira
    display name. Never the email itself; None when no name can be found."""
    from ..repositories import case_result_repository

    try:
        actor = await case_result_repository.human_actor(db)
    except Exception:  # noqa: BLE001 — fall through to Jira
        actor = {}
    name = person_name(actor.get("name"))
    if name:
        return name
    email = (settings.qa_actor_email or "").strip().lower()
    if not email:
        return None
    if email in _display_names:
        return _display_names[email]
    try:
        name = person_name(await _jira_display_name(email))
    except Exception as exc:  # noqa: BLE001 — said as "not recorded", not fatal
        logger.warning("results message: signer's display name not read from Jira (%s)",
                       type(exc).__name__)
        return None
    if name:
        _display_names[email] = name
    return name


def video_from_published(published: dict | None) -> dict | None:
    p = published or {}
    if p.get("link"):
        return {"url": p["link"]}
    if p.get("attachment_id"):
        return {"attached": True}
    return None


async def _jira_summary(key: str) -> str | None:
    from ..jira_client import JiraClient

    return await JiraClient().get_issue_summary(key)


async def ticket_title(db, key: str) -> str | None:
    """The ticket's title: the bot's ticket row, else (a row stored without
    one, or none: SK-3480's fail post, Dec 18) a read-only Jira read of its
    summary. None only when neither has it; the key alone still reads."""
    try:
        row = await db["jira_tickets"].find_one({"ticket_key": key.upper()}, {"title": 1})
    except Exception:  # noqa: BLE001 — Jira may still have it
        row = None
    title = full_title((row or {}).get("title"))
    if title:
        return title
    try:
        return full_title(await _jira_summary(key.upper())) or None
    except Exception as exc:  # noqa: BLE001 — a post without the title, not no post
        logger.warning("results message: %s title not read from Jira (%s)", key.upper(), type(exc).__name__)
        return None


def uat_outcome(next_step: str | None) -> str:
    return ACTION_OUTCOMES.get(next_step or "", "needs_info")


async def facts_from_uat_run(db, run) -> dict:
    """An approved, posted UAT run as the message needs it. Reads only: it
    uses ``run_view`` (no bug-draft sync, no Jira) and the filed bug drafts."""
    from . import uat_bug_drafts
    from .uat_runs import latest_by_case, run_view
    from ..repositories import uat_run_repository

    view = await run_view(db, run)
    latest = latest_by_case(await uat_run_repository.results_for_run(db, run.id))
    skipped = {c["id"] for c in view["cases"] if c.get("skipped")}
    review = run.review or {}
    tracker = run.tracker or {}
    override = (review.get("deploy_check") or {}).get("override")
    deploy_note = None
    if override:
        deploy_note = deploy_line(review.get("deploy_check") or {}, override)
    bugs = []
    try:
        async for d in db[uat_bug_drafts.COLLECTION].find(
                {"run_id": run.id, "state": "filed"}, {"jira_key": 1}):
            if d.get("jira_key") and d["jira_key"] not in bugs:
                bugs.append(d["jira_key"])
    except Exception:  # noqa: BLE001 — a bug list we could not read is left out
        logger.warning("results message for run %s: filed bugs not read", run.id)
    key = run.ticket_key.upper()
    signer = await signer_name(db)
    outcome = uat_outcome(review.get("next_step"))
    verdicts = [*(r for cid, r in latest.items() if cid not in skipped),
                *(_SkipResult(c["skipped"]) for c in view["cases"] if c.get("skipped"))]
    return {
        "ticket_key": key,
        "title": await ticket_title(db, key),
        "source": "uat_review",
        "signoff_id": f"uat_run:{run.id}",
        "outcome": outcome,
        "reason": uat_fail_reason(review, latest) if outcome in FAIL_OUTCOMES else None,
        "counts": view["counts"],
        "testers": testers_for(verdicts, review.get("human_tested"), signer),
        "tested_by": tested_kinds(verdicts, review.get("human_tested")),
        "signed_by": signer,
        "counts_source": "bot",
        "comment_url": comment_url(key, tracker.get("comment_id")),
        "video": video_from_published(tracker.get("video")),
        "bugs": sorted(bugs),
        "deploy_note": deploy_note,
        "run_id": run.id,
        "plan_id": run.plan_id,
    }


def uat_fail_reason(review: dict, latest: dict) -> str | None:
    """A UAT fail back's one line: the reviewer's notes, else the first
    failed case and what its first check said."""
    reason = one_line_reason(review.get("notes"))
    if reason:
        return reason
    for cid, r in latest.items():
        if getattr(r, "status", None) != "failed":
            continue
        said = next((e.get("text") for e in (getattr(r, "evidence", None) or [])
                     if isinstance(e, dict) and e.get("text")), None)
        name = getattr(r, "case_title", None) or f"Case {cid}"
        return one_line_reason(f"{name} failed: {said}" if said else f"{name} failed")
    return None


def deploy_line(check: dict, override: dict) -> str:
    """The line the Jira comment carries for a sign-off past the deploy check
    ("Proceed anyway"), plus the reason when one was given."""
    from .. import deploy_check

    line = deploy_check.comment_line(check, override) or (
        "Deploy check: the deploy was not confirmed. Signed off with \"Proceed anyway\".")
    if (override or {}).get("reason"):
        line += f" Reason: {override['reason']}"
    return line


async def checklist_counts(db, key: str) -> tuple[dict, list, int | None]:
    """``(counts, effective results, plan_id)`` from the ticket's live plan
    checklist: what the Pass to UAT / Fail back buttons and the pass-ticket
    script sign off on. No live plan: all zeros.

    The plan is ``live_plan.resolve_live_plan``'s counted one, so a group
    member with no plan of its own counts the group plan's marks (SK-3417's
    sign-off counted zeros while the group plan carried its results)."""
    from . import progress_key as pk
    from .live_plan import resolve_live_plan
    from ..repositories import test_plan_progress_repository

    found = await resolve_live_plan(db, key)
    if found is None:
        return {"passed": 0, "failed": 0, "not_run": 0, "skipped": 0}, [], None
    run_row, plan = found.run, found.plan
    progress_key = pk.build_progress_key(list(run_row.ticket_keys or []), plan.body)
    states = await test_plan_progress_repository.states_for_key(db, progress_key=progress_key)
    out = {"passed": 0, "failed": 0, "not_run": 0, "skipped": 0}
    effective = []
    for c in pk.cases_by_id(plan.body):
        s = states.get(c["id"])
        e = s.effective if s is not None else None
        if e == "legacy":
            out["passed"] += 1
            effective.append(_Legacy())
        elif e is not None and getattr(e, "status", None) in ("passed", "failed"):
            out[e.status] += 1
            effective.append(e)
        else:
            out["not_run"] += 1
    return out, effective, plan.id


class _SkipResult:
    """A case the run skipped as already passed, as a result: who passed it
    still tested it (SK-2435 run 197: Swarm's seven pilot passes)."""

    status = "passed"

    def __init__(self, skipped: dict):
        by = str(skipped.get("by") or "")
        swarm = by.startswith("Swarm")
        human = skipped.get("actor_kind") == "human"
        self.actor = {"kind": skipped.get("actor_kind"),
                      "name": "swarm" if swarm else (by if human else None)}
        self.source = "swarm" if swarm else "skip"


class _Legacy:
    status = "passed"
    actor = {"kind": "legacy_unknown"}
    source = "put"


async def facts_from_checklist(db, key: str, *, source: str, outcome: str, signoff_id: str,
                               comment_id: Any = None, video_url: str | None = None,
                               video_attached: bool = False, deploy_note: str | None = None,
                               attestation: dict | None = None, bugs: list[str] | None = None,
                               reported_counts: dict | None = None, reason: str | None = None) -> dict:
    """``reported_counts``: case counts the sign-off itself gave (pass-ticket's
    ``--cases-passed``), used when the bot's checklist holds no verdicts.
    ``reason``: a fail back's one line, already chosen by the caller."""
    key = key.upper()
    counts, effective, plan_id = await checklist_counts(db, key)
    counts_source = "bot"
    if not counts_recorded(counts) and counts_recorded(reported_counts):
        counts = {"passed": 0, "failed": 0, "not_run": 0, "skipped": 0, **reported_counts}
        counts_source = "signoff"
    signer = await signer_name(db)
    video = {"url": video_url} if video_url else ({"attached": True} if video_attached else None)
    return {
        "ticket_key": key,
        "title": await ticket_title(db, key),
        "source": source,
        "signoff_id": signoff_id,
        "outcome": outcome,
        "reason": flat_reason(reason) if outcome in FAIL_OUTCOMES else None,
        "counts": counts,
        "counts_source": counts_source,
        "signed_by": signer,
        "testers": testers_for(effective, attestation, signer),
        "tested_by": tested_kinds(effective, attestation),
        "comment_url": comment_url(key, comment_id),
        "video": video,
        "bugs": sorted(set(bugs or [])),
        "deploy_note": deploy_note,
        "plan_id": plan_id,
    }


# ---------------------------------------------------------------------------
# Storing and posting
# ---------------------------------------------------------------------------


class SlackPoster(Protocol):
    async def post(self, channel: str, text: str, thread_ts: str | None = None) -> dict: ...


def bot_token() -> str | None:
    """The token results are posted with: ``RESULTS_SLACK_BOT_TOKEN``, or its
    older name ``RESULTS_SLACK_TOKEN``. Never ``SLACK_USER_TOKEN``: that is a
    person's token for reading Slack links, and posting with it would post as
    them (and, with no chat:write, fail instead of using the webhook)."""
    for value in (settings.results_slack_bot_token, settings.results_slack_token):
        if (value or "").strip():
            return value.strip()
    return None


class SlackChatPoster:
    """``chat.postMessage`` as the bot token. Needs ``chat:write`` (and
    ``chat:write.public`` when the bot is not in the channel). ``rich``: Slack
    renders its links, and a reply can thread."""

    rich = True

    def __init__(self, token: str | None = None, *, transport: Any = None):
        self.token = token or bot_token()
        self._transport = transport

    async def post(self, channel: str, text: str, thread_ts: str | None = None) -> dict:
        import httpx

        if not self.token:
            raise RuntimeError("no Slack bot token is set (RESULTS_SLACK_BOT_TOKEN)")
        body = {"channel": channel, "text": text, "mrkdwn": True,
                "unfurl_links": False, "unfurl_media": False}
        if thread_ts:
            body["thread_ts"] = thread_ts
        headers = {"Authorization": f"Bearer {self.token}"}
        async with httpx.AsyncClient(timeout=20.0, transport=self._transport) as client:
            try:
                r = await client.post("https://slack.com/api/chat.postMessage", json=body, headers=headers)
            except httpx.TimeoutException as e:
                raise RuntimeError(
                    f"Slack did not answer ({type(e).__name__}); the message may still have "
                    f"arrived: check the channel before retrying") from None
            try:
                data = r.json()
            except ValueError:
                raise RuntimeError(f"Slack's answer was not JSON (HTTP {r.status_code})") from None
            if not data.get("ok"):
                needed = f" (needs {data['needed']})" if data.get("needed") else ""
                raise RuntimeError(f"Slack refused the message: {data.get('error')}{needed}")
            out = {"ts": data.get("ts"), "channel": data.get("channel") or channel, "permalink": None}
            # The link the card shows. Best effort: the message is already posted.
            try:
                p = await client.get("https://slack.com/api/chat.getPermalink", headers=headers,
                                     params={"channel": out["channel"], "message_ts": out["ts"]})
                pdata = p.json()
                if pdata.get("ok"):
                    out["permalink"] = pdata.get("permalink")
            except Exception as e:  # noqa: BLE001 — the post stands without its link
                logger.warning("results message posted; its permalink was not read (%s)", type(e).__name__)
        return out


def webhook_url() -> str | None:
    return (settings.results_slack_webhook_url or "").strip() or None


def scrub(text: Any) -> str:
    """``text`` with the webhook URL (and its secret path) masked. Every error
    or log line that could carry an exception message goes through this."""
    out = str(text)
    url = webhook_url()
    if url:
        out = out.replace(url, "<webhook>")
        # Parts of it can appear alone (a path, a host-less fragment).
        path = re.sub(r"^https?://[^/]+", "", url)
        if len(path) > 8:
            out = out.replace(path, "/<webhook>")
    return re.sub(r"https://hooks\.slack\.com/\S+", "<webhook>", out)


class _ScrubWebhook(logging.Filter):
    """httpx logs ``HTTP Request: POST <url>`` at INFO; keep the secret out."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            record.msg = scrub(record.getMessage())
            record.args = None
        except Exception:  # noqa: BLE001 — never break logging
            pass
        return True


_scrub_filter = _ScrubWebhook()


class SlackWebhookPoster:
    """An incoming webhook (classic /services/ or Workflow Builder /triggers/): ``POST {"text": ...}``. Slack answers 200 with the
    body ``ok`` (or JSON ``{"ok": true}`` for a trigger); anything else (a 4xx/5xx, a redirect, a 200 with another body)
    is a failure. There is no message ts, so nothing can be threaded, and the
    channel is the one the webhook was made for. ``needs_channel`` is False.
    ``rich`` is False: a Workflow Builder post shows Slack link syntax
    literally, so the plain form is posted."""

    needs_channel = False
    rich = False

    def __init__(self, url: str | None = None, *, transport: Any = None):
        self.url = url or webhook_url()
        self._transport = transport

    async def post(self, channel: str | None, text: str, thread_ts: str | None = None) -> dict:
        import httpx

        if not self.url:
            raise RuntimeError("no Slack webhook URL is set (RESULTS_SLACK_WEBHOOK_URL)")
        httpx_log = logging.getLogger("httpx")
        if _scrub_filter not in httpx_log.filters:
            httpx_log.addFilter(_scrub_filter)
        try:
            async with httpx.AsyncClient(timeout=20.0, transport=self._transport,
                                         follow_redirects=False) as client:
                r = await client.post(self.url, json={"text": text})
        except httpx.TimeoutException as e:
            raise RuntimeError(
                f"the webhook did not answer ({type(e).__name__}); the message may still have "
                f"arrived: check the channel before retrying") from None
        except Exception as e:  # noqa: BLE001 — httpx messages can carry the URL
            raise RuntimeError(f"the webhook could not be reached ({type(e).__name__})") from None
        body = (r.text or "").strip()
        if r.status_code != 200:
            raise RuntimeError(f"Slack refused the webhook post: HTTP {r.status_code} {scrub(body)[:100]}".rstrip())
        if not _webhook_body_ok(body):
            raise RuntimeError(f"Slack's webhook answer was not ok (HTTP 200, body {scrub(body)[:100]!r})")
        return {"ts": None, "channel": None}


def _webhook_body_ok(body: str) -> bool:
    """A classic incoming webhook (``/services/...``) answers the plain text
    ``ok``; a Workflow Builder trigger (``/triggers/...``) answers JSON
    ``{"ok": true}``. Anything else, including ``{"ok": false, ...}``, is a
    failure."""
    if body == "ok":
        return True
    try:
        data = json.loads(body)
    except ValueError:
        return False
    return isinstance(data, dict) and data.get("ok") is True


def default_poster() -> SlackPoster:
    """A token wins (it can thread, and B+ needs no code change); else the
    webhook; else the token poster, which says there is no token."""
    return SlackWebhookPoster() if transport() == "webhook" else SlackChatPoster()


def transport() -> str | None:
    """Which way post mode would post: "token", "webhook" or None. Never the
    URL or the token."""
    if bot_token():
        return "token"
    return "webhook" if webhook_url() else None


def _id(key: str, signoff_id: str) -> str:
    return f"{key.upper()}:{signoff_id}"


def _err(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"error": code, "message": message})


async def record(db, facts: dict, *, poster: SlackPoster | None = None) -> dict | None:
    """Store the message for one sign-off whose Jira post succeeded, and in
    post mode post it once. Returns the entry; None when the mode is off.

    The same sign-off again (a retry, a resumed approval, a re-post of the
    same run) finds its entry and changes nothing.
    """
    if mode() == "off":
        return None
    key = facts["ticket_key"].upper()
    now = utcnow()
    doc = {"_id": _id(key, facts["signoff_id"]), "ticket_key": key,
           "signoff_id": facts["signoff_id"], "source": facts.get("source"),
           "facts": facts, "state": "draft", "created_at": now, "state_at": now,
           # Order of sign-offs; created_at can tie within a millisecond.
           "seq": time.time_ns(),
           "history": [{"state": "draft", "at": now, "by": None}]}
    try:
        await db[COLLECTION].insert_one(doc)
    except DuplicateKeyError:
        return await db[COLLECTION].find_one({"_id": doc["_id"]})
    # Only the newest sign-off's draft is offered; older unposted ones step aside.
    await db[COLLECTION].update_many(
        {"ticket_key": key, "_id": {"$ne": doc["_id"]}, "state": {"$in": list(OPEN_STATES)}},
        {"$set": {"state": "superseded", "state_at": now}})
    if mode() == "post":
        return await post_entry(db, doc["_id"], poster=poster, auto=True)
    return doc


async def _prior_posted(db, entry: dict) -> list[dict]:
    rows = await db[COLLECTION].find(
        {"ticket_key": entry["ticket_key"], "_id": {"$ne": entry["_id"]},
         "state": {"$in": list(POSTED_STATES)}}).to_list(None)
    return sorted(rows, key=lambda r: r.get("seq") or 0)


def _thread_ts(prior: list[dict], channel: str | None) -> str | None:
    """The ts of the ticket's first message in this channel, to reply under.
    A message in another channel (the setting changed) cannot be a thread
    parent here."""
    for p in prior:
        posted = p.get("posted") or {}
        if posted.get("ts") and (not channel or not posted.get("channel") or posted["channel"] == channel):
            # A reply posted under a thread records thread_ts: its parent.
            return posted.get("thread_ts") or posted["ts"]
    return None


async def message_for(db, entry: dict, *, rich: bool = True) -> dict:
    """``{"text", "update", "thread_ts"}`` for an entry as of now. ``rich``:
    posted by the token (links render, replies thread); otherwise nothing
    can thread and the plain form is used."""
    prior = await _prior_posted(db, entry)
    thread_ts = _thread_ts(prior, settings.results_slack_channel) if rich else None
    update = bool(prior)
    facts = entry["facts"]
    m = re.match(r"pass_ticket:(\w+):", str(entry.get("signoff_id") or ""))
    if facts.get("outcome") == "passed" and m and m.group(1) in PASS_TICKET_OUTCOMES:
        # Stored before pass-ticket's targets had their own outcomes.
        facts = {**facts, "outcome": PASS_TICKET_OUTCOMES[m.group(1)]}
    # In a thread the reply needs no "Update: "; standalone it says what it is.
    return {"text": render(facts, update=update and not thread_ts, rich=rich),
            "update": update, "thread_ts": thread_ts}


async def post_entry(db, entry_id: str, *, poster: SlackPoster | None = None, auto: bool = False) -> dict:
    """Post one entry to the channel. ``auto``: the post right after the
    sign-off; it takes only a fresh draft. A person's retry also takes a
    failed one. Never loops: one attempt per call."""
    from ..repositories import ticket_lease_repository

    entry = await db[COLLECTION].find_one({"_id": entry_id})
    if entry is None:
        raise _err(404, "no_entry", f"no results message {entry_id}")
    if mode() != "post":
        if auto:
            return entry
        raise _err(409, "not_post_mode", "RESULTS_SLACK_MODE is not post; copy it and mark it posted by hand")
    poster = poster or default_poster()
    channel = settings.results_slack_channel
    allowed = ("draft",) if auto else OPEN_STATES
    if entry["state"] not in allowed:
        if auto:
            return entry
        raise _err(409, "entry_state", f"the message is {entry['state']}, not waiting to post")
    if getattr(poster, "needs_channel", True) and not channel_ok(channel):
        why = ("RESULTS_SLACK_CHANNEL is not set" if not channel else
               f"RESULTS_SLACK_CHANNEL {channel!r} is not a channel id (DMs are never posted)")
        return await _set(db, entry, "post_failed", expect=allowed, extra={"error": why})
    owner = uuid.uuid4().hex
    if not await ticket_lease_repository.claim(db[CLAIMS], ticket_key=entry["ticket_key"], owner=owner,
                                               lease_seconds=CLAIM_LEASE_SECONDS):
        if auto:
            return entry
        raise _err(409, "busy", f"another results message for {entry['ticket_key']} is being posted")
    try:
        entry = await _set(db, entry, "posting", expect=allowed)
        msg = await message_for(db, entry, rich=getattr(poster, "rich", True))
        try:
            result = await poster.post(channel, msg["text"], msg["thread_ts"])
        except Exception as e:  # noqa: BLE001 — said on the card; the draft stays
            reason = scrub(f"{type(e).__name__}: {e}")[:300]
            logger.warning("results message for %s not posted: %s", entry["ticket_key"], reason)
            return await _set(db, entry, "post_failed", expect=("posting",), extra={"error": reason})
        return await _set(db, entry, "posted", expect=("posting",), extra={
            "error": None, "posted": {"at": utcnow(), "channel": result.get("channel") or channel or None,
                                      "ts": result.get("ts"), "permalink": result.get("permalink"),
                                      "thread_ts": msg["thread_ts"], "update": msg["update"],
                                      "text": msg["text"], "by_hand": False}})
    finally:
        await ticket_lease_repository.release(db[CLAIMS], ticket_key=entry["ticket_key"], owner=owner)


async def _set(db, entry: dict, state: str, *, expect: tuple[str, ...], extra: dict | None = None,
               by: str | None = None) -> dict:
    now = utcnow()
    res = await db[COLLECTION].update_one(
        {"_id": entry["_id"], "state": {"$in": list(expect)}},
        {"$set": {"state": state, "state_at": now, **(extra or {})},
         "$push": {"history": {"state": state, "at": now, "by": by}}})
    if res.modified_count != 1:
        current = (await db[COLLECTION].find_one({"_id": entry["_id"]})) or {}
        raise _err(409, "entry_state", f"the message is {current.get('state')}, not {' or '.join(expect)}")
    return await db[COLLECTION].find_one({"_id": entry["_id"]})


async def mark_posted(db, entry_id: str, *, confirm: bool, permalink: str | None = None) -> dict:
    """A person posted it by hand. A Slack permalink, when given, lets a later
    update thread under it."""
    from ..repositories import case_result_repository
    from ..slack_client import parse_slack_url

    if not confirm:
        raise _err(422, "confirm_required", "marking the message posted needs an explicit confirmation")
    entry = await db[COLLECTION].find_one({"_id": entry_id})
    if entry is None:
        raise _err(404, "no_entry", f"no results message {entry_id}")
    link = (permalink or "").strip() or None
    parsed = parse_slack_url(link) if link else None
    if link and parsed is None:
        raise _err(422, "bad_permalink", "that is not a Slack message link")
    actor = await case_result_repository.human_actor(db)
    # What the person copied from the card: the plain, unthreaded form.
    msg = await message_for(db, entry, rich=False)
    return await _set(db, entry, "posted_by_hand", expect=OPEN_STATES, by=actor.get("email"), extra={
        "error": None, "posted": {"at": utcnow(), "by": actor, "by_hand": True, "permalink": link,
                                  "channel": (parsed or {}).get("channel_id"),
                                  "ts": (parsed or {}).get("thread_ts") or (parsed or {}).get("ts"),
                                  "update": msg["update"], "text": msg["text"]}})


def _iso(v):
    return v.isoformat() if hasattr(v, "isoformat") else v


async def view(db, key: str) -> dict:
    """The card: the newest sign-off's message, and the earlier ones."""
    # channel_set: a place to post exists. A webhook carries its own channel,
    # so the card's "channel id missing" hint must not show for one.
    out = {"mode": mode(),
           "channel_set": channel_ok(settings.results_slack_channel) or transport() == "webhook",
           # "token" | "webhook" | None; never the secret itself.
           "transport": transport(),
           "channel_label": channel_label(),
           "current": None, "history": []}
    if out["mode"] == "off":
        return out
    rows = await db[COLLECTION].find({"ticket_key": key.upper()}).to_list(None)
    rows.sort(key=lambda r: r.get("seq") or 0, reverse=True)
    for i, r in enumerate(rows):
        posted = dict(r.get("posted") or {})
        posted["at"] = _iso(posted.get("at"))
        item = {"id": r["_id"], "signoff_id": r["signoff_id"], "source": r.get("source"),
                "state": r["state"], "error": r.get("error"), "created_at": _iso(r.get("created_at")),
                "outcome": (r.get("facts") or {}).get("outcome"),
                "posted": posted if r.get("posted") else None}
        if i == 0:
            if r["state"] in POSTED_STATES and posted.get("text"):
                item.update(text=posted["text"], update=posted.get("update"))
            else:
                # Unposted, the card is what a person copies into Slack's
                # composer, which shows link syntax literally: the plain form.
                # A post by the token re-renders it rich.
                msg = await message_for(db, r, rich=False)
                item.update(text=msg["text"], update=msg["update"])
            out["current"] = item
        else:
            out["history"].append(item)
    return out


async def safely(coro_fn, *args, **kwargs) -> dict | None:
    """Run a sign-off hook. The Jira post already happened, so a failure here
    is logged and never turns the sign-off into an error."""
    try:
        return await coro_fn(*args, **kwargs)
    except Exception:  # noqa: BLE001
        logger.exception("results message not stored")
        return None


async def on_uat_posted(db, run, *, poster: SlackPoster | None = None) -> dict | None:
    if mode() == "off" or (run.tracker or {}).get("outcome") != "posted":
        return None
    return await record(db, await facts_from_uat_run(db, run), poster=poster)


async def on_workflow_signoff(db, key: str, action: str, *, comment_id: Any, video_url: str | None,
                              deploy_note: str | None, attestation: dict | None,
                              fail_text: str | None = None,
                              poster: SlackPoster | None = None) -> dict | None:
    """``fail_text``: the Fail back form's reason, as posted to Jira."""
    if mode() == "off" or action not in ACTION_OUTCOMES:
        return None
    sid = f"workflow:{action}:{comment_id or utcnow().strftime('%Y%m%dT%H%M%S%f')}"
    facts = await facts_from_checklist(db, key, source="workflow", outcome=ACTION_OUTCOMES[action],
                                       signoff_id=sid, comment_id=comment_id, video_url=video_url,
                                       deploy_note=deploy_note, attestation=attestation,
                                       reason=one_line_reason(fail_text))
    return await record(db, facts, poster=poster)


PASS_TICKET_OUTCOMES = {"uat": "passed_uat", "release": "passed_release", "done": "passed_done",
                        "progress": "failed_in_progress"}


async def on_pass_ticket(db, key: str, target: str, *, comment_id: Any, video_attached: bool,
                         deploy_note: str | None, attestation: dict | None,
                         reported_counts: dict | None = None, reason: str | None = None,
                         poster: SlackPoster | None = None) -> dict | None:
    """``reason``: a fail back's one line (``--reason``, or the line
    ``one_line_reason`` took from the fail note)."""
    if mode() == "off":
        return None
    outcome = PASS_TICKET_OUTCOMES.get(target) or ("failed" if "progress" in target else "passed")
    sid = f"pass_ticket:{target}:{comment_id or utcnow().strftime('%Y%m%dT%H%M%S%f')}"
    facts = await facts_from_checklist(db, key, source="pass_ticket", outcome=outcome, signoff_id=sid,
                                       comment_id=comment_id, video_attached=video_attached,
                                       deploy_note=deploy_note, attestation=attestation,
                                       reported_counts=reported_counts, reason=reason)
    return await record(db, facts, poster=poster)
