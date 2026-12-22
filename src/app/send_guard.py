"""The send guard: refuse a request that could email or text a real person.

A runner testing an e-signature or messaging API must never send an
envelope, resend an invitation, fire a reminder, mint a signing session or a
verification code, or cancel/correct something its signers are told about.
Those reach real inboxes and phones, and no test result is worth that. This
module is the one place that decides, before a request leaves the machine,
whether it could.

It is a floor, not a list of the routes one API happens to have: a path is
read segment by segment, so ``/envelopes/{id}/send``, ``/v2/sendReminder`` and
``/signers/{id}/sign-now`` are all caught without naming the product. A team
adds its own patterns on top (``extra``); nothing can take the floor away.

Three rules, each enough on its own:

1. **Action segments, any method.** A path segment that *is* a notify action
   (``send``, ``resend``, ``remind``, ``notify``, ``sign-now``, ``in-person``,
   ``signingSession``, ``emails``...) is refused even on a GET: an API that
   sends on a GET is a bug the guard must not find the hard way.
2. **Notify words, write methods.** Any method but GET/HEAD/OPTIONS whose path
   contains a notify word anywhere (``send``, ``remind``, ``email``,
   ``notif``, ``sms``, ``invite``, ``cancel``, ``correct``, ``void``,
   ``share``, ``signer``...). Cancelling or correcting a sent envelope emails
   its signers; sharing emails the person shared with.
3. **Notify switches in the query.** A query parameter named like a notify
   switch (``sendEmail``, ``notify``, ``sendNotification``) with any value but
   false/0/no.

The guard is method-aware but not role-aware on purpose: an anonymous POST to
a send route is refused too. "It will be rejected for lack of a token" is the
very thing a "must be refused" check is testing; if the API failed open, the
request would have sent.

``agents/qa-runner/scripts/send-guard.cjs`` is the same guard for the in-page
executor. ``tests/fixtures/send_guard_cases.json`` holds the cases both must
agree on, and a test checks the two floors are identical.
"""

from __future__ import annotations

import re
import urllib.parse
from typing import Iterable

READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

# Rule 1: a path segment equal to one of these (case-insensitive, with -, _
# and . removed) is a notify action whatever the method.
ACTION_SEGMENTS = (
    "send", "resend", "sendnow", "sendall", "sendreminder", "sendreminders", "remind", "reminders:send",
    "notify", "notification", "notifications", "emails", "sendemail", "sendemails", "sms", "text",
    "invite", "invites", "invitation", "invitations", "signnow", "inperson", "inpersonsession",
    "inpersonverificationcode", "verificationcode", "signingsession", "signersession", "signertoken",
    "deliver", "dispatch", "publish", "broadcast",
)

# Rule 2: any of these anywhere in the (lower-cased) path of a write.
NOTIFY_WORDS = (
    "send", "remind", "email", "notif", "sms", "text-message", "textmessage", "invite", "invitation",
    "signnow", "sign-now", "inperson", "in-person", "signingsession", "verificationcode", "signertoken",
    "cancel", "correct", "void", "share", "signer", "recipient", "deliver", "dispatch", "publish",
)

# Rule 3: query switches.
_QUERY_SWITCH = re.compile(r"(?i)^(send|notify|email|sms|remind)[a-z_]*$|notif|sendemail|sendnotification")
_FALSE_VALUES = frozenset({"", "false", "0", "no", "off", "none"})

# The words a test sees when it compares the two guards.
FLOOR = {"action_segments": list(ACTION_SEGMENTS), "notify_words": list(NOTIFY_WORDS),
         "query_switch": _QUERY_SWITCH.pattern, "read_methods": sorted(READ_METHODS)}


def _norm(segment: str) -> str:
    return re.sub(r"[-_.]", "", urllib.parse.unquote(segment).lower())


def refusal(method: str, url: str, extra: Iterable[str] = ()) -> str | None:
    """Why ``method url`` could notify a real person, or None when it cannot.

    ``url`` may be absolute or a path (with or without a query). ``extra`` are
    team regexes, matched case-insensitively against the path; each one only
    adds refusals. An extra pattern that is not a valid regex refuses every
    request: a typo must never switch the guard off.
    """
    method = (method or "GET").upper()
    parsed = urllib.parse.urlsplit(url or "")
    path = parsed.path or ""
    lowered = urllib.parse.unquote(path).lower()
    segments = [s for s in path.split("/") if s]

    actions = {_norm(a) for a in ACTION_SEGMENTS}
    for seg in segments:
        if _norm(seg) in actions:
            return f"send guard: path segment {seg!r} is a notify action ({method} {path})"

    if method not in READ_METHODS:
        squashed = re.sub(r"[-_.]", "", lowered)
        for word in NOTIFY_WORDS:
            w = word.lower()
            if w in lowered or re.sub(r"[-_.]", "", w) in squashed:
                return (f"send guard: {method} on a path with {word!r} in it could notify someone "
                        f"({method} {path})")

    for key, value in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True):
        if _QUERY_SWITCH.search(key) and value.strip().lower() not in _FALSE_VALUES:
            return f"send guard: query switch {key}={value} could notify someone"

    for pattern in extra or ():
        try:
            if re.search(pattern, path, re.I):
                return f"send guard: path matches the configured pattern {pattern!r} ({method} {path})"
        except re.error:
            return f"send guard: configured pattern {pattern!r} is not a valid regex, so every request is refused"
    return None
