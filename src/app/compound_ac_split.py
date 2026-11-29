"""One case per action: a compound AC never collapses into one test case.

An AC bullet like "User can add, edit, or delete a contact" or "A calculation
being created, updated, or deleted is captured" names several actions, each
with its own steps and its own way to fail. The generator kept writing ONE
case that walked through all of them ("Create, update and delete are each
logged"), and nothing downstream objected:

* the prompt said "a separate case, or one parameterized case with a row per
  action", so a single case listing every action read as compliant;
* the coverage check joined the text of every covering case into one blob and
  asked only whether each action word appeared somewhere in it — so one case
  naming all three actions passed, the same as three cases;
* base-form verb lists ("add, edit, or delete") were not recognised as
  compound at all (``description_analyzer`` only knew -ed/-ing forms), so the
  most common AC shape got no annotation and no check.

A tester running that one case reports one verdict for three behaviours. When
"delete" is broken the case fails and the other two look broken with it — or
the tester checks the first two, the case reads as done, and delete ships
untested (SK-2290 dropped "deleted" the same way at the bullet level).

What this module does
---------------------
``match_actions`` assigns each enumerated action to a DISTINCT covering case
(maximum bipartite matching on stem mentions). An action no case mentions is
``missing`` (as before); an action that is mentioned only inside a case
already assigned to another action is ``collapsed``.

``split_collapsed_cases`` sends each collapsed case to one model call that
rewrites it as one case per action. Code, not the model, decides whether the
answer is used: the original is replaced only when every action it held comes
back as its own case that names that action. Anything short of that keeps the
original case untouched and says so in the record — a split that lost an
action would turn "collapsed" into "dropped". A case QA already passed (by
title) is never split: a recorded result keeps describing the case it was
recorded on.

Runs before the critics, like ``code_exploration.repair_dropped_findings``,
so the split cases are checked like any other case. ``compute_ac_coverage``
calls ``match_actions`` too, so whatever the split could not fix is reported
as ``collapsed_actions`` on the AC instead of reading as covered.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Iterable

from .description_analyzer import extract_ac_action_groups

logger = logging.getLogger(__name__)

# Sections a split may rewrite. Security cases have their own persona/protocol
# split rule (security_surfaces.audit_persona_split) and are only reported.
SPLIT_SECTIONS = ("happy_path", "edge_cases", "integration_tests")
# Every section that can carry covers_acs, in compute_ac_coverage's order.
COVERAGE_SECTIONS = SPLIT_SECTIONS + ("security_negative_tests",)

# A split never fans one case out into more than this many.
MAX_ACTIONS_PER_SPLIT = 8


# ─── matching an AC's actions to cases ────────────────────────────────────────


def facet_stem(word: str) -> str:
    """Crude morphological stem so "deleted"/"delete"/"deletion" collapse to a
    common root for facet matching. Not linguistically perfect — good enough to
    match an AC's enumerated action verb against the wording of a test case."""
    w = re.sub(r"[^a-z]", "", word.lower())
    for suf in ("ing", "ed", "es", "s"):
        if w.endswith(suf) and len(w) - len(suf) >= 3:
            w = w[: -len(suf)]
            break
    # Collapse a doubled final consonant ("resett" → "reset") so the stem of an
    # inflected form lines up with the bare verb.
    if len(w) >= 4 and w[-1] == w[-2]:
        w = w[:-1]
    # "delete" and "deleted" share a root only once the silent e goes.
    if len(w) >= 5 and w.endswith("e"):
        w = w[:-1]
    return w


# Facets whose verbs are commonly expressed with a different root in a test
# step than in the AC ("deleted" vs "removed", "sent" vs "send/email").
FACET_SYNONYM_STEMS: dict[str, set[str]] = {
    "delet": {"delet", "remov", "destroy"},
    "remov": {"remov", "delet"},
    "sent": {"sent", "send", "email"},
    "send": {"send", "sent", "email"},
    "shar": {"shar", "send", "sent"},
    "edit": {"edit", "updat", "modif", "chang"},
    "updat": {"updat", "edit", "modif", "chang"},
    "modif": {"modif", "edit", "updat", "chang"},
}


_NOUN_ENDINGS = {"e", "ion", "ation", "al", "ment"}


def case_text_blob(case: dict) -> str:
    """Flatten every string value in a test case (title, steps, expected,
    test_data, preconditions, …) into one lowercase blob for keyword matching."""
    parts: list[str] = []

    def _walk(v):
        if isinstance(v, str):
            parts.append(v)
        elif isinstance(v, dict):
            for vv in v.values():
                _walk(vv)
        elif isinstance(v, (list, tuple)):
            for vv in v:
                _walk(vv)

    # Don't recurse into covers_acs / grounded_in — those are IDs, not behaviour.
    for key, value in case.items():
        if key in ("covers_acs", "grounded_in", "compound_split"):
            continue
        _walk(value)
    return " ".join(parts).lower()


def text_stems(text: str) -> set[str]:
    return {facet_stem(w) for w in re.findall(r"[a-z]+", text.lower())}


def facet_is_covered(facet: str, stems: set[str]) -> bool:
    """True if the AC action `facet` is mentioned in text whose word stems are
    `stems` (matched on stems, with a small synonym set)."""
    fstem = facet_stem(facet)
    if len(fstem) < 3:
        # Too short to match reliably; treat as covered to avoid noise.
        return True
    candidates = FACET_SYNONYM_STEMS.get(fstem, {fstem})
    for cand in candidates:
        for ts in stems:
            if ts == cand:
                return True
            # Nominalisations: "deletion" for "delet", "removal" for "remov".
            # Only these endings, so "address" is not "add" and "editor" is
            # not "edit"; and never a one-letter word — "a" used to match
            # every facet that starts with it.
            if len(ts) >= 3 and ts.startswith(cand) and ts[len(cand):] in _NOUN_ENDINGS:
                return True
            if len(ts) >= 3 and cand.startswith(ts) and len(cand) - len(ts) <= 1:
                return True
    return False


def _max_matching(mentions: dict[str, list[int]]) -> dict[str, int]:
    """Assign each facet a distinct case index (Kuhn's augmenting paths).
    Facets are tried in order, and each facet prefers the cases that mention
    the fewest facets, so a dedicated case is claimed before a catch-all."""
    load: dict[int, int] = {}
    for idxs in mentions.values():
        for i in idxs:
            load[i] = load.get(i, 0) + 1
    owner: dict[int, str] = {}

    def _try(facet: str, seen: set[int]) -> bool:
        for i in sorted(mentions[facet], key=lambda c: (load[c], c)):
            if i in seen:
                continue
            seen.add(i)
            if i not in owner or _try(owner[i], seen):
                owner[i] = facet
                return True
        return False

    for facet in mentions:
        _try(facet, set())
    return {facet: i for i, facet in owner.items()}


def match_actions(groups: list[list[str]], case_blobs: list[str]) -> dict:
    """Hold each enumerated action to its own case.

    ``groups`` is ``extract_ac_action_groups`` output; each group needs a
    distinct case per member (a case may serve one member of EACH group — the
    "send via email" case is both the "sent" case and the "email" case).

    Returns ``{"missing": [...], "collapsed": [{"action", "cases", "group"}],
    "assigned": [{action: case_index}, …]}`` (one assignment per group).
    ``cases`` lists the case indices that mention the collapsed action — every
    one of them already belongs to another action of the same group.
    """
    stems = [text_stems(b) for b in case_blobs]
    missing: list[str] = []
    collapsed: list[dict] = []
    assigned: list[dict[str, int]] = []
    for g, group in enumerate(groups):
        mentions = {
            f: [i for i, s in enumerate(stems) if facet_is_covered(f, s)] for f in group
        }
        missing += [f for f in group if not mentions[f]]
        matched = _max_matching({f: idxs for f, idxs in mentions.items() if idxs})
        assigned.append(matched)
        collapsed += [
            {"action": f, "cases": mentions[f], "group": g}
            for f in group
            if mentions[f] and f not in matched
        ]
    return {"missing": missing, "collapsed": collapsed, "assigned": assigned}


# ─── finding the cases to split ───────────────────────────────────────────────


def _ac_entries(tickets_data: list[dict]) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for ticket in tickets_data or []:
        key = ticket.get("ticket_key")
        for i, text in enumerate(ticket.get("acceptance_criteria") or [], 1):
            out.append((f"{key}-AC{i}", text))
    return out


def _cases_tagging(test_plan, ac_id: str) -> list[tuple[str, int, dict]]:
    refs: list[tuple[str, int, dict]] = []
    for section in COVERAGE_SECTIONS:
        for idx, case in enumerate(getattr(test_plan, section, None) or []):
            if not isinstance(case, dict):
                continue
            tags = case.get("covers_acs") or []
            if isinstance(tags, list) and any(
                isinstance(t, str) and t.strip() == ac_id for t in tags
            ):
                refs.append((section, idx, case))
    return refs


def find_collapsed_cases(
    test_plan, tickets_data: list[dict], *, protected_titles: Iterable[str] = ()
) -> tuple[list[dict], list[dict]]:
    """Cases that hold more than one action of a compound AC.

    Returns ``(jobs, skipped)``. Each job is ``{"section", "index", "case",
    "ac_id", "ac_text", "actions"}`` where ``actions`` is every action the
    split must produce a case for: the one the case is already assigned plus
    the ones collapsed into it. A case is split for at most one AC; anything
    else collapsed into it is still reported by the coverage check.
    """
    protected = {str(t).strip() for t in protected_titles if t}
    jobs: dict[tuple[str, int], dict] = {}
    skipped: list[dict] = []
    for ac_id, ac_text in _ac_entries(tickets_data):
        groups = extract_ac_action_groups(ac_text)
        if not groups:
            continue
        refs = _cases_tagging(test_plan, ac_id)
        if not refs:
            continue
        blobs = [case_text_blob(c) for _, _, c in refs]
        stems = [text_stems(b) for b in blobs]
        result = match_actions(groups, blobs)
        if not result["collapsed"]:
            continue
        extra: dict[int, list[str]] = {}
        holder: dict[int, str] = {}
        for item in result["collapsed"]:
            # Host: the covering case that mentions the most of this AC's
            # actions — the catch-all the generator wrote.
            host = max(
                item["cases"],
                key=lambda i: (sum(facet_is_covered(f, stems[i]) for g in groups for f in g), -i),
            )
            if host not in holder:
                held = [f for f, c in result["assigned"][item["group"]].items() if c == host]
                holder[host] = held[0] if held else ""
            extra.setdefault(host, []).append(item["action"])
        for i, more in extra.items():
            section, idx, case = refs[i]
            title = str(case.get("title") or "").strip()
            reason = None
            if section not in SPLIT_SECTIONS:
                reason = f"{section} cases are not split"
            elif title and title in protected:
                reason = "QA already recorded a result on this case"
            elif (section, idx) in jobs:
                reason = f"already split for {jobs[(section, idx)]['ac_id']}"
            if reason:
                skipped.append({"ac_id": ac_id, "title": title, "actions": more, "reason": reason})
                continue
            actions = ([holder[i]] if holder.get(i) else []) + more
            jobs[(section, idx)] = {
                "section": section,
                "index": idx,
                "case": case,
                "ac_id": ac_id,
                "ac_text": ac_text,
                "actions": actions[:MAX_ACTIONS_PER_SPLIT],
            }
    return list(jobs.values()), skipped


# ─── the split call ───────────────────────────────────────────────────────────


SPLIT_SYSTEM = """You split QA test cases. Each case below was written to cover an acceptance criterion that names several distinct actions, and it exercises more than one of those actions in a single case. A tester running it reports one verdict for several behaviours, so a failure in one action hides whether the others work.

Rewrite each case as exactly one case per action listed for it. Each new case:
- sets "source" to the case id (C1, C2, …) and "action" to the action it covers, spelled as listed;
- exercises ONLY that action: its own title naming the action, its own steps from the starting state to that action, and an expected result for that action alone;
- keeps the original's surface, priority, preconditions, test data, covers_acs and evidence fields wherever they still apply — never invent a control, label, value or expected result the original did not state;
- when an action needs a record the case creates in another action (delete needs a record to exist), put that record in preconditions instead of making it a step.
Never merge actions back together, and never drop an action."""


def _split_tool() -> dict:
    from .llm_client import TEST_CASE_SCHEMA  # llm_client imports description_analyzer
    case = {**TEST_CASE_SCHEMA, "properties": {
        **TEST_CASE_SCHEMA["properties"],
        "source": {"type": "string", "description": "The id of the case this one was split from (C1, C2, …)."},
        "action": {"type": "string", "description": "The one action this case covers, spelled as listed."},
    }}
    case["required"] = list(TEST_CASE_SCHEMA.get("required", [])) + ["source", "action"]
    return {
        "name": "split_cases",
        "description": "One case per action for each collapsed case.",
        "input_schema": {"type": "object", "properties": {"cases": {"type": "array", "items": case}},
                         "required": ["cases"]},
    }


def _brief(jobs: list[dict], summary: str) -> str:
    lines = [f"Ticket: {summary}", ""]
    for n, job in enumerate(jobs, 1):
        case = {k: v for k, v in job["case"].items() if k != "compound_split"}
        lines.append(f"## C{n} ({job['section']})")
        lines.append(f"Acceptance criterion {job['ac_id']}: {job['ac_text']}")
        lines.append("Split into one case per action: " + " · ".join(job["actions"]))
        lines.append("Case:")
        lines.append(json.dumps(case, ensure_ascii=False, indent=1, default=str))
        lines.append("")
    return "\n".join(lines)


async def _call_split(llm, jobs: list[dict], summary: str) -> list[dict]:
    data = await llm._post_messages(
        {
            "model": llm.model,
            "max_tokens": llm._budget(12000, thinking=4096),
            "system": SPLIT_SYSTEM,
            "messages": [{"role": "user", "content": _brief(jobs, summary)}],
            "tools": [_split_tool()],
            "tool_choice": {"type": "tool", "name": "split_cases"},
        },
        timeout=300,
        retry_timeouts=True,
    )
    block = next((b for b in data.get("content") or [] if b.get("type") == "tool_use"), None)
    cases = ((block or {}).get("input") or {}).get("cases")
    if not isinstance(cases, list):
        # An empty tool call is not "nothing to split" — it is no answer.
        raise ValueError("split_cases returned no case list")
    return [c for c in cases if isinstance(c, dict)]


def _pick_splits(job: dict, returned: list[dict]) -> tuple[list[dict] | None, str | None]:
    """One returned case per action, or (None, why) when any action is lost."""
    picked: list[dict] = []
    used: set[int] = set()
    for action in job["actions"]:
        hit = None
        for n, case in enumerate(returned):
            if n in used:
                continue
            label = str(case.get("action") or "")
            if not facet_is_covered(action, text_stems(label)):
                continue
            # The case itself must say what it does, not only its label.
            if not facet_is_covered(action, text_stems(case_text_blob(
                {k: v for k, v in case.items() if k not in ("action", "source")}
            ))):
                continue
            hit = n
            break
        if hit is None:
            return None, f"no case came back for '{action}'"
        used.add(hit)
        picked.append(returned[hit])
    return picked, None


def _finish(job: dict, new: dict) -> dict:
    original = job["case"]
    out = {k: v for k, v in new.items() if k not in ("source", "action")}
    orig_tags = [t for t in (original.get("covers_acs") or []) if isinstance(t, str)]
    tags = [t for t in (new.get("covers_acs") or []) if isinstance(t, str) and t in orig_tags]
    if job["ac_id"] not in tags:
        tags.insert(0, job["ac_id"])
    out["covers_acs"] = tags
    # Fields the split must not lose or change: where the case runs.
    for key in ("surface", "platform"):
        if key in original and key not in out:
            out[key] = original[key]
    out["compound_split"] = {
        "ac_id": job["ac_id"],
        "action": str(new.get("action") or ""),
        "original_title": str(original.get("title") or ""),
    }
    return out


async def split_collapsed_cases(
    llm, test_plan, tickets_data: list[dict], *, summary: str = "",
    protected_titles: Iterable[str] = (),
) -> dict:
    """Split every case that collapses a compound AC; return the record.

    Never raises. A failed or incomplete answer keeps the original case and is
    recorded under ``split_error`` / ``kept``, never as a clean split.
    """
    jobs, skipped = find_collapsed_cases(test_plan, tickets_data, protected_titles=protected_titles)
    record: dict = {}
    if skipped:
        record["kept"] = list(skipped)
    if not jobs:
        return record
    if not hasattr(llm, "_post_messages"):
        record["split_error"] = f"{type(llm).__name__} cannot run the split call"
        record.setdefault("kept", []).extend(
            {"ac_id": j["ac_id"], "title": j["case"].get("title", ""), "actions": j["actions"],
             "reason": "split call unavailable"} for j in jobs
        )
        return record
    try:
        returned = await _call_split(llm, jobs, summary)
    except Exception as e:
        logger.warning("could not split collapsed compound-AC cases: %s", e)
        record["split_error"] = f"{type(e).__name__}: {e}"
        record.setdefault("kept", []).extend(
            {"ac_id": j["ac_id"], "title": j["case"].get("title", ""), "actions": j["actions"],
             "reason": "split call failed"} for j in jobs
        )
        return record

    by_source: dict[str, list[dict]] = {}
    for case in returned:
        by_source.setdefault(str(case.get("source") or "").strip().upper(), []).append(case)

    replacements: dict[str, list[tuple[int, list[dict]]]] = {}
    for n, job in enumerate(jobs, 1):
        picked, why = _pick_splits(job, by_source.get(f"C{n}", []))
        title = str(job["case"].get("title") or "")
        if picked is None:
            record.setdefault("kept", []).append(
                {"ac_id": job["ac_id"], "title": title, "actions": job["actions"], "reason": why}
            )
            continue
        new_cases = [_finish(job, c) for c in picked]
        replacements.setdefault(job["section"], []).append((job["index"], new_cases))
        record.setdefault("split", []).append({
            "ac_id": job["ac_id"],
            "section": job["section"],
            "title": title,
            "actions": job["actions"],
            "into": [str(c.get("title") or "") for c in new_cases],
        })

    # Replace from the bottom of each section up so earlier indices hold.
    for section, items in replacements.items():
        rows = list(getattr(test_plan, section, None) or [])
        for idx, new_cases in sorted(items, key=lambda t: t[0], reverse=True):
            rows[idx:idx + 1] = new_cases
        setattr(test_plan, section, rows)
    if record.get("split"):
        record["cases_added"] = sum(len(s["into"]) - 1 for s in record["split"])
    return record
