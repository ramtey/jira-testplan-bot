"""Backend checks: a case whose Expected is a server-side effect is confirmed from logs.

"The calculation is saved", "the webhook fires", "the job ran": the screen can
show a success toast while nothing reached the service. For such a case the
UAT runner confirms the effect with a bounded, read-only Loki query on the
non-production Grafana (integ / staging only) and records the query and what
it matched as evidence.

Three parts:

``derive_backend_check`` (code, at run-view time)
    Builds the hint from what the plan already has; no new model output:
    the request a case sends (``request`` / ``route_sources``) becomes a line
    filter on the service's access log, a ``signal_sources`` line on the server
    plus a quoted log text becomes a line filter on that text, and the build's
    deploy environment (``integ.integ-west``) plus the repo name become the
    stream selector. A case with no positive server-side effect gets no hint.

``check_query`` (code, in the runner's results server)
    The query a runner may record: a positive stream selector whose cluster or
    namespace is non-production, a line filter, a window of at most
    ``MAX_WINDOW_MIN`` minutes inside the last ``MAX_AGE_H`` hours.

``outcome`` / ``gate`` (code, in the results server and the backend)
    ``confirmed`` (lines matched), ``not_found`` (the service logged in the
    window, but no line matched) or ``could_not_check`` (with the reason: no
    log access, Grafana error, no stream in the window, no text to look for).
    A could-not-check is never a pass and never a failure: the case is
    ``not_run`` ``backend_unchecked`` with the reason. A case with a hint is
    not passed on the screen alone.

No database read: the only SQL datasource on the non-production Grafana is a
SQL Server connection whose user's permissions are not known to be read-only,
and Grafana passes the SQL through. Logs only, until a read-only path exists.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any

EVIDENCE_KIND = "backend_check"
OUTCOMES = ("confirmed", "not_found", "could_not_check")
NOT_RUN_CODE = "backend_unchecked"

LOKI_DATASOURCE = "grafanacloud-logs"
WINDOW_MIN = 15
MAX_WINDOW_MIN = 60
MAX_AGE_H = 24
MAX_LINES = 20

# Non-production clusters and namespaces on the NPE Grafana (integ-west,
# integ-fnf, staging-forms, dev-fnf, demo-books). Anything else is refused.
NPE_VALUE = re.compile(r"^(?:integ|staging|dev|demo)-[a-z0-9-]+$")
PROD_WORD = re.compile(r"\bprod(?:uction)?\b", re.I)
NPE_WORD = re.compile(r"\b(?:integ|staging|dev|demo|npe|qa)\b", re.I)

# --- which Expected is a positive server-side effect --------------------------------------------

_NEG = r"(?:no|not|nothing|never|none|neither|nor|without|isn't|wasn't|aren't|doesn't|didn't|won't)"
_EFFECT_RES = [
    re.compile(r"\b(?:is|are|was|were|gets?|got|been)\s+(?:then\s+|still\s+|now\s+|correctly\s+|also\s+)?"
               r"(?:saved|stored|persisted|created|inserted|recorded|queued|enqueued|published|emitted|"
               r"dispatched|delivered|written\s+to\s+(?:the\s+)?(?:db|database|table|queue|bucket))\b"
               # "was created after 2023-01-01" filters by a date; it is not an effect of the steps
               r"(?!\s+(?:after|before|since|between|on|in|by)\s+(?:\d|the\s+\d|19|20|\w+\s+\d))", re.I),
    re.compile(r"\bemails?\b[^.;]{0,40}\b(?:is\s+|are\s+|was\s+|gets\s+)?(?:sent|delivered|queued|arrives?)\b", re.I),
    re.compile(r"\bsends?\s+(?:an?\s+|the\s+)?(?:email|notification|webhook|event|message)\b", re.I),
    re.compile(r"\bwebhooks?\b[^.;]{0,40}\b(?:fires?|fired|is\s+sent|was\s+sent|delivered|called|posted)\b", re.I),
    re.compile(r"\b(?:job|cron|worker|consumer|processor)\b[^.;]{0,40}\b(?:runs|ran|starts|started|completes|"
               r"completed|picks\s+(?:it\s+)?up|processes|processed|is\s+triggered)\b", re.I),
    re.compile(r"\b(?:logs?|logged)\b[^.;]{0,20}['\"“`]", re.I),
    re.compile(r"\b(?:log\s+line|log\s+entry|in\s+the\s+(?:service|server|api|pod)\s+logs|the\s+(?:pod|server)\s+logs?)\b",
               re.I),
]
_LOG_EFFECTS = _EFFECT_RES[-2:]
_SENTENCE = re.compile(r"(?<=[.;!?])\s+")
# Past state, not an effect of the steps: "left as they were stored".
_PAST_STATE = re.compile(r"\bas\s+(?:it|they|this|that)\s+(?:was|were|is|are)\s*$", re.I)


def _effect(text: str) -> tuple[str, bool] | None:
    """(sentence, whether it is a log-line claim) for the first positive effect."""
    for sentence in _SENTENCE.split(text or ""):
        for pattern in _EFFECT_RES:
            m = pattern.search(sentence)
            if not m:
                continue
            before = sentence[:m.start()]
            # A negation in the same clause ("No calculation is stored", "was not saved").
            clause = re.split(r"[,:—]|\bbut\b|\band\b", before)[-1]
            if re.search(rf"\b{_NEG}\b", clause + " " + m.group(0), re.I):
                continue
            if _PAST_STATE.search(before + " " + m.group(0).split()[0]):
                continue
            if re.match(r"\s*(?:if|unless|whether|when)\b", clause, re.I):
                continue  # conditional: "If the calculation is created, ..." asserts nothing
            return sentence.strip(), pattern in _LOG_EFFECTS
    return None


def backend_effect(text: str) -> str | None:
    """The first sentence of ``text`` that asserts a positive server-side effect, or None.

    Negative effects ("nothing is stored", "no email arrives") are left out: a
    log query cannot show that something did not happen anywhere.
    """
    found = _effect(text)
    return found[0] if found else None


# --- the service and its log stream -------------------------------------------------------------

_CLIENT_FILE = re.compile(
    r"(?:\.(?:swift|kt|kts|java|m|mm|tsx|jsx|vue|svelte|dart)(?::|$)|(?:^|/)(?:ios|android|expo|mobile|"
    r"app/\(|ui|web|frontend|client)/|\b(?:android|ios|expo|react-native|device)\b)", re.I)


def _cluster(env: str | None) -> str | None:
    """``integ.integ-west`` -> ``integ-west`` (the deploy target's cluster)."""
    if not env:
        return None
    last = str(env).split(".")[-1].strip().lower()
    return last if NPE_VALUE.match(last) else None


def _server_build(repos: list[str], builds: list[dict]) -> tuple[str, dict] | None:
    by_repo = {b.get("repo"): b for b in builds or [] if isinstance(b, dict)}
    for repo in repos or []:
        b = by_repo.get(repo) or {}
        if (b.get("platform") or "unknown") in ("backend", "web", "unknown"):
            name = repo.split("/")[-1].lower()
            if re.search(r"(?:^|-)(?:ios|android|mobile|ui|web|frontend)(?:-|$)", name):
                continue
            return repo, b
    return None


def selector_for(repo: str, build: dict) -> tuple[str | None, str | None]:
    """(selector, reason it is missing). Production deploys get no selector."""
    container = repo.split("/")[-1].lower()
    env = str(build.get("env") or "")
    if env and PROD_WORD.search(env.replace(".", " ")) and not NPE_WORD.search(env):
        return None, f"{repo} is deployed to {env} only; backend checks read non-production logs only"
    cluster = _cluster(env)
    if cluster:
        return f'{{cluster="{cluster}", container="{container}"}}', None
    return f'{{namespace=~"integ-.+", container="{container}"}}', None


# --- what to look for ---------------------------------------------------------------------------

_PARAM = re.compile(r"\{[^}/]+\}|:[A-Za-z_]\w*|<[^>/]+>")


def _path_regex(path: str) -> str | None:
    path = (path or "").split("?")[0].strip()
    if not path.startswith("/") or len(path) < 2:
        return None
    parts = _PARAM.split(path)
    escaped = "[^/ ?]+".join(re.escape(p).replace("\\/", "/") for p in parts)
    return escaped


_READ_ROUTE = re.compile(r"(?:^|[./_-])(?:get|list|fetch|find|read|search|count)[A-Z_.-]?\w*$|/(?:get|list)$")


def _writes_only(reqs: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """For a write effect, the requests that write: a GET or a get/list route
    shows the record was read, not that it was saved. Unchanged when none write."""
    writes = [(m, p) for m, p in reqs
              if m not in ("GET", "HEAD", "OPTIONS") and not _READ_ROUTE.search(p.rstrip("/").split("/")[-1])]
    return writes or reqs


def _requests(case: dict) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    req = case.get("request")
    if isinstance(req, dict) and (req.get("route") or req.get("path")):
        out.append(((req.get("method") or "").upper(), req.get("route") or req.get("path")))
    for rs in case.get("route_sources") or []:
        if isinstance(rs, dict) and rs.get("path"):
            out.append(((rs.get("method") or "").upper(), rs["path"]))
    seen, uniq = set(), []
    for m, p in out:
        key = (m, _PARAM.sub("{}", p))
        if key not in seen:
            seen.add(key)
            uniq.append((m, p))
    return uniq


# A quote, not an apostrophe: no letter right outside either mark ("can't be imported").
_QUOTED = re.compile(r"(?<![A-Za-z])['\"“`]([^'\"”`\n]{6,120})['\"”`](?![A-Za-z])")


def _log_texts(case: dict) -> list[str]:
    """Literal log texts the plan quotes next to a log word."""
    found = []
    for field in ("expected", "how_to_verify"):
        text = str(case.get(field) or "")
        for m in re.finditer(r"\b(?:logs?|logged|warn(?:s|ing)?|line)\b[^.]{0,60}", text, re.I):
            found += [q.group(1) for q in _QUOTED.finditer(m.group(0))]
        # 'verification is off' warning / "Circuit opened" is logged
        found += [q.group(1) for q in re.finditer(_QUOTED.pattern + r"\s+(?:warning|error|log\s+line|line|"
                                                  r"(?:is\s+|are\s+)?logged)\b", text, re.I)]
    out = []
    for s in found:
        s = s.strip()
        if any(ch in s for ch in "<{|…") or "..." in s or s.lower().startswith(("http", "/")) or s in out:
            continue
        out.append(s)
    return out[:3]


def _escape_logql(s: str) -> str:
    return s.replace("\\", "\\\\").replace('"', '\\"')


def derive_backend_check(case: dict | None, *, repos: list[str] | None = None,
                         builds: list[dict] | None = None) -> dict | None:
    """The backend-check hint for one plan case, or None when its Expected names no
    positive server-side effect.

    A hint without ``logql`` has ``unavailable`` saying why; the runner records
    that case ``not_run backend_unchecked`` with the reason, never a pass.
    """
    if not isinstance(case, dict):
        return None
    if case.get("verification_channel") == "unit_test_only" or case.get("covered_by_unit_test"):
        return None
    if case.get("surface") in ("cli", "manual_only"):
        return None
    environment = str(case.get("environment") or "")
    signal = [s for s in case.get("signal_sources") or [] if isinstance(s, dict)
              and s.get("line") and not _CLIENT_FILE.search(str(s["line"]))]
    found_effect = _effect(str(case.get("expected_outcome") or "")) or _effect(str(case.get("expected") or ""))
    effect, log_claim = found_effect if found_effect else (None, False)
    if case.get("verification_channel") == "logs_or_traces" and not effect and signal:
        effect, log_claim = str(signal[0].get("claim") or "").strip() or None, True
    if not effect:
        return None
    if log_claim and not signal and case.get("surface") != "backend_http":
        return None  # a log on the device or in the browser: not in the service's logs
    if PROD_WORD.search(environment) and not NPE_WORD.search(environment):
        return {"effect": effect, "unavailable": "the case runs on production; backend checks read "
                                                 "non-production logs only"}
    found = _server_build(list(repos or []), list(builds or []))
    if not found:
        return None  # a client-only case: the service behind it is not in this ticket
    repo, build = found
    selector, why = selector_for(repo, build)
    hint: dict[str, Any] = {"effect": effect, "repo": repo, "datasource": LOKI_DATASOURCE,
                            "window_minutes": WINDOW_MIN}
    if not selector:
        return {**hint, "unavailable": why}
    filters, sources = [], []
    for method, path in _writes_only(_requests(case))[:2]:
        rx = _path_regex(path)
        if rx:
            filters.append(f"{method + ' ' if method else ''}[^ ]*{rx}")
            sources.append(f"request {method} {path}".replace("  ", " "))
    texts = _log_texts(case)
    hint["selector"] = selector
    if log_claim and not texts:
        return {**hint, "unavailable": "the plan names no quoted log text for this log line"
                + (f" (cited line: {signal[0]['line']})" if signal else "")}
    if texts and (log_claim or not filters):
        hint["logql"] = f'{selector} |= "{_escape_logql(texts[0])}"'
        hint["looks_for"] = [f"log text {t!r}" for t in texts[:1]]
    elif filters:
        rx = filters[0] if len(filters) == 1 else "(?:" + "|".join(filters) + ")"
        hint["logql"] = f'{selector} |~ "{_escape_logql(rx)}"'
        hint["looks_for"] = sources
    else:
        return {**hint, "unavailable": "the plan names no request or quoted log text for this effect"
                + (f" (cited line: {signal[0]['line']})" if signal else "")}
    if signal:
        hint["cited_lines"] = [s["line"] for s in signal[:3]]
    hint["liveness_logql"] = f"sum(count_over_time({selector}[{WINDOW_MIN}m]))"
    return hint


# --- the query a runner may record --------------------------------------------------------------

_SELECTOR = re.compile(r"^\s*\{([^}]*)\}")
_MATCHER = re.compile(r'\s*([A-Za-z_][A-Za-z0-9_]*)\s*(=~|!~|!=|=)\s*"((?:[^"\\]|\\.)*)"\s*,?')


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def check_query(logql: str, start: Any, end: Any, *, now: datetime | None = None) -> str | None:
    """Why ``logql`` over [start, end] may not be recorded, or None when it may.

    Non-production only: every cluster / namespace matcher must name an integ,
    staging, dev or demo value, and there must be at least one. Bounded: a
    line filter, a window of at most MAX_WINDOW_MIN minutes within MAX_AGE_H
    hours.
    """
    now = now or datetime.now(timezone.utc)
    m = _SELECTOR.match(logql or "")
    if not m:
        return "the query must start with a stream selector {…}"
    body, matchers, pos = m.group(1).strip(), [], 0
    while pos < len(body):
        mm = _MATCHER.match(body, pos)
        if not mm:
            return f"could not read the stream selector {{{body}}}"
        matchers.append(mm.groups())
        pos = mm.end()
    scoped = False
    for label, op, value in matchers:
        if label not in ("cluster", "namespace", "k8s_cluster_name", "k8s_namespace_name"):
            continue
        if op not in ("=", "=~"):
            return f"{label}{op}\"{value}\" is not a positive non-production matcher"
        if op == "=" and not NPE_VALUE.match(value):
            return f"{label}=\"{value}\" is not a non-production cluster or namespace (integ-, staging-, dev-, demo-)"
        if op == "=~":
            alts = [a for a in value.split("|")]
            if not all(re.match(r"^(?:integ|staging|dev|demo)-(?:\.\+|\.\*|[a-z0-9-]+(?:\.\+|\.\*)?)$", a)
                       for a in alts):
                return f"{label}=~\"{value}\" may match a production cluster or namespace"
        scoped = True
    if not scoped:
        return "the selector must name a non-production cluster or namespace (e.g. cluster=\"integ-west\")"
    if not any(op in ("=",) and label not in ("cluster", "namespace", "k8s_cluster_name", "k8s_namespace_name")
               for label, op, _ in matchers):
        return "the selector must name the service (e.g. container=\"agent-calculator\")"
    if not re.search(r"\|[=~]\s*[\"`]", logql[m.end():]):
        return "the query must filter lines (|= \"…\" or |~ \"…\")"
    s, e = _parse_time(start), _parse_time(end)
    if not s or not e:
        return "start and end must be RFC 3339 times (e.g. 2026-12-16T20:10:00Z)"
    if e <= s:
        return "end must be after start"
    if e - s > timedelta(minutes=MAX_WINDOW_MIN):
        return f"the window may be at most {MAX_WINDOW_MIN} minutes"
    if s < now - timedelta(hours=MAX_AGE_H) or e > now + timedelta(minutes=5):
        return f"the window must lie within the last {MAX_AGE_H} hours"
    return None


def outcome(*, error: str | None, stream_lines: int | None, matched: int) -> tuple[str, str | None]:
    """(confirmed | not_found | could_not_check, reason)."""
    if error:
        return "could_not_check", error
    if matched > 0:
        return "confirmed", None
    if stream_lines is None:
        return "could_not_check", ("no line matched, and whether the service logged anything in the window "
                                   "was not checked, so a wrong selector cannot be ruled out")
    if stream_lines <= 0:
        return "could_not_check", "the service logged nothing in the window: the selector or the window is wrong"
    return "not_found", None


# --- what a result may claim --------------------------------------------------------------------


def backend_items(evidence: Any) -> list[dict]:
    return [e for e in evidence or [] if isinstance(e, dict) and e.get("kind") == EVIDENCE_KIND]


def gate(status: str, evidence: Any, hint: dict | None, not_run: dict | None = None) -> str | None:
    """Why a result may not be recorded with this backend evidence, or None.

    - could_not_check is never a pass or a failure: not_run backend_unchecked.
    - not_found never backs a pass.
    - a case with a hint is not passed without a confirmed backend check.
    """
    items = backend_items(evidence)
    outcomes = {str(e.get("outcome") or "") for e in items}
    bad = outcomes - set(OUTCOMES)
    if bad:
        return f"backend_check evidence outcome must be one of {', '.join(OUTCOMES)}"
    if status in ("passed", "failed") and items and outcomes == {"could_not_check"}:
        return ("the backend check could not be made, which is neither a pass nor a failure: record "
                f"not_run {NOT_RUN_CODE} with the reason")
    if status == "passed" and "not_found" in outcomes:
        return "the backend check found no matching log line, so the case cannot pass"
    if status == "passed" and hint and "confirmed" not in outcomes:
        if hint.get("unavailable"):
            return (f"this case's Expected is a backend effect that cannot be checked here "
                    f"({hint['unavailable']}): record not_run {NOT_RUN_CODE} with that reason")
        return ("this case's Expected is a backend effect: confirm it with backend_check before passing it, "
                f"or record not_run {NOT_RUN_CODE} with the reason it could not be checked")
    return None


# --- what a log line may show in evidence -------------------------------------------------------

_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
_SECRET_KV = re.compile(
    r"(?i)(\"?\b(?:password|passwd|pwd|secret|client_secret|api[_-]?key|apikey|token|access[_-]?token|"
    r"refresh[_-]?token|session[_-]?id|cookie)\b\"?\s*[:=]\s*\"?)([^\s\"',;}&]+)")
_LONG_SECRET = re.compile(r"\b(?:sk|pk|rk|ghp|gho|xox[abpr])[-_][A-Za-z0-9_-]{16,}\b")
LINE_CHARS = 500


def scrub_line(text: Any) -> str:
    """A log line fit for evidence: emails and credential values masked, length capped.

    The results server also runs every evidence record through
    ``uat_mcp.redact`` (JWTs, bearer tokens, signed URLs).
    """
    s = str(text or "")
    s = _EMAIL.sub("<email>", s)
    s = _SECRET_KV.sub(lambda m: m.group(1) + "REDACTED", s)
    s = _LONG_SECRET.sub("REDACTED", s)
    return s if len(s) <= LINE_CHARS else s[:LINE_CHARS - 1] + "…"


# --- a backend check a gap worker made by hand (n63) --------------------------------------------
#
# A hand qa-runner (mark-gap.sh, POST /uat-runs/{id}/gap/results) has no
# record_backend_check: it reads the effect itself (a Loki line in Grafana, an
# HTTP answer, a row) and sends what it saw. The server turns that into the
# same evidence item record_backend_check gives (kind backend_check, outcome
# confirmed, text), marked ``recorded_by: worker`` with the query and the
# excerpt, so the gate, the reports and sign-off read it like a runner check.
# Strict, because nothing re-runs it: every field is required and must say
# something, and the time must fall inside the run.

WORKER_SOURCES = ("loki_log", "http_response", "api_read", "db_row")
WORKER_FIELDS = ("source", "query", "observed", "observed_at")
WORKER_MIN_QUERY = 8
WORKER_MIN_OBSERVED = 8
WORKER_QUERY_CHARS = 500
WORKER_FUTURE_SKEW = timedelta(minutes=5)
# A check observed before the run existed is not a check of this run's build,
# beyond a little slack for a worker who tested just as the run was made.
WORKER_BEFORE_RUN = timedelta(hours=1)

# Words that say "it worked" without saying what was seen. A field made only of
# these ("ok", "Verified.", "looks good", "see above", "n/a") is refused.
_FILLER = frozenset("""
ok okay k verified verify checked check confirmed confirm passed pass passes passing done yes y true
works worked working fine good great looks look looked lgtm correct correctly success successful
succeeded as expected expectedly same see above below n a na none nothing null nil tbd todo it is was
all everything the this that and x
""".split()) | {"✓", "✅", "👍"}
_WORD = re.compile(r"[a-z0-9✓✅👍]+", re.I)


def _filler(text: str) -> bool:
    words = _WORD.findall(text.lower())
    return not words or all(w in _FILLER for w in words)


def _worker_text(value: Any, field: str, min_chars: int) -> tuple[str | None, str | None]:
    if value is None:
        return None, f"backend_check.{field} is missing"
    if not isinstance(value, str):
        return None, f"backend_check.{field} must be text"
    text = value.strip()
    if not text:
        return None, f"backend_check.{field} is empty"
    if _filler(text):
        return None, (f"backend_check.{field} {text[:40]!r} says nothing that was seen: give the "
                      + ("query or endpoint you ran" if field == "query" else
                         "excerpt you observed (status code, log line or row values)"))
    if len(text) < min_chars:
        return None, f"backend_check.{field} {text!r} is too short (at least {min_chars} characters)"
    return text, None


def _scrub(text: str) -> str:
    try:
        from ..uat_mcp.redact import redact_text
    except ImportError:  # loaded as top-level `app` (PYTHONPATH=src)
        from uat_mcp.redact import redact_text  # type: ignore[no-redef]
    return scrub_line(redact_text(text))


def worker_evidence(raw: Any, *, not_before: datetime | None = None,
                    now: datetime | None = None) -> tuple[dict | None, str | None]:
    """(evidence item, None) for a worker's backend check, or (None, why it is refused).

    ``raw`` is ``{source, query, observed, observed_at}``. ``not_before`` is
    when the run was made; an observation more than WORKER_BEFORE_RUN before
    it, or in the future, is refused. Query and excerpt are scrubbed (emails,
    credentials, JWTs, bearer tokens, signed URLs) before they are kept.
    """
    if not isinstance(raw, dict):
        return None, "backend_check must be an object {source, query, observed, observed_at}"
    missing = [f for f in WORKER_FIELDS if raw.get(f) is None]
    if missing:
        return None, f"backend_check.{missing[0]} is missing (needs {', '.join(WORKER_FIELDS)})"
    source = str(raw.get("source") or "").strip().lower()
    if source not in WORKER_SOURCES:
        return None, (f"backend_check.source {str(raw.get('source'))[:40]!r} is not a known kind: "
                      f"one of {', '.join(WORKER_SOURCES)}")
    query, why = _worker_text(raw.get("query"), "query", WORKER_MIN_QUERY)
    if why:
        return None, why
    observed, why = _worker_text(raw.get("observed"), "observed", WORKER_MIN_OBSERVED)
    if why:
        return None, why
    if source == "loki_log" and not _SELECTOR.match(query):
        return None, ("backend_check.query for loki_log must be the LogQL you ran, starting with its "
                      "stream selector {…}")
    if source in ("http_response", "api_read") and "/" not in query:
        return None, (f"backend_check.query for {source} must name the endpoint you called "
                      "(method and path, or the URL)")
    if source == "db_row" and not re.search(r"\b(?:select|from|where|find|table|collection)\b", query, re.I):
        return None, ("backend_check.query for db_row must be the read you ran (the SELECT / find, or the "
                      "table or collection and the key you looked up)")
    if PROD_WORD.search(query) and not NPE_WORD.search(query):
        return None, "backend_check.query names production; worker backend checks are non-production only"
    at = _parse_time(raw.get("observed_at")) if isinstance(raw.get("observed_at"), str) else None
    if at is None:
        return None, "backend_check.observed_at must be an RFC 3339 time (e.g. 2026-12-16T20:10:00Z)"
    now = now or datetime.now(timezone.utc)
    if at > now + WORKER_FUTURE_SKEW:
        return None, f"backend_check.observed_at {raw['observed_at']} is in the future"
    if not_before is not None:
        nb = not_before if not_before.tzinfo else not_before.replace(tzinfo=timezone.utc)
        if at < nb - WORKER_BEFORE_RUN:
            return None, (f"backend_check.observed_at {raw['observed_at']} is before this run was made "
                          f"({nb.isoformat(timespec='seconds')}): check the effect on the run's build")
    query = _scrub(query)[:WORKER_QUERY_CHARS]
    observed = _scrub(observed)
    stamp = at.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    text = f"Backend confirmed by worker ({source}, {stamp}): {query} → {observed[:200]}"
    return {"kind": EVIDENCE_KIND, "outcome": "confirmed", "recorded_by": "worker", "source": source,
            "query": query, "observed": observed, "observed_at": stamp, "text": text}, None
