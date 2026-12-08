"""Conservative, deterministic coverage check before unattended replacement.

Text similarity is not proof that an assertion survived. Preserve each old
case's executable content, including regression and security cases, or ask a
person to assess the change. This intentionally does not judge business intent.

What a hold has to say
----------------------
A regeneration rewrites every case. The model rewords each one with the
previous plan in front of it (``plan_revision``), and code adds rule
annotations to steps and expected results (rules P, Q, AI and AQ, plus deploy
checks). The first version compared JSON signatures in bulk and named whatever
failed as "changed or missing". On SK-2721 (plan 601 to plan 881, after two
rework PRs) that was all 40 cases. The five it named were all still in v2 under
the same titles. The two cases v2 really did take off the checklist were not
among the five named. A hold that cannot point a reviewer at the loss is not a
review.

So each live case is first matched by identity, with the matcher the progress
remap uses (``plan_revision.map_case_ids``). It pairs cases one to one, best
pair first, across sections. Each case then lands in exactly one group:

* **missing.** Nothing in the new plan has matching wording, or only a weak
  match does.
* **left the manual checklist.** A manual case now sits under needs-spec, code
  review, pre-existing behaviour, low-confidence regression, or unit-covered
  only. A tester following Jira would stop running it. A case that was already
  unit-covered in the live plan, so not a manual test, may move to code review.
* **lost an assertion.** The counterpart has no steps and no expected result,
  or a live request case named a status (401, FORBIDDEN, …) that the counterpart
  no longer names. This applies only to request cases. Elsewhere a status is
  often an aside about the mechanism, and SK-2721's edge_cases:0 tripped on one.
* **reworded.** It is the same test, but its executable content changed. This
  still holds the post. Measured on SK-2721 and SK-3180, word overlap cannot
  tell a reworded assertion from a weakened one: intact pairs scored as low as
  0.22. So deciding that rewording is safe is a judgement for a person, not for
  this check.

Moving and renumbering an unchanged case is free, as before.
"""
from __future__ import annotations

import json
import re
from typing import Any

from src.app.services import plan_revision
from src.app.services import progress_key as progress_key_service

_MOVED_OUT_LABEL = {
    "needs_spec": "needs spec",
    "code_review": "code review",
    "pre_existing": "pre-existing behaviour",
    "low_confidence": "low-confidence regression",
}

# Status names a tester grades against, each mapped to one canonical code so
# "UNAUTHORIZED" and "401" count as the same assertion.
_STATUS_WORDS = {
    "BAD_REQUEST": "400", "UNAUTHORIZED": "401", "FORBIDDEN": "403", "NOT_FOUND": "404",
    "CONFLICT": "409", "UNPROCESSABLE_CONTENT": "422", "TOO_MANY_REQUESTS": "429",
    "INTERNAL_SERVER_ERROR": "500", "BAD_GATEWAY": "502", "SERVICE_UNAVAILABLE": "503",
}
_STATUS_RE = re.compile(
    r"\b(" + "|".join(_STATUS_WORDS) + "|" + "|".join(sorted(set(_STATUS_WORDS.values()))) + r")\b"
)
# Provenance and formatting, not test instructions.
_NOT_CONTENT = ("id", "grounded_in", "step_grounding", "expected_source")


def _normalize(value):
    if isinstance(value, str):
        return " ".join(value.split())
    if isinstance(value, list):
        return [_normalize(v) for v in value]
    if isinstance(value, dict):
        return {k: _normalize(v) for k, v in value.items()}
    return value


def _signature(case: Any) -> str:
    content = ({k: v for k, v in case.items() if k not in _NOT_CONTENT}
               if isinstance(case, dict) else case)
    return json.dumps(_normalize(content), sort_keys=True)


def _text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return " ".join(_text(v) for v in value)
    if isinstance(value, dict):
        return " ".join(_text(v) for v in value.values())
    return ""


def _statuses(text: str) -> set[str]:
    return {_STATUS_WORDS.get(m, m) for m in _STATUS_RE.findall(text or "")}


def _assertion_dropped(old: Any, new: Any) -> str | None:
    if isinstance(old, str):
        return None if isinstance(new, str) and new.strip() else "the new line is empty"
    if not isinstance(old, dict) or not isinstance(new, dict):
        return "the new case could not be read"
    if not (_text(new.get("steps")).strip()
            or _text(new.get("expected") or new.get("expected_result")).strip()):
        return "no steps or expected result"
    if not old.get("request"):
        return None
    lost = _statuses(_text(old.get("expected") or old.get("expected_result"))) - _statuses(
        " ".join(_text(new.get(k)) for k in ("title", "steps", "expected", "expected_result", "request"))
    )
    return f"no longer names {', '.join(sorted(lost))}" if lost else None


def _short(title: str, limit: int = 90) -> str:
    title = " ".join(title.split())
    return title if len(title) <= limit else title[: limit - 1] + "…"


def _summary(label: str, items: list[tuple[str, str]], limit: int = 5) -> str:
    named = "; ".join(f"{title} ({why})" for title, why in items[:limit])
    more = f"; and {len(items) - limit} more" if len(items) > limit else ""
    return f"{len(items)} {label}: {named}{more}"


def coverage_problem(old: dict, new: dict) -> str | None:
    """None only when every prior executable case is preserved one-to-one."""
    if not isinstance(old, dict) or not isinstance(new, dict):
        return "the saved plan could not be compared; review both versions before replacing"
    setup = None
    if old.get("shared_preconditions"):
        if not new.get("shared_preconditions"):
            setup = "shared setup is missing from the new version"
        elif _normalize(old["shared_preconditions"]) != _normalize(new["shared_preconditions"]):
            setup = "shared setup was reworded"
    old_cases = {cid: (meta, item) for cid, meta, item in progress_key_service.cases_with_items(old)}
    if not old_cases:
        return "the live plan has no readable checklist; review both versions before replacing"
    new_items = {cid: item for cid, _meta, item in progress_key_service.cases_with_items(new)}

    groups: dict[str, list[tuple[str, str]]] = {
        "missing": [], "left": [], "weakened": [], "reworded": [],
    }
    for m in plan_revision.map_case_ids(old, new):
        meta, item = old_cases[m["from"]]
        title = _short(meta.get("title") or m["from"])
        was_manual = not meta.get("optional")
        to = m.get("to")
        if to is None:
            if m["status"] not in plan_revision.MOVED_OUT_STATUSES:
                groups["missing"].append((title, f"{m['from']}: no case with matching wording"))
            elif was_manual:
                label = _MOVED_OUT_LABEL.get(m["status"], m["status"])
                groups["left"].append((title, f"{m['from']} moved to {label}"))
            continue
        if not m.get("confident"):
            groups["missing"].append((title, f"{m['from']}: only a weak match, {to}"))
            continue
        if was_manual and to.startswith(progress_key_service.COVERED_KEY + ":"):
            groups["left"].append((title, f"{m['from']} is now unit-covered only"))
            continue
        target = new_items.get(to)
        if why := _assertion_dropped(item, target):
            groups["weakened"].append((title, f"{to}: {why}"))
        elif _signature(item) != _signature(target):
            groups["reworded"].append((title, m["from"] if to == m["from"] else f"{m['from']} → {to}"))

    parts = [setup] if setup else []
    for key, label, limit in (
        ("missing", "existing test(s) missing", 5),
        ("left", "left the manual checklist", 5),
        ("weakened", "lost an assertion", 5),
        ("reworded", "reworded (same test, new wording: confirm the assertion still holds)", 3),
    ):
        if groups[key]:
            parts.append(_summary(label, groups[key], limit))
    if not parts:
        return None
    return "; ".join(parts) + (". Review both versions; restore required coverage or manually "
                               "approve the replacement in the app")
