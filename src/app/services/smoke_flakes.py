"""Smoke-flake tracker (n35): one line for a repeat, not a fresh triage.

The smoke alerts channel gets the same failures again and again (the iPhone
calculate-button wait, the iPad save-folder search, the render canary). Each
alert is split into its failures, each failure is reduced to a signature
(suite, test, device, reason with the run-specific parts taken out), and every
sighting is stored. A repeat then reads:

    known flake, 4th time this week (9 in all), first seen 2026-12-04, ticket SK-3301

Input is alert TEXT, not a Slack read: the bot's Slack token can only post,
and this module never posts. Text comes from the CLI (``testplan smoke-flakes
ingest``: a pasted alert, a JSONL file of {ts, text}, or the Slack MCP's
channel dump the QA triage flow already reads) or the API
(``POST /smoke-flakes/alerts``). When a user token with channels:history is
configured, ``smoke-flakes from-slack`` reads the channel itself.

"Known flake" is either a person's mark (``smoke-flakes mark``), which always
wins, or automatic once a signature has been seen AUTO_KNOWN_COUNT times on
AUTO_KNOWN_DAYS different days within AUTO_KNOWN_WINDOW_DAYS: one bad morning
is not a flake, the same failure on three days is.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable
from urllib.parse import urlsplit

from ..repositories import smoke_flake_repository as repo

AUTO_KNOWN_COUNT = 3
AUTO_KNOWN_DAYS = 2
AUTO_KNOWN_WINDOW_DAYS = 14
WEEK = timedelta(days=7)

# --------------------------------------------------------------- parsing

# Slack mrkdwn and emoji that carry no meaning for a signature.
_EMOJI = re.compile(r":[a-z0-9_+\-]+:")
_LINK = re.compile(r"<(https?://[^|>]+)(?:\|([^>]*))?>")
_BARE_URL = re.compile(r"https?://\S+")
_SHA = re.compile(r"`?\b(?=[0-9a-f]*\d)[0-9a-f]{7,40}\b`?")
_UUID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)
_NUM = re.compile(r"\d+(?:\.\d+)?")
_SPACE = re.compile(r"\s+")
_FAIL_WORDS = re.compile(r"\b(fail(?:ed|ing|s)?|broke|did not start|error|timed? ?out|stall(?:ed)?)\b", re.I)
_PASS = re.compile(r"(:white_check_mark:|✅)|\bpassed\b.*\bgreen\b", re.I)
# "• *buyer-net-sheet* on _iPhone · iOS 17_"
_TEST_LINE = re.compile(r"^[•\-]\s*\*(?P<test>[^*]+)\*\s+on\s+_(?P<device>[^_]+)_\s*$")
# "↳ Expected ~calculate-button to become enabled within 60000ms (…)"
_REASON_LINE = re.compile(r"^(?:↳|->|=>)\s*(?P<reason>.+)$")
# The headline: "*agent-calculator mobile smoke FAILED* — canary broke …"
_SUITE = re.compile(r"\*(?P<suite>[^*]+?)\*")
# Slack MCP concise channel dump: ": text [2026-12-15 15:05:52 PST]" or ": [date]\n> quoted lines"
_DUMP_STAMP = re.compile(r"\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})(?: ([A-Z]{2,5}))?\]\s*$")
_TZ = {"PST": -8, "PDT": -7, "MST": -7, "MDT": -6, "CST": -6, "CDT": -5, "EST": -5, "EDT": -4, "UTC": 0, "GMT": 0}


@dataclass
class Failure:
    suite: str
    test: str
    device: str
    reason: str
    raw_reason: str = ""
    device_label: str = ""  # as the alert wrote it, for people

    @property
    def signature(self) -> str:
        key = "|".join((self.suite, self.test, self.device, self.reason))
        return hashlib.sha1(key.encode()).hexdigest()[:12]

    @property
    def title(self) -> str:
        where = " on ".join(x for x in (self.test, self.device_label or self.device) if x)
        return f"{self.suite}: {where + ': ' if where else ''}{self.reason or 'failed'}"


@dataclass
class Alert:
    text: str
    at: datetime | None = None
    source_ref: str | None = None  # Slack ts or permalink, for dedupe
    commit: str | None = None
    failures: list[Failure] = field(default_factory=list)
    passed: bool = False


def _clean(text: str) -> str:
    text = _LINK.sub(lambda m: m.group(2) or m.group(1), text)
    text = _EMOJI.sub(" ", text)
    return text.replace("&gt;", ">").replace("&lt;", "<").replace("&amp;", "&")


def normalize_reason(text: str) -> str:
    """The reason with what changes from run to run taken out: URLs, ids,
    hashes and every number (a 30000ms wait and a 30012ms stall are one
    reason), lower-cased, cut at a Slack ellipsis, no trailing colon."""
    t = _clean(text)
    t = _BARE_URL.sub(lambda m: urlsplit(m.group()).hostname or "<url>", t)
    t = _UUID.sub("<id>", t)
    t = _SHA.sub("<sha>", t)
    t = _NUM.sub("#", t).replace("`", "")
    t = t.split("…")[0]
    t = _SPACE.sub(" ", t).strip().rstrip(":").strip()
    return t.lower()


def _device(text: str) -> str:
    """'iPhone · iOS 17' -> 'iphone · ios #': the OS version is a number like any other."""
    return normalize_reason(text)


def _suite(headline: str) -> str:
    m = _SUITE.search(headline)
    s = m.group("suite") if m else headline
    s = re.sub(r"\b(FAILED|failed|passed|did not start)\b", "", s)
    return _SPACE.sub(" ", s).strip(" —-").lower()


def parse_alert(text: str, *, at: datetime | None = None, source_ref: str | None = None) -> Alert:
    """Split one alert into its failures. A passing alert has none. An alert
    that names no test (a web smoke that only links its run, a run that did
    not start) is one failure whose reason is its headline."""
    lines = [ln.strip().lstrip(">").strip() for ln in _clean(text).splitlines()]
    lines = [ln for ln in lines if ln]
    alert = Alert(text=text, at=at, source_ref=source_ref)
    if not lines:
        return alert
    headline = lines[0]
    sha = re.search(r"`([0-9a-f]{7,40})`", text)
    alert.commit = sha.group(1) if sha else None
    if _PASS.search(text) and not _FAIL_WORDS.search(headline.replace("passed", "")):
        alert.passed = True
        return alert
    suite = _suite(headline)
    test = device = label = None
    for ln in lines[1:]:
        tm = _TEST_LINE.match(ln)
        if tm:
            test, label = tm.group("test").strip(), tm.group("device").strip()
            device = _device(label)
            continue
        rm = _REASON_LINE.match(ln)
        if rm and test:
            raw = rm.group("reason").strip()
            alert.failures.append(Failure(suite, test, device or "", normalize_reason(raw), raw, label or ""))
            test = device = label = None
    if test:  # a test line with no reason line under it
        alert.failures.append(Failure(suite, test, device or "", "", "", label or ""))
    if not alert.failures and _FAIL_WORDS.search(headline):
        # The headline is the reason: "did not start — the trigger job failed before …".
        sm = _SUITE.search(headline)
        after = headline[sm.end():] if sm else headline
        rest = after.split("—", 1)[1] if "—" in after else after
        extra = " ".join(ln for ln in lines[1:] if _FAIL_WORDS.search(ln))
        reason = normalize_reason(f"{rest} {extra}".strip())
        kind = "did not start" if "did not start" in headline.lower() else "failed"
        alert.failures.append(Failure(suite, "", "", f"{kind}: {reason}" if reason else kind, headline))
    return alert


def _stamp(date_s: str, tz: str | None) -> datetime:
    naive = datetime.strptime(date_s, "%Y-%m-%d %H:%M:%S")
    return naive.replace(tzinfo=timezone(timedelta(hours=_TZ.get(tz or "UTC", 0)))).astimezone(timezone.utc)


def parse_channel_dump(text: str) -> list[Alert]:
    """Alerts from a Slack MCP channel read (concise format), oldest first.

    Two message shapes: ``: one-line text [YYYY-MM-DD HH:MM:SS TZ]`` and
    ``: [YYYY-MM-DD HH:MM:SS TZ]`` followed by ``> quoted`` lines."""
    alerts: list[Alert] = []
    cur: list[str] | None = None
    cur_at: datetime | None = None

    def flush():
        if cur:
            body = "\n".join(cur).strip()
            if body:
                ref = f"dump:{cur_at.isoformat() if cur_at else ''}:{hashlib.sha1(body.encode()).hexdigest()[:8]}"
                alerts.append(parse_alert(body, at=cur_at, source_ref=ref))

    for raw in text.splitlines():
        line = raw.rstrip()
        if line.startswith(": "):
            flush()
            body = line[2:]
            m = _DUMP_STAMP.search(body)
            cur_at = _stamp(m.group(1), m.group(2)) if m else None
            body = _DUMP_STAMP.sub("", body).strip()
            cur = [body] if body else []
        elif cur is not None and line.startswith(">"):
            cur.append(line[1:].lstrip())
        elif cur is not None and line.strip() and not line.startswith(("Channel:", "#")):
            cur.append(line)
    flush()
    return sorted(alerts, key=lambda a: a.at or datetime.min.replace(tzinfo=timezone.utc))


# --------------------------------------------------------------- store + lines


def _ordinal(n: int) -> str:
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def is_known(doc: dict, events_at: Iterable[datetime], now: datetime) -> tuple[bool, str]:
    """(known, why). A person's mark wins either way."""
    if doc.get("known") is True:
        return True, "marked"
    if doc.get("known") is False:
        return False, "marked not a flake"
    recent = [t for t in events_at if t >= now - timedelta(days=AUTO_KNOWN_WINDOW_DAYS)]
    days = {t.date() for t in recent}
    if len(recent) >= AUTO_KNOWN_COUNT and len(days) >= AUTO_KNOWN_DAYS:
        return True, f"seen {len(recent)} times on {len(days)} days in {AUTO_KNOWN_WINDOW_DAYS} days"
    return False, ""


def describe(doc: dict, events_at: list[datetime], now: datetime) -> dict:
    """The signature's standing and its one line."""
    events_at = sorted(_aware(t) for t in events_at)
    week = [t for t in events_at if t >= now - WEEK]
    known, why = is_known(doc, events_at, now)
    first = _aware(doc.get("first_seen") or (events_at[0] if events_at else now))
    total = len(events_at)
    nth_week = f"{_ordinal(len(week))} time this week" if week else "not seen this week"
    tail = f"first seen {first:%Y-%m-%d}"
    if doc.get("ticket"):
        tail += f", ticket {doc['ticket']}"
    if known:
        line = f"known flake, {nth_week} ({total} in all), {tail}"
    elif total <= 1:
        line = f"new failure signature, {tail}: triage it"
    else:
        line = f"repeat, not yet a known flake: {nth_week} ({total} in all), {tail}"
    if doc.get("note"):
        line += f" — {doc['note']}"
    return {"signature": doc["_id"], "title": doc.get("title"), "known": known, "known_why": why,
            "this_week": len(week), "total": total, "first_seen": first.isoformat(),
            "last_seen": _aware(events_at[-1]).isoformat() if events_at else None,
            "ticket": doc.get("ticket"), "note": doc.get("note"), "line": line}


def _aware(t: datetime) -> datetime:
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def ingest(db, alerts: list[Alert], *, source: str, save: bool = True,
                 now: datetime | None = None) -> list[dict]:
    """Record every failure of every alert and return one line per failure.

    An alert seen before (same source_ref) is not counted twice. With
    save=False nothing is written and the lines say what WOULD be stored."""
    now = now or _now()
    out: list[dict] = []
    for alert in alerts:
        at = _aware(alert.at or now)
        for f in alert.failures:
            sig = f.signature
            ref = alert.source_ref or f"text:{hashlib.sha1(alert.text.encode()).hexdigest()[:12]}:{at:%Y%m%d%H%M}"
            event = {"_id": f"{sig}|{ref}", "signature": sig, "at": at, "source": source,
                     "source_ref": ref, "commit": alert.commit, "raw_reason": f.raw_reason[:500]}
            doc = await repo.get_signature(db, sig)
            if save:
                new = await repo.add_event(db, event)
                doc = await repo.upsert_signature(db, sig, {
                    "suite": f.suite, "test": f.test, "device": f.device, "reason": f.reason,
                    "title": f.title, "sample": f.raw_reason[:500] or alert.text[:500]}, at=at)
                times = await repo.event_times(db, sig)
            else:
                times = (await repo.event_times(db, sig)) if doc else []
                new = not any(e == at for e in times)
                if new:
                    times = times + [at]
                doc = doc or {"_id": sig, "title": f.title, "first_seen": at}
            # As of this alert: a history fed in bulk reads as it would have live.
            row = describe(doc, [t for t in times if t <= at], at)
            row["duplicate"] = not new
            row["at"] = at.isoformat()
            out.append(row)
    return out


async def top(db, *, days: int = 14, limit: int = 20, now: datetime | None = None,
              known_only: bool = False) -> list[dict]:
    """Signatures seen in the last `days`, most sightings first."""
    now = now or _now()
    counts = await repo.counts_since(db, now - timedelta(days=days))
    rows = []
    for sig, n in sorted(counts.items(), key=lambda kv: -kv[1]):
        doc = await repo.get_signature(db, sig)
        if not doc:
            continue
        row = describe(doc, await repo.event_times(db, sig), now)
        row["in_window"] = n
        if known_only and not row["known"]:
            continue
        rows.append(row)
    rows.sort(key=lambda r: (r["in_window"], r["last_seen"] or ""), reverse=True)
    return rows[:limit]


async def mark(db, signature: str, *, known: bool | None, ticket: str | None = None,
               note: str | None = None) -> dict | None:
    """A person's call on a signature (prefix of 4+ characters accepted)."""
    doc = await repo.find_signature(db, signature)
    if not doc:
        return None
    changes: dict[str, Any] = {"known": known}
    if ticket is not None:
        changes["ticket"] = ticket.upper() or None
    if note is not None:
        changes["note"] = note or None
    await repo.set_fields(db, doc["_id"], changes)
    doc = await repo.get_signature(db, doc["_id"])
    return describe(doc, await repo.event_times(db, doc["_id"]), _now())
