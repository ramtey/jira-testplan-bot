"""Strip credentials from anything written as UAT evidence.

Evidence files (the http_request records, the results spool, the web
recorder's timing file) are read by people and attached to tickets, so a
signed URL or a token in them is a leak. Every writer passes its record
through :func:`redact` first. The JavaScript twin is
``agents/qa-runner/scripts/redact.cjs``; both are tested against the same
vectors in ``tests/fixtures/evidence_redaction_cases.json``.

What goes:
  - query values of X-Amz-* (presigned S3: Signature, Credential, Date…),
    signature/sig, _sspToken and OAuth access/id/refresh tokens
  - X-Amz-Security-Token / X-Amz-Signature / X-Amz-Credential, _sspToken and
    OAuth token values in any ``name=value`` / ``name: value`` / JSON form
  - Authorization / Proxy-Authorization credentials (the scheme stays) and
    ``Bearer <token>``
  - JWTs, and KEY20…-style API keys
  - the whole value of a secret-named key in a dict (Authorization, Cookie,
    Set-Cookie, X-Api-Key, X-Amz-Security-Token, _sspToken…)

Request ids and other X-Amz-* response headers stay: they are evidence.
"""

from __future__ import annotations

import re
from typing import Any

MASK = "REDACTED"

_SECRET_KEY = re.compile(
    r"^(authorization|proxy-authorization|cookie|set-cookie|x-api-key|x-amz-security-token|_ssptoken|"
    r"access_token|id_token|refresh_token)$", re.I)
_ALREADY = (None, "", MASK, "<redacted>")

_PATTERNS: list[tuple[re.Pattern[str], Any]] = [
    # query parameters: ?X-Amz-Signature=…&sig=…#access_token=…
    (re.compile(r"(?i)([?&;#](?:x-amz-[a-z0-9-]+|signature|sig|_ssptoken|access_token|id_token|refresh_token)=)"
                r"(?!REDACTED\b)([^\s\"'&;#<>\\]+)"),
     r"\1" + MASK),
    # unambiguous names in any name=value / name: value / "name": "value" form
    (re.compile(r"(?i)(?<![A-Za-z0-9_-])(x-amz-security-token|x-amz-signature|x-amz-credential|_ssptoken|"
                r"access_token|id_token|refresh_token)(?![A-Za-z0-9_-])(\"?\s*[:=]\s*\"?)(?!REDACTED\b)"
                r"([^\s\"'&;,<>}\]\\]+)"),
     r"\1\2" + MASK),
    # Authorization: [scheme] credential (the scheme stays)
    (re.compile(r"(?i)(?<![A-Za-z0-9_-])((?:proxy-)?authorization\"?\s*[:=]\s*\"?)"
                r"(?:(bearer|basic|token|digest)\s+)?(?!REDACTED\b)([^\s\"',;}<>\\]{8,})"),
     lambda m: m.group(1) + (m.group(2) + " " if m.group(2) else "") + MASK),
    # Bearer <token> anywhere (prose like "Bearer token for user A" is too short to match)
    (re.compile(r"(?i)\b(bearer)\s+(?!REDACTED\b)[A-Za-z0-9._~+/-]{16,}=*"), r"\1 " + MASK),
    # JWTs
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"), MASK),
    # KEY20…-style keys (KEY + a 20xx date stamp + random tail)
    (re.compile(r"\bKEY20[A-Za-z0-9_-]{8,}"), MASK),
]


def redact_text(text: str) -> str:
    for pattern, repl in _PATTERNS:
        text = pattern.sub(repl, text)
    return text


def redact(value: Any) -> Any:
    """A copy of ``value`` (str, dict, list, nested) with credentials masked."""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return {k: (MASK if isinstance(k, str) and _SECRET_KEY.match(k) and v not in _ALREADY
                    else redact(v)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(v) for v in value]
    return value
