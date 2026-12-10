"""Hand-testing attestations: whoever checks the sign-off box is named."""

import re

from fastapi import HTTPException, Request

from .config import settings
from .db.base import utcnow

MAX_NAME_LENGTH = 100


def clean_tested_by(value: object) -> str | None:
    """A single-line display name, or None when nobody was named.

    The name lands in a Jira comment line, so line breaks and runs of
    whitespace are collapsed rather than trusted.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("Tested by must be text.")
    name = re.sub(r"\s+", " ", value).strip()
    if len(name) > MAX_NAME_LENGTH:
        raise ValueError(f"Tested by must be {MAX_NAME_LENGTH} characters or fewer.")
    return name or None


def record_attestation(source: str, *, by: str | None = None,
                       by_account_id: str | None = None,
                       origin: str | None = None) -> dict[str, str | None]:
    """The audit record: who was named, when, and which request asked."""
    return {
        "by": clean_tested_by(by),
        "by_account_id": by_account_id or None,
        "at": utcnow().isoformat(),
        "source": source,
        "origin": origin,
    }


def browser_attestation(request: Request, opted_in: bool, *, source: str,
                        by: str | None = None,
                        by_account_id: str | None = None) -> dict[str, str | None] | None:
    if opted_in is not True:
        return None
    # This is a single-operator app. Browser-provided metadata and the
    # configured UI origin distinguish its forms from the runner/CLI APIs.
    origin = request.headers.get("origin")
    if (origin not in settings.frontend_origins
            or request.headers.get("sec-fetch-mode") not in {"cors", "same-origin"}):
        raise HTTPException(403, "Hand-testing must be confirmed in the sign-off form.")
    return record_attestation(source, by=by, by_account_id=by_account_id, origin=origin)


def attestation_line(attestation: dict[str, str | None]) -> str:
    by = clean_tested_by(attestation.get("by"))
    return f"Hand-tested by {by}" if by else "Hand-tested"


def append_attestation(summary: str | None, attestation: dict[str, str | None]) -> str:
    line = attestation_line(attestation)
    if summary and line not in summary.splitlines():
        return f"{summary.rstrip()}\n\n{line}"
    return summary or line
