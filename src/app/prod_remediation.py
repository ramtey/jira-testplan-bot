"""Rule AT: a production remediation is a developer's job; QA only confirms it.

SK-3218 (plan 867 v1, sanitized in tests/fixtures/sk3218) turned the ticket's
follow-up work item "Requeue the 4 stuck jobs after v1.160.4 ships" into a
graded integration case. Its steps told the tester to "Requeue each job (set
status to pending, or retryCount 0 with nextRetryAt cleared …)" against the
prod job collection, with credentials "Prod Mongo write access". Testers are
read-only on prod, so the case could never be run as written, and the plan
offered no read-only way to grade it. It also named only the ticket's four
jobs: prod logs over 30 days held 13 failures with the same signature, so the
check would have passed while nine customer documents stayed stuck.

What this pass does (code only, before save, from plan_recheck)
---------------------------------------------------------------
* **Prod write steps** — a case whose ``environment`` is prod (``prod``,
  ``production``, ``ss-prod-*``; not ``pre-prod`` / ``non-prod``), or whose
  write step itself names a prod datastore, and whose steps contain a write
  verb aimed at a datastore (set, update, requeue, replay, backfill, delete,
  insert, reset … on a job, record, row, collection, table, field), is
  rewritten in place into an observation case (rule 1): "Confirm <owner> did
  X", graded from read-only evidence only. The write steps are replaced by one
  "not a tester step" line; what the owner writes goes to
  ``remediation.write_path``, never to a step.
* **Owner and deploy dependency** (rule 2) — the owner is the PR author, else
  the assignee, else "the developer who owns the fix" (marked unidentified).
  The case gets ``remediation_owner``, ``depends_on_deploy_check: true`` and a
  precondition that it runs only after the prod deploy check passes.
* **Count every affected record** (rule 3) — unless a step already counts
  them, a step is added that counts every record with the failure signature in
  the window (``remediation.failure_signature`` / ``window`` from the
  generator), not only the ids the ticket names, and the Expected requires the
  remediation to cover all of them or say why not. With no signature the step
  says so and the case is marked.
* **Unverified write path** (rule 4) — unless ``remediation.write_path_source``
  cites ``file:line``, the write path is marked unverified and the outcome is
  asserted instead.
* **A remediation the plan left out** — when the ticket or a comment names a
  prod remediation (requeue, replay, backfill, data fix) and no case covers
  it, an observation case is appended to ``integration_tests``.

Marks are in place (like rules AQ and AS): nothing is reordered or dropped,
and every rewrite is recorded on the case (``grounding_downgrades``) and in
the re-check report so the "Grounding re-read" line lists it.
"""

from __future__ import annotations

import re
from typing import Any, Iterable

CASE_SECTIONS = ("happy_path", "edge_cases", "integration_tests", "security_negative_tests", "needs_spec_cases")

RULE = "AT"
MARK = "(rule AT)"
NOT_TESTER_STEP = ("Not a tester step {mark}: {owner} performs this change on prod; testers are read-only there. "
                   "Find {owner}'s comment on the ticket or the PR saying when it ran and which records it covered.")
OBSERVATION_PREFIX = "Observation only {mark} — graded from read-only evidence (logs, read-only record status, ticket/PR comments):"
DEPENDS_PRECONDITION = ("Depends on the prod deploy check {mark}: run only after the Build check at the top of the plan "
                        "shows the prod environment contains this change, and after {owner} reports the remediation done.")
WRITE_PATH_UNVERIFIED = ("How {owner} performs the write ({what}) was not verified against code or a runbook {mark}; "
                         "it is not a test step. Grade the outcome only.")
COUNT_STEP = ("Read-only {mark}: count every record that hit the same failure{window}, not only the ids the ticket "
              "names: {how}. Note the total and list any record the ticket does not name.")
COUNT_STEP_NO_SIGNATURE = ("Read-only {mark}: count every record that hit the same failure{window}, not only the ids "
                           "the ticket names. The plan did not identify the failure signature (error message + the "
                           "field that tells these records apart); take it from the ticket's error and ask {owner}. "
                           "Note the total and list any record the ticket does not name.")
IDS_STEP = ("Read-only {mark}: for each named record ({ids}), read its current status (read-only query or the app's "
            "own view) and search prod logs for its id since the remediation ran.")
COVER_ALL = ("Every affected record the count finds — not only the {named} the ticket names — reached that outcome, "
             "or {owner} says in a ticket/PR comment why a record was left out.")
READ_ONLY_CREDENTIALS = ("Read-only {mark}: prod log search and read-only record access. No prod write access is "
                         "needed or used; {owner} performs the change.")

# --- environment -------------------------------------------------------------------------

#: Non-prod environment words. "pre-prod" / "non-prod" are tokens of their own (see ``_prod_token``).
_NON_PROD_RE = re.compile(r"\b(?:staging|stage|integ|int|dev|qa|uat|test|sandbox|local|preprod|nonprod)\b", re.I)
_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+(?:[-.][A-Za-z0-9_]+)*")
_PROD_SEGMENTS = frozenset({"prod", "production", "prd"})


def _prod_token(token: str) -> bool:
    """ss-prod-east, integrations-service-prod, prod.jobs, production — not pre-prod, non-prod, product."""
    parts = [p.lower() for p in re.split(r"[-.]", token)]
    for i, part in enumerate(parts):
        if part in _PROD_SEGMENTS and not (i and parts[i - 1] in ("pre", "non")):
            return True
    return False


def _names_prod(text: str) -> bool:
    return any(_prod_token(m.group(0)) for m in _TOKEN_RE.finditer(text or ""))


def is_prod_env(env: Any) -> bool:
    """The case's ``environment`` names prod and nothing else."""
    if not isinstance(env, str) or not env.strip():
        return False
    head = re.split(r"\s+[—–]\s+|\s+-\s+|\s+https?://", env.strip(), maxsplit=1)[0]
    return _names_prod(head) and not _NON_PROD_RE.search(re.sub(r"\bpre-prod\b|\bnon-prod\b", "preprod", head, flags=re.I))


# --- write steps -------------------------------------------------------------------------

#: Remediation verbs: always a write to stored state, whatever the object.
_REMEDIATION_VERB = (r"re-?queue[sd]?|re-?queuing|back-?fill(?:s|ed|ing)?|re-?process(?:es|ed|ing)?|"
                     r"re-?drive[sd]?|re-?enqueue[sd]?|data[- ]fix(?:es)?")
#: Generic write verbs: a write only when aimed at a datastore.
_WRITE_VERB = (r"set|sets|setting|update[sd]?|updating|delete[sd]?|deleting|insert(?:s|ed|ing)?|reset(?:s|ting)?|"
               r"remove[sd]?|removing|drop(?:s|ped|ping)?|patch(?:es|ed|ing)?|modif(?:y|ies|ied|ying)|edit(?:s|ed|ing)?|"
               r"change[sd]?|changing|clear(?:s|ed|ing)?|unset(?:s|ting)?|upsert(?:s|ed|ing)?|restore[sd]?|"
               r"restoring|migrate[sd]?|migrating|truncate[sd]?|purge[sd]?|write|writes|overwrite[sd]?|"
               r"flip(?:s|ped)?|mark(?:s|ed)?\s+(?:as|it|them|each)|replay(?:s|ed|ing)?|re-?run(?:s|ning)?|"
               r"re-?trigger(?:s|ed|ing)?|re-?publish(?:es|ed|ing)?|re-?send(?:s|ing)?")
#: What a write verb must take as its object to count as a datastore write. Not "row" / "field" / "status"
#: alone: on a UI those are a test-data row, a form field, an on-screen status.
_DATASTORE = (r"(?:mongo\w*|postgres\w*|mysql|dynamo\w*|redis|elastic\w*|database|db|collection|table|"
              r"records?|jobs?|job's|queue|events?|messages?|webhooks?|dead[- ]letter\w*|dlq|documents?\s+in\s+[\w.-]+|"
              r"column|status\s*(?:to|=|:)|retry_?count|next_?retry_?at|is_?retryable|\w+_at\s*(?:to|=)|"
              r"\$set|\$unset)(?![\w-])")
_DET = r"(?:the|a|an|each|every|all|its|their|this|that|these|those|both|any|its|one)\s+"
_IMPERATIVE_REMEDIATION_RE = re.compile(
    rf"(?:^|[.;:]\s*|,\s*(?:then\s+)?|\bthen\s+|\band\s+|\(\s*)"
    rf"(?:(?:run|execute|trigger|kick\s+off|start)\s+(?:the\s+|a\s+)?(?:[\w-]+\s+)?(?:{_REMEDIATION_VERB}|migration|data\s+fix)"
    rf"|{_REMEDIATION_VERB})\b", re.I)
_CLAUSE_SPLIT_RE = re.compile(r"[.;]\s+|,\s*then\s+|\bthen\s+|,\s+and\s+")
#: The datastore is the verb's object ("delete the test record", "set status to pending", "update each job's
#: retryCount"), within three words — not any datastore word later in the sentence ("replay the request and
#: record the status").
_OBJ_WORD = r"(?!(?:and|then|or|but|to|in|on|from|with|for|before|after|until)\b)[\w'`.$-]+\s+"
_WRITE_RE = re.compile(rf"\b(?:{_WRITE_VERB})\s+(?:{_DET})?(?:{_OBJ_WORD}){{0,3}}?{_DATASTORE}"
                       rf"|{_DATASTORE}[^.;]{{0,20}}?\b(?:to|=)\s*['\"`]?(?:pending|null|0|false|true|failed|completed|queued)\b",
                       re.I)
_SQL_WRITE_RE = re.compile(r"\b(?:UPDATE\s+\w+\s+SET|DELETE\s+FROM|INSERT\s+INTO|TRUNCATE\s+TABLE)\b"
                           r"|\b(?:updateOne|updateMany|deleteOne|deleteMany|insertOne|insertMany|replaceOne|"
                           r"findOneAndUpdate|bulkWrite)\s*\(|\$set\b|\$unset\b")
#: Steps that only read: never a write, even when they mention a field.
_READ_ONLY_RE = re.compile(r"^\s*(?:read-only|confirm|check|verify|look|open|search|find|query\s+\(read-only\)|"
                           r"re-?read|count|note|record|wait|watch|observe|compare)\b", re.I)
#: A marker another pass put in front of the step: "Unverified — not checked against … (rule P):",
#: "Unverified — label per ticket, not found in code (…):".
_MARKER_PREFIX_RE = re.compile(r"^(?:[^:]{0,200}\(rule [A-Z]{1,2}\)[^:]{0,80}"
                               r"|(?:Unverified|Not runnable|Contradicted|Not applicable|Test data)\b[^:]{0,300}):\s*")
_NEGATED_RE = re.compile(r"\b(?:do\s+not|don't|never|without)\s+(?:\w+\s+){0,2}(?:edit|change|set|update|modify|write|"
                         r"touch|delete)\b", re.I)


def write_step(step: str) -> bool:
    """A step that writes stored state: a remediation verb, or a write verb aimed at a datastore."""
    if not isinstance(step, str) or MARK in step:
        return False
    # Drop a marker another rule put in front ("Unverified — not checked against … (rule P):").
    text = _NEGATED_RE.sub(" ", _MARKER_PREFIX_RE.sub("", step))
    if _SQL_WRITE_RE.search(text):
        return True
    # "Requeue each job", "check them, then requeue each one" write; "Confirm Kyle requeued the jobs" and
    # "re-read each job after the requeue" read.
    if _IMPERATIVE_REMEDIATION_RE.search(text):
        return True
    for clause in _CLAUSE_SPLIT_RE.split(text):
        if clause.strip() and not _READ_ONLY_RE.match(clause) and _WRITE_RE.search(clause):
            return True
    return False


# --- the ticket's remediation work items ---------------------------------------------------

#: In ticket text a replay / re-run of stuck data is a remediation too (checked with _STORED_DATA_RE).
_TICKET_VERB = _REMEDIATION_VERB + r"|replay(?:s|ed|ing)?"
_TICKET_REMEDIATION_RE = re.compile(
    rf"\b(?:{_TICKET_VERB})\b|\bfix(?:ing)?\s+(?:the\s+)?(?:existing|stuck|bad|broken|affected)\s+\w+"
    r"|\bclean\s*up\s+(?:the\s+)?(?:existing|stuck|bad|broken|affected)\b|\bmanual(?:ly)?\s+(?:update|fix|reset)\b",
    re.I)
_FEATURE_NOUN_RE = re.compile(
    rf"\b(?:{_TICKET_VERB})\s+(?:button|action|option|endpoint|feature|link|menu|control|api|route|support|tool|"
    r"page|flow|handler|screen|modal|cta|command)s?\b", re.I)
_ITEM_OBJ = r"(?:jobs?|records?|rows?|messages?|events?|documents?|data|uploads?|items?|orders?|entries|files?)"
#: The work item is about data that already exists: "the 4 stuck jobs", "existing records", "after it ships".
_STORED_DATA_RE = re.compile(
    rf"\b(?:stuck|failed|existing|affected|old|missed|lost|orphan\w*|broken|bad|those|these|\d+|"
    rf"one|two|three|four|five|six|seven|eight|nine|ten)\s+(?:\w+\s+){{0,2}}{_ITEM_OBJ}\b"
    r"|\b(?:in|on)\s+prod(?:uction)?\b"
    r"|\b(?:after|once|when)\b[^.]{0,40}\b(?:ships?|release[sd]?|deploy\w*|merge[sd]?|goes\s+out)\b",
    re.I)
_OBJECT_ID_RE = re.compile(r"\b[0-9a-f]{24}\b|\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)
_NUM_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
              "ten": 10, "eleven": 11, "twelve": 12}
_COUNT_RE = re.compile(
    r"\b(\d+|" + "|".join(_NUM_WORDS) + r")\s+(?:stuck\s+|failed\s+|affected\s+|prod\s+|existing\s+)*"
    r"(?:\w+\s+)?(jobs?|records?|rows?|documents?|messages?|events?|orders?|uploads?|items?)\b", re.I)


def _lines(text: str) -> list[str]:
    out = []
    for raw in re.split(r"\n+", text or ""):
        line = re.sub(r"^\s*(?:[*\-•]|\d+[.)])\s*", "", raw).strip()
        if line:
            out.append(line)
    return out


def _count_in(text: str) -> int | None:
    m = _COUNT_RE.search(text or "")
    if not m:
        return None
    n = m.group(1).lower()
    return int(n) if n.isdigit() else _NUM_WORDS.get(n)


def find_remediations(description: str | None, comments: Iterable[Any] | None = None) -> list[dict]:
    """Remediation work items the ticket or a comment names (requeue, replay, backfill, data fix).

    Each: ``{"text", "source", "ids", "count"}``. ``ids`` are the record ids named anywhere in the ticket
    (the work item usually says "the 4 stuck jobs" and the ids sit in the problem statement).
    """
    sources: list[tuple[str, str]] = [("description", description or "")]
    for c in comments or []:
        body = (c.get("body") or c.get("text") or "") if isinstance(c, dict) else c
        if not isinstance(body, str) or _BOT_COMMENT_RE.search(body):
            continue  # the bot's own plan, re-read notes or QA verdicts restate what they read
        cid = c.get("id") if isinstance(c, dict) else None
        sources.append((f"comment {cid or ''}".strip(), body))
    all_text = "\n".join(t for _, t in sources)
    ticket_prod = _names_prod(all_text)
    if not ticket_prod:
        return []
    ids = list(dict.fromkeys(m.group(0) for m in _OBJECT_ID_RE.finditer(all_text)))
    found: list[dict] = []
    for source, text in sources:
        for line in _lines(text):
            if _is_work_item(line):
                found.append({"text": line[:300], "source": source, "ids": ids,
                              "count": _count_in(line) or _count_in(all_text) or (len(ids) or None)})
    # One work item per wording: a comment restating the description's item adds its source only.
    out: list[dict] = []
    for item in found:
        if not any(_same_item(item, o) for o in out):
            out.append(item)
    return out


_BOT_COMMENT_RE = re.compile(r"🤖|Generated Test Plan|Grounding re-read|Re-check against the code \(rules|"
                             r"\bQA (?:PASS|FAIL)\b|Done when:", re.I)
_NEGATED_ITEM_RE = re.compile(rf"\b(?:no|not|never|without|nothing\s+to|don't|do\s+not|doesn't|does\s+not|"
                              rf"needn't|no\s+need\s+to)\s+(?:\w+\s+){{0,3}}?(?:{_TICKET_VERB})\b", re.I)
#: The line asks for it: an imperative, a need / follow-up, or a time after the release.
_ASKS_RE = re.compile(
    rf"^\s*(?:\W+\s*)?(?:then\s+|also\s+|and\s+)?(?:manually\s+)?(?:{_TICKET_VERB})\b"
    rf"|\b(?:needs?|needed|must|should|will|to\s+be|todo|to-do|follow[- ]?up|remaining|still\s+have\s+to|"
    rf"have\s+to|plan\s+to|going\s+to)\b[^.]{{0,60}}\b(?:{_TICKET_VERB})\b",
    re.I)
_AFTER_RELEASE_RE = re.compile(
    r"\b(?:after|once|when)\b[^.]{0,40}\b(?:ships?|shipped|release[sd]?|deploy\w*|merge[sd]?|goes\s+out|is\s+out)\b",
    re.I)


def _is_work_item(line: str) -> bool:
    """A remediation of existing prod data that someone still has to do — not a feature, history or remark."""
    bare = _FEATURE_NOUN_RE.sub(" ", line)  # "add a Requeue button", "the replay endpoint" are features
    if not _TICKET_REMEDIATION_RE.search(bare) or _NEGATED_ITEM_RE.search(bare):
        return False
    if not (_ASKS_RE.search(bare) or _AFTER_RELEASE_RE.search(bare)):
        return False  # "the migrations backfill the old rows" explains; it asks nothing
    # History: "we changed …a42's url and requeued it once" — unless it is planned for after the release.
    if re.search(r"\b(?:we|i|they)\s+(?:\w+\s+)?(?:changed|requeued|replayed|backfilled|reprocessed|tested|"
                 r"ran)\b", bare, re.I) and not _AFTER_RELEASE_RE.search(bare):
        return False
    if not _STORED_DATA_RE.search(bare):
        return False
    # Prod: named on the line, or the item waits for the release of a ticket about prod.
    return _names_prod(bare) or bool(_AFTER_RELEASE_RE.search(bare)) or bool(
        re.search(r"\b(?:stuck|failed|affected)\b", bare, re.I))


def _same_item(a: dict, b: dict) -> bool:
    return bool(_verbs(a["text"]) & _verbs(b["text"]))


def _verbs(text: str) -> set[str]:
    """Remediation verb stems in ``text``: requeued / re-queue / requeuing → requeu."""
    return {re.sub(r"(?:e[sd]?|ing|s)$", "", v.lower().replace("-", ""))
            for v in re.findall(rf"\b(?:{_TICKET_VERB})\b", text or "", re.I)}


# --- owner --------------------------------------------------------------------------------


def find_owner(dev_infos: Iterable[Any] | None, assignee: str | None = None) -> tuple[str, str]:
    """(owner, how it was found): the PR author, else the ticket assignee."""
    for info in dev_infos or []:
        if not isinstance(info, dict):
            continue
        info = info.get("development_info", info) if "development_info" in info else info
        for pr in (info or {}).get("pull_requests") or []:
            author = pr.get("author") if isinstance(pr, dict) else getattr(pr, "author", None)
            if isinstance(author, str) and author.strip():
                return author.strip(), "PR author"
    if isinstance(assignee, str) and assignee.strip():
        return assignee.strip(), "ticket assignee"
    return "the developer who owns the fix", "unidentified (no PR author or assignee) — name them before running"


# --- the rewrite --------------------------------------------------------------------------

_PAST = {"requeue": "requeued", "re-queue": "re-queued", "replay": "replayed", "backfill": "backfilled",
         "reprocess": "reprocessed", "re-process": "re-processed", "rerun": "re-ran", "re-run": "re-ran",
         "redrive": "re-drove", "re-drive": "re-drove", "retrigger": "re-triggered", "re-trigger": "re-triggered",
         "reset": "reset", "update": "updated", "delete": "deleted", "fix": "fixed", "set": "set",
         "migrate": "migrated", "restore": "restored", "insert": "inserted", "remove": "removed",
         "clean": "cleaned", "run": "ran", "resend": "re-sent", "re-send": "re-sent", "republish": "republished"}
_TAGS_RE = re.compile(r"^((?:\s*\[[^\]]*\])*)\s*(.*)$", re.S)


def observation_title(title: str, owner: str) -> str:
    """'[Smoke] Requeue the 4 stuck jobs …' → '[Smoke] Confirm <owner> requeued the 4 stuck jobs …'."""
    m = _TAGS_RE.match(title or "")
    tags, core = (m.group(1).strip(), m.group(2).strip()) if m else ("", (title or "").strip())
    if re.match(r"confirm\b", core, re.I):
        return title
    first, _, rest = core.partition(" ")
    past = _PAST.get(first.lower())
    body = f"{past} {rest}" if past else f"did this: {core[:1].lower()}{core[1:]}"
    return f"{tags + ' ' if tags else ''}Confirm {owner} {body}".strip()


def _has_count_step(steps: list[str]) -> bool:
    return any(re.search(r"\bcount\b|\bhow many\b|\ball\s+(?:the\s+)?(?:\w+\s+)?(?:records?|jobs?|rows?)\s+"
                         r"(?:that|which|with)\b|\bevery\s+(?:record|job|row)\b", s or "", re.I) for s in steps)


def _count_step(rem: dict, owner: str) -> tuple[str, bool]:
    sig = rem.get("failure_signature") if isinstance(rem.get("failure_signature"), dict) else {}
    window = rem.get("window") or ""
    win = f" in {window}" if window else " since the failure first appeared"
    query = (rem.get("count_query") or "").strip()
    message = (sig.get("message") or "").strip()
    field = (sig.get("field") or "").strip()
    if query or message:
        how = query or (f"search prod logs (read-only) for \"{message}\""
                        + (f" and group by {field}" if field else "")
                        + (f" where {field} matches {sig.get('value')}" if field and sig.get("value") else ""))
        return COUNT_STEP.format(mark=MARK, window=win, how=how), True
    return COUNT_STEP_NO_SIGNATURE.format(mark=MARK, window=win, owner=owner), False


def _record(report: dict, case: dict, section: str, action: str, reason: str, claim: str) -> None:
    report.setdefault("findings", []).append({
        "section": section, "title": (case.get("title") or "")[:140], "rule": RULE,
        "action": action, "reason": reason})
    case.setdefault("grounding_downgrades", []).append({"claim": f"rule {RULE}: {claim}"[:200], "reason": reason})


def rewrite_as_observation(case: dict, *, owner: str, owner_source: str, ticket_item: dict | None = None) -> dict:
    """Rewrite a case that writes to prod into "confirm <owner> did X" (in place). Returns what changed."""
    steps = [s for s in case.get("steps") or [] if isinstance(s, str)]
    writes = [s for s in steps if write_step(s)]
    rem = case.get("remediation") if isinstance(case.get("remediation"), dict) else {}
    rem = dict(rem)
    rem.setdefault("owner", owner)
    rem.setdefault("owner_source", owner_source)
    if writes and not rem.get("write_path"):
        rem["write_path"] = " ".join(writes)[:600]
    write_path_verified = bool(re.search(r"[\w./-]+\.\w{1,6}:\d+", rem.get("write_path_source") or ""))
    rem["write_path_verified"] = write_path_verified
    ids = rem.get("target_ids") or (ticket_item or {}).get("ids") or []
    named = rem.get("named_count") or (ticket_item or {}).get("count") or (len(ids) or None)

    new_steps: list[str] = []
    replaced = False
    for s in steps:
        if s in writes:
            if not replaced:
                new_steps.append(NOT_TESTER_STEP.format(mark=MARK, owner=owner))
                replaced = True
            continue
        new_steps.append(s)
    if not replaced and not any(MARK in s and "Not a tester step" in s for s in new_steps):
        # A remediation case with no write step left (added from the ticket, or written read-only by the
        # generator): one line says who performs it, so the tester knows not to.
        new_steps.insert(0, NOT_TESTER_STEP.format(mark=MARK, owner=owner))
    if ids and not any(MARK in s and "named record" in s for s in new_steps):
        shown = ", ".join(ids[:6]) + (f" and {len(ids) - 6} more" if len(ids) > 6 else "")
        new_steps.append(IDS_STEP.format(mark=MARK, ids=shown))
    count_added, signature_known = False, True
    if not _has_count_step(new_steps):
        step, signature_known = _count_step(rem, owner)
        new_steps.append(step)
        count_added = True
    case["steps"] = new_steps

    old_title = case.get("title") or ""
    case["title"] = observation_title(old_title, owner)
    expected = (case.get("expected") or "").strip()
    if OBSERVATION_PREFIX.format(mark=MARK) not in expected:
        cover = COVER_ALL.format(named=f"{named}" if named else "records", owner=owner)
        expected = f"{OBSERVATION_PREFIX.format(mark=MARK)} {expected}".strip()
        if cover not in expected:
            expected = f"{expected} {cover}"
        if not write_path_verified:
            expected += " " + WRITE_PATH_UNVERIFIED.format(owner=owner, what="the fields it resets or edits", mark=MARK)
        case["expected"] = expected
    case["expected_verified"] = False
    case.pop("expected_source", None)
    pre = case.get("preconditions") or ""
    dep = DEPENDS_PRECONDITION.format(mark=MARK, owner=owner)
    if dep not in pre:
        case["preconditions"] = f"{dep} {pre}".strip()
    case["credentials"] = READ_ONLY_CREDENTIALS.format(mark=MARK, owner=owner)
    case["remediation_owner"] = owner
    case["depends_on_deploy_check"] = True
    case["observation_only"] = True
    case.setdefault("verification_channel", "outside_ui")
    case.setdefault("surface", "manual_only")
    case["how_to_verify"] = ("Read-only evidence only: prod log lines for the named ids and the counted records, "
                             f"each record's status read without changing it, and {owner}'s ticket/PR comment "
                             "saying when the change ran.")
    if not signature_known:
        rem["failure_signature_unverified"] = True
    case["remediation"] = rem
    return {"title_before": old_title, "write_steps": writes, "count_added": count_added,
            "signature_known": signature_known, "write_path_verified": write_path_verified}


def _cases(test_plan: Any):
    for section in CASE_SECTIONS:
        for i, case in enumerate(getattr(test_plan, section, None) or []):
            if isinstance(case, dict):
                yield section, i, case


def _env_text(case: dict) -> str:
    return " ".join(str(case.get(k) or "") for k in ("environment", "credentials", "preconditions"))


def _mentions(case: dict, item: dict) -> bool:
    text = " ".join([case.get("title") or ""] + [s for s in case.get("steps") or [] if isinstance(s, str)])
    if isinstance(case.get("remediation"), dict):
        return True
    return bool(_verbs(item["text"]) & _verbs(text)) or any(i in text for i in item.get("ids") or [] if len(i) > 6)


def check_prod_remediation(test_plan: Any, report: dict, ticket: dict | None = None) -> int:
    """Rule AT. ``ticket``: {"description", "comments", "dev_infos", "assignee"}. Returns cases changed."""
    ticket = ticket or {}
    owner, owner_source = find_owner(ticket.get("dev_infos"), ticket.get("assignee"))
    items = find_remediations(ticket.get("description"), ticket.get("comments"))
    changed = 0
    for section, i, case in _cases(test_plan):
        steps = [s for s in case.get("steps") or [] if isinstance(s, str)]
        writes = [s for s in steps if write_step(s)]
        declared = isinstance(case.get("remediation"), dict)
        if not writes and not (declared and not case.get("observation_only")):
            continue
        prod_env = is_prod_env(case.get("environment"))
        env_unknown = not (case.get("environment") or "").strip()
        prod_named = any(_names_prod(s) for s in writes) or _names_prod(_env_text(case)) and env_unknown
        if not (prod_env or prod_named or declared):
            continue
        item = next((it for it in items if _mentions(case, it)), None)
        what = rewrite_as_observation(case, owner=owner, owner_source=owner_source, ticket_item=item)
        changed += 1
        why = ("environment is prod" if prod_env else
               "the step names a prod datastore and the environment is not stated" if prod_named else
               "the generator declared it a remediation")
        _record(report, case, section, "fixed",
                f"{len(what['write_steps'])} prod write step(s) ({why}) made an observation case for "
                f"{owner} ({owner_source}); "
                + ("count-all-affected step added; " if what["count_added"] else "")
                + ("failure signature not identified; " if not what["signature_known"] else "")
                + ("write path unverified" if not what["write_path_verified"] else "write path cited"),
                f"prod write steps → confirm {owner} did it")
    # A remediation the ticket names that no case covers: add the observation case.
    added = []
    for item in items:
        if any(_mentions(c, item) for _, _, c in _cases(test_plan)):
            continue
        case = {"title": item["text"].rstrip(".")[:160], "priority": "high",
                "steps": [], "expected": "The remediation is done for every affected record.",
                "surface": "manual_only", "environment": "prod (read-only)",
                "source_comment_ids": [item["source"].split()[-1]] if item["source"].startswith("comment ") else [],
                "grounded_in": [f"ticket:{item['source']}"], "covers_acs": []}
        rewrite_as_observation(case, owner=owner, owner_source=owner_source, ticket_item=item)
        if getattr(test_plan, "integration_tests", None) is None:
            test_plan.integration_tests = []
        test_plan.integration_tests.append(case)
        added.append(case["title"])
        _record(report, case, "integration_tests", "fixed",
                f"the {item['source']} names a prod remediation (\"{item['text'][:120]}\") and no case covered it; "
                f"added a read-only observation case for {owner} ({owner_source})",
                "remediation added as an observation case")
        changed += 1
    if items or changed:
        report.setdefault("prod_remediation", {}).update(
            {"owner": owner, "owner_source": owner_source, "ticket_items": [it["text"] for it in items],
             "cases_changed": changed, "cases_added": added})
    return changed
