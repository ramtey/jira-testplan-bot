"""Conservative, deterministic coverage check before unattended replacement.

Text similarity is not proof that an assertion survived. Preserve each old
case's executable content, including regression and security cases, or ask a
person to assess the change. This intentionally does not judge business intent.
"""
from collections import Counter
import json

from src.app.services.progress_key import CHECKLIST_KEYS


def _normalize(value):
    if isinstance(value, str):
        return " ".join(value.split())
    if isinstance(value, list):
        return [_normalize(v) for v in value]
    if isinstance(value, dict):
        return {k: _normalize(v) for k, v in value.items()}
    return value


def _cases(plan):
    for section in CHECKLIST_KEYS:
        for case in plan.get(section) or []:
            # Ignore provenance/formatting, but never ignore test instructions
            # or a change that removes a case from the manual checklist.
            content = ({k: v for k, v in case.items() if k not in (
                "id", "grounded_in", "step_grounding", "expected_source",
            )} if isinstance(case, dict) else case)
            yield json.dumps(_normalize(content), sort_keys=True), (
                case.get("title") or section if isinstance(case, dict) else str(case)
            )


def coverage_problem(old: dict, new: dict) -> str | None:
    """None only when every prior executable case is preserved one-to-one."""
    if not isinstance(old, dict) or not isinstance(new, dict):
        return "the saved plan could not be compared; review both versions before replacing"
    if old.get("shared_preconditions") and _normalize(old["shared_preconditions"]) != _normalize(new.get("shared_preconditions")):
        return "shared setup changed or is missing; review both versions before replacing"
    previous = list(_cases(old))
    if not previous:
        return "the live plan has no readable checklist; review both versions before replacing"
    available = Counter(signature for signature, _ in _cases(new))
    missing = []
    for signature, title in previous:
        if available[signature]:
            available[signature] -= 1
        else:
            missing.append(title)
    if missing:
        names = "; ".join(missing[:5])
        return (f"{len(missing)} existing test(s) changed or missing: {names}. "
                "Review both versions; restore required coverage or manually approve the replacement in the app")
    return None
