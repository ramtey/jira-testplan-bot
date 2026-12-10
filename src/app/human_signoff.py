"""Hand-testing attestations for the local QA operator."""

from fastapi import HTTPException, Request

from .config import settings
from .db.base import utcnow


def record_attestation(source: str) -> dict[str, str]:
    return {
        "by": settings.human_tested_by,
        "at": utcnow().isoformat(),
        "source": source,
    }


def browser_attestation(request: Request, opted_in: bool, *, source: str) -> dict[str, str] | None:
    if opted_in is not True:
        return None
    # This is a single-operator app. Browser-provided metadata and the
    # configured UI origin distinguish its forms from the runner/CLI APIs.
    if (request.headers.get("origin") not in settings.frontend_origins
            or request.headers.get("sec-fetch-mode") not in {"cors", "same-origin"}):
        raise HTTPException(403, "Hand-testing must be confirmed in the sign-off form.")
    return record_attestation(source)


def append_attestation(summary: str | None, attestation: dict[str, str]) -> str:
    line = f"Hand-tested by {attestation['by']}"
    if summary and line not in summary.splitlines():
        return f"{summary.rstrip()}\n\n{line}"
    return summary or line
