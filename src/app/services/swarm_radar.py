"""Swarm PR radar (n81): open AI/Swarm-made PRs, scored for QA routing.

Zero LLM calls and read-only: GitHub GraphQL reads only, with a hard call cap
and a quota floor, because the token is shared with the plan generator (store
replays have drained it before). Every number comes from a rule whose trigger
is recorded next to it, so a reader can see *why* a PR is HIGH or why it needs
live QA.

Three read phases, each batched:

1. **Search** — open PRs in the org(s) updated in the last ``days``, light
   fields only (100 per call). Detection runs on these.
2. **Detail** — up to ``limit`` detected PRs, 10 per call: files, checks
   (with ``isRequired``), reviews, review threads, review requests.
3. **Overlap** — per repo of a scored PR, its 50 most recently updated open
   PRs with their file paths, 3 repos per call.

Fail closed: an auth, quota or API error is reported as ``not checked
(<reason>)``. A failed search is never "0 PRs", a PR whose detail could not be
read is never routed ``Unit-Only Safe``, and an unread overlap is never "no
overlap".
"""

from __future__ import annotations

import html
import json
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable

GRAPHQL_URL = "https://api.github.com/graphql"

SEARCH_PAGE = 100
DETAIL_BATCH = 10
OVERLAP_BATCH = 3
OVERLAP_PRS = 50
FILES_FIRST = 100
SEARCH_RESULT_CAP = 1000  # GitHub search never returns more than this

DEFAULT_MAX_CALLS = 40
DEFAULT_MIN_REMAINING = 300  # GraphQL points left on the shared token

ROUTE_UNIT = "Unit-Only Safe"
ROUTE_LIVE = "Needs Live Integ QA"
ROUTE_FIX = "Fix CI / Review First"
ROUTES = (ROUTE_FIX, ROUTE_LIVE, ROUTE_UNIT)
RISKS = ("HIGH", "MED", "LOW")


class RadarError(Exception):
    """A GitHub read that failed; ``str(e)`` is the reason shown to Ram."""


# ---------------------------------------------------------------------------
# GitHub GraphQL with a call cap and a quota floor
# ---------------------------------------------------------------------------


class GraphQL:
    """Counts calls and points; refuses past the cap or under the floor."""

    def __init__(self, token: str | None, *, max_calls: int = DEFAULT_MAX_CALLS,
                 min_remaining: int = DEFAULT_MIN_REMAINING, transport=None, timeout: float = 60.0):
        self.token = token
        self.max_calls = max_calls
        self.min_remaining = min_remaining
        self.transport = transport
        self.timeout = timeout
        self.calls = 0
        self.points = 0
        self.remaining: int | None = None
        self.reset_at: str | None = None

    def usage(self) -> dict:
        return {"graphql_calls": self.calls, "max_calls": self.max_calls, "points": self.points,
                "remaining": self.remaining, "reset_at": self.reset_at}

    def query(self, text: str, variables: dict | None = None) -> dict:
        """The response payload (``data`` may be partial, ``errors`` kept).
        Raises ``RadarError`` for anything that leaves no usable data."""
        import httpx

        if not self.token:
            raise RadarError("no GitHub token configured (GITHUB_TOKEN)")
        if self.calls >= self.max_calls:
            raise RadarError(f"call cap reached ({self.max_calls} GraphQL calls; raise --max-calls)")
        if self.remaining is not None and self.remaining < self.min_remaining:
            raise RadarError(f"shared GitHub GraphQL quota low ({self.remaining} points left, floor "
                             f"{self.min_remaining}; resets {self.reset_at or 'within the hour'})")
        self.calls += 1
        headers = {"Authorization": f"Bearer {self.token}", "Content-Type": "application/json",
                   "Accept": "application/vnd.github+json"}
        try:
            with httpx.Client(transport=self.transport, timeout=self.timeout) as c:
                r = c.post(GRAPHQL_URL, json={"query": text, "variables": variables or {}}, headers=headers)
        except Exception as e:  # noqa: BLE001 — said as unread, never as empty
            raise RadarError(f"GitHub unreachable ({type(e).__name__})") from None
        rem = r.headers.get("x-ratelimit-remaining")
        if rem is not None and rem.isdigit():
            self.remaining = int(rem)
        if r.status_code == 401:
            raise RadarError("GitHub auth failed (401: token missing, expired or revoked)")
        if r.status_code in (403, 429):
            body = (r.text or "")[:300].lower()
            if rem == "0" or "rate limit" in body:
                raise RadarError(f"GitHub quota exhausted ({r.status_code} rate limited)")
            raise RadarError(f"GitHub refused the read ({r.status_code})")
        if r.status_code != 200:
            raise RadarError(f"GitHub API error ({r.status_code})")
        try:
            payload = r.json()
        except ValueError:
            raise RadarError("GitHub answered with non-JSON") from None
        if not isinstance(payload, dict):
            raise RadarError("GitHub answered with an unexpected shape")
        data = payload.get("data") or {}
        rl = data.get("rateLimit") if isinstance(data, dict) else None
        if isinstance(rl, dict):
            self.points += int(rl.get("cost") or 0)
            if isinstance(rl.get("remaining"), int):
                self.remaining = rl["remaining"]
            self.reset_at = rl.get("resetAt") or self.reset_at
        errors = payload.get("errors") or []
        if errors and not payload.get("data"):
            types = {str(e.get("type") or "") for e in errors if isinstance(e, dict)}
            msg = "; ".join(str(e.get("message") or "")[:160] for e in errors[:2] if isinstance(e, dict))
            if "RATE_LIMITED" in types or "rate limit" in msg.lower():
                raise RadarError("GitHub quota exhausted (GraphQL RATE_LIMITED)")
            raise RadarError(f"GitHub GraphQL error: {msg or 'unknown'}")
        return payload


def _alias_errors(payload: dict) -> dict[str, str]:
    """GraphQL errors keyed by the top-level alias they hit."""
    out: dict[str, str] = {}
    for e in payload.get("errors") or []:
        if not isinstance(e, dict):
            continue
        path = e.get("path") or []
        if path:
            out.setdefault(str(path[0]), str(e.get("message") or "error")[:160])
    return out


def _lit(value: str) -> str:
    """A GraphQL string literal (JSON escaping is valid GraphQL escaping)."""
    return json.dumps(str(value))


# ---------------------------------------------------------------------------
# Phase 1: search + detection
# ---------------------------------------------------------------------------

SEARCH_QUERY = """
query($q: String!, $after: String) {
  rateLimit { cost remaining resetAt }
  search(query: $q, type: ISSUE, first: %d, after: $after) {
    issueCount
    pageInfo { hasNextPage endCursor }
    nodes { ... on PullRequest {
      number url title body isDraft createdAt updatedAt headRefName
      author { login __typename }
      repository { nameWithOwner }
      labels(first: 20) { nodes { name } }
      reviews(last: 30) { nodes { author { login } } }
      comments(last: 30) { nodes { author { login } } }
    } }
  }
}
""" % SEARCH_PAGE

AGENT_TAG = "[agent]"
# The disclosure line agent-written PRs carry, e.g. "Claude Opus 5.6 in Claude
# Code via T3 Code (Swarm), posting on behalf of ...", or the Claude Code footer.
AI_NOTE_RE = re.compile(
    r"(?:\b(?:Claude|Codex|GPT|Copilot)\b[^\n]{0,60}\bposting on behalf of\b"
    r"|\bClaude (?:Opus|Sonnet|Haiku|Fable)\b[^\n]{0,20}\bin Claude Code\b"
    r"|Generated with \[Claude Code\]"
    r"|Co-Authored-By: Claude\b)",
    re.IGNORECASE,
)
SWARM_RE = re.compile(r"swarm", re.IGNORECASE)


def _login(node: Any) -> str:
    return str(((node or {}).get("author") or {}).get("login") or "") if isinstance(node, dict) else ""


def bare_login(login: str) -> str:
    return re.sub(r"\[bot\]$", "", (login or "").strip(), flags=re.IGNORECASE).lower()


def detect(pr: dict, *, named_authors: Iterable[str] = (), any_ai: bool = False) -> list[str]:
    """Why ``pr`` (a search node) looks AI/Swarm-made; empty = not a target.

    A generic agent disclosure ("Claude ... posting on behalf of Morgan") is
    on most of the org's PRs (691 of 995 open on 2026-12-31), so on its own it
    makes a PR a target only with ``any_ai``; a disclosure that names Swarm
    always does. Otherwise it is listed as a supporting reason."""
    reasons: list[str] = []
    author = (pr.get("author") or {})
    login = str(author.get("login") or "")
    if SWARM_RE.search(login):
        reasons.append(f"Swarm author ({login})")
    branch = str(pr.get("headRefName") or "")
    if SWARM_RE.search(branch):
        reasons.append(f"Swarm branch ({branch})")
    labels = [str(n.get("name") or "") for n in ((pr.get("labels") or {}).get("nodes") or []) if n]
    swarm_labels = [x for x in labels if SWARM_RE.search(x)]
    if swarm_labels:
        reasons.append(f"Swarm label ({', '.join(swarm_labels)})")
    title, body = str(pr.get("title") or ""), str(pr.get("body") or "")
    if AGENT_TAG in title.lower() or AGENT_TAG in body.lower():
        reasons.append("[agent] tag in title/body")
    m = AI_NOTE_RE.search(body)
    note_line = ""
    if m:
        start = body.rfind("\n", 0, m.start()) + 1
        end = body.find("\n", m.end())
        note_line = body[start:end if end >= 0 else len(body)]
    if m and SWARM_RE.search(note_line):
        reasons.append("Swarm disclosure in body")
    elif m and any_ai:
        reasons.append("AI-agent disclosure in body")
    bots = sorted({_login(n) for k in ("reviews", "comments") for n in ((pr.get(k) or {}).get("nodes") or [])
                   if SWARM_RE.search(_login(n))})
    if bots:
        reasons.append(f"Swarm review/comment ({', '.join(bots)})")
    if m and reasons and not any(r.endswith("disclosure in body") for r in reasons):
        reasons.append("AI-agent disclosure in body")
    named = {bare_login(a) for a in named_authors if a}
    if bare_login(login) in named and not reasons:
        reasons.append(f"author named with --author ({login}); no AI signal in the PR itself")
    elif bare_login(login) in named:
        reasons.append(f"author named with --author ({login})")
    return reasons


def search_queries(orgs: list[str], *, since: str, authors: list[str], repos: list[str]) -> list[str]:
    """One query per author (GitHub ANDs author: qualifiers); repo: ORs."""
    scope: list[str] = []
    for r in repos:
        scope.append(f"repo:{r}")
    if not scope:
        scope = [f"org:{o}" for o in orgs]
    base = f"is:pr is:open archived:false updated:>={since} sort:updated-desc " + " ".join(scope)
    if not authors:
        return [base]
    out = []
    for a in authors:
        a = a.strip()
        q = f"app/{bare_login(a)}" if a.lower().endswith("[bot]") else a
        out.append(f"{base} author:{q}")
    return out


def run_search(gql: GraphQL, queries: list[str]) -> tuple[list[dict], dict]:
    """All PR nodes for ``queries`` (deduped) and coverage notes. Raises on
    the first failed page: a half-read search is not a result."""
    seen: dict[str, dict] = {}
    matched = 0
    truncated: list[str] = []
    for q in queries:
        after = None
        got = 0
        while True:
            payload = gql.query(SEARCH_QUERY, {"q": q, "after": after})
            s = (payload.get("data") or {}).get("search")
            if not isinstance(s, dict):
                raise RadarError("GitHub search answered without results")
            if after is None:
                matched += int(s.get("issueCount") or 0)
                if int(s.get("issueCount") or 0) >= SEARCH_RESULT_CAP:
                    truncated.append(f"{s.get('issueCount')} PRs matched '{q}'; GitHub search returns only "
                                     f"the first {SEARCH_RESULT_CAP} (narrow --days/--repo)")
            for n in s.get("nodes") or []:
                if isinstance(n, dict) and n.get("url"):
                    seen.setdefault(n["url"], n)
                    got += 1
            page = s.get("pageInfo") or {}
            if not page.get("hasNextPage") or got >= SEARCH_RESULT_CAP:
                break
            after = page.get("endCursor")
    return list(seen.values()), {"matched": matched, "scanned": len(seen), "truncated": truncated}


# ---------------------------------------------------------------------------
# Phase 2: detail
# ---------------------------------------------------------------------------


def _detail_block(alias: str, owner: str, name: str, number: int) -> str:
    n = int(number)
    return f"""
  {alias}: repository(owner: {_lit(owner)}, name: {_lit(name)}) {{ pullRequest(number: {n}) {{
    number url title isDraft additions deletions changedFiles reviewDecision mergeable headRefName
    author {{ login }}
    files(first: {FILES_FIRST}) {{ nodes {{ path additions deletions }} }}
    reviewRequests(first: 20) {{ nodes {{ requestedReviewer {{ __typename
      ... on User {{ login }} ... on Bot {{ login }} ... on Team {{ slug }} ... on Mannequin {{ login }} }} }} }}
    reviews(last: 50) {{ nodes {{ author {{ login __typename }} state submittedAt }} }}
    reviewThreads(first: 100) {{ nodes {{ isResolved isOutdated comments(first: 1) {{ nodes {{ author {{ login }} }} }} }} }}
    commits(last: 1) {{ nodes {{ commit {{ oid statusCheckRollup {{ state contexts(first: 100) {{ totalCount nodes {{
      __typename
      ... on CheckRun {{ name status conclusion isRequired(pullRequestNumber: {n}) }}
      ... on StatusContext {{ context state isRequired(pullRequestNumber: {n}) }}
    }} }} }} }} }} }}
  }} }}"""


def split_repo(name_with_owner: str) -> tuple[str, str]:
    owner, _, name = (name_with_owner or "").partition("/")
    return owner, name


def fetch_details(gql: GraphQL, prs: list[dict]) -> dict[str, dict]:
    """``{url: {"ok": True, "pr": node} | {"ok": False, "error": reason}}``."""
    out: dict[str, dict] = {}
    for i in range(0, len(prs), DETAIL_BATCH):
        batch = prs[i:i + DETAIL_BATCH]
        aliases = {f"p{j}": p for j, p in enumerate(batch)}
        body = "".join(_detail_block(a, *split_repo(p["repository"]["nameWithOwner"]), p["number"])
                       for a, p in aliases.items())
        try:
            payload = gql.query("query {\n  rateLimit { cost remaining resetAt }" + body + "\n}")
        except RadarError as e:
            for p in batch:
                out[p["url"]] = {"ok": False, "error": str(e)}
            continue
        errs = _alias_errors(payload)
        data = payload.get("data") or {}
        for a, p in aliases.items():
            node = ((data.get(a) or {}).get("pullRequest")) if isinstance(data.get(a), dict) else None
            if isinstance(node, dict):
                out[p["url"]] = {"ok": True, "pr": node}
            else:
                out[p["url"]] = {"ok": False, "error": f"GitHub GraphQL error: {errs.get(a, 'PR not returned')}"}
    return out


# ---------------------------------------------------------------------------
# Phase 3: overlap
# ---------------------------------------------------------------------------


def fetch_open_files(gql: GraphQL, repos: list[str]) -> dict[str, dict]:
    """``{repo: {"ok": True, "total": n, "prs": [{number,url,title,author,files,files_complete}]}
    | {"ok": False, "error": reason}}``."""
    out: dict[str, dict] = {}
    for i in range(0, len(repos), OVERLAP_BATCH):
        batch = repos[i:i + OVERLAP_BATCH]
        aliases = {f"r{j}": r for j, r in enumerate(batch)}
        body = ""
        for a, r in aliases.items():
            owner, name = split_repo(r)
            body += f"""
  {a}: repository(owner: {_lit(owner)}, name: {_lit(name)}) {{
    pullRequests(states: OPEN, first: {OVERLAP_PRS}, orderBy: {{field: UPDATED_AT, direction: DESC}}) {{
      totalCount
      nodes {{ number url title changedFiles author {{ login }} files(first: {FILES_FIRST}) {{ nodes {{ path }} }} }}
    }}
  }}"""
        try:
            payload = gql.query("query {\n  rateLimit { cost remaining resetAt }" + body + "\n}")
        except RadarError as e:
            for r in batch:
                out[r] = {"ok": False, "error": str(e)}
            continue
        errs = _alias_errors(payload)
        data = payload.get("data") or {}
        for a, r in aliases.items():
            conn = ((data.get(a) or {}).get("pullRequests")) if isinstance(data.get(a), dict) else None
            if not isinstance(conn, dict):
                out[r] = {"ok": False, "error": f"GitHub GraphQL error: {errs.get(a, 'repo not returned')}"}
                continue
            prs = []
            for n in conn.get("nodes") or []:
                files = [f.get("path") for f in ((n.get("files") or {}).get("nodes") or []) if f and f.get("path")]
                prs.append({"number": n.get("number"), "url": n.get("url"), "title": n.get("title") or "",
                            "author": _login(n), "files": files,
                            "files_complete": len(files) >= int(n.get("changedFiles") or 0)})
            out[r] = {"ok": True, "total": int(conn.get("totalCount") or 0), "prs": prs}
    return out


def overlap_for(pr_url: str, files: list[str], repo_scan: dict | None) -> dict:
    if not repo_scan:
        return {"status": "not checked (overlap read skipped)", "checked": False, "with": [], "incidental": []}
    if not repo_scan.get("ok"):
        return {"status": f"not checked ({repo_scan.get('error')})", "checked": False, "with": [], "incidental": []}
    mine = set(files)
    hits, incidental = [], []
    for other in repo_scan["prs"]:
        if other.get("url") == pr_url:
            continue
        shared = sorted(mine & set(other["files"]))
        if not shared:
            continue
        hit = {"number": other["number"], "url": other["url"], "title": other["title"],
               "author": other["author"], "shared": shared}
        # Two PRs that both touch a README, threat model or package manifest
        # conflict as text, not as behaviour: listed, but not a reason to
        # test them together.
        (incidental if all(_incidental(x) for x in shared) else hits).append(hit)
    notes = []
    if repo_scan["total"] > len(repo_scan["prs"]):
        notes.append(f"compared with the {len(repo_scan['prs'])} most recently updated of "
                     f"{repo_scan['total']} open PRs")
    if any(not o["files_complete"] for o in repo_scan["prs"]):
        notes.append(f"some PRs list only their first {FILES_FIRST} files")
    status = f"{len(hits)} overlapping PR(s)" if hits else "no overlap"
    if incidental:
        status += f"; {len(incidental)} more share only docs/manifests"
    if notes:
        status += " (" + "; ".join(notes) + ")"
    return {"status": status, "checked": True, "with": hits, "incidental": incidental}


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------

_P = lambda s: re.compile(s, re.IGNORECASE)  # noqa: E731

HIGH_PATHS: list[tuple[str, re.Pattern]] = [
    ("auth/Okta", _P(r"okta|(^|[/_.-])(auth(n|z|entication|ori[sz]ation|ori[sz]e\w*)?|oauth2?|oidc|login|logout|"
                     r"sso|saml|jwt|sessions?|permissions?|rbac|acl|impersonat\w*|login-?as)([/_.-]|$)")),
    ("IAM", _P(r"(^|[/_.-])iam([/_.-]|$)|policy\.json$|policies?/|role[-_]?bindings?")),
    ("Terraform", _P(r"\.tf$|\.tfvars$|terraform|terragrunt|\.hcl$")),
    ("Argo/deploy", _P(r"argo|applicationset|helmfile|(^|/)charts?/|kustomization|values[^/]*\.ya?ml$")),
    ("migration", _P(r"migrations?/|(^|/)migrate|\.sql$|flyway|liquibase|alembic")),
    ("PII", _P(r"pii|ssn|gdpr|redact|personal[-_]?data")),
    ("security", _P(r"security|secrets?|vault|crypt|credential|password|"
                    r"(^|[/_.-])(kms|csp|cors|waf|firewall)([/_.-]|$)")),
    # Top-level only: an app's own src/shared/ is not a library other apps use.
    ("shared lib", _P(r"^(shared|common|libs)/|^packages/(shared|common|core)[^/]*/")),
]
HIGH_REPOS: list[tuple[str, re.Pattern]] = [
    ("infra/deploy repo", _P(r"-deployments$|helm|terraform|-iac$|^iam-|-aws$|^auth-|network")),
    ("shared-lib repo", _P(r"shared-?libs?$|shared-lib-|-lib$|-sdk$")),
]
TEST_PATH = _P(r"(^|/)[\w.-]*(tests?|__tests__|specs?|e2e|cypress|playwright)/|[._-](test|spec)s?\.[a-z0-9]+$|"
               r"Tests?\.cs$|_test\.(go|py)$|(^|/)test[_-][^/]+$|\.snap$")
DOC_PATH = _P(r"\.(md|mdx|rst|txt|adoc)$|(^|/)docs?/|(^|/)(README|CHANGELOG|LICENSE)[^/]*$")
COPY_PATH = _P(r"(^|/)(i18n|locales?|translations?|lang|strings)/|\.(po|pot|resx|strings|xliff)$|"
               r"\.(css|scss|less|svg|png|jpe?g|gif|ico|webp)$")
MED_PATHS = _P(r"(^|/)(api|apis|controllers?|services?|handlers?|routes?|server|backend|workers?|lambdas?|"
               r"functions?|resolvers?|models?|repositor(y|ies)|dal|db|queries|middlewares?|jobs?|queues?|"
               r"consumers?|cron)([/_.-]|$)")
CODE_EXT = _P(r"\.(cs|py|ts|tsx|js|jsx|mjs|cjs|go|java|kt|rb|php|swift|rs|scala|sh|ps1|sql|vue|svelte)$")
CONFIG_EXT = _P(r"\.(ya?ml|json|toml|ini|cfg|conf|xml|csproj|props|lock)$|Dockerfile|package-lock|"
                r"requirements[^/]*\.txt$|go\.(mod|sum)$")

MANIFEST_PATH = _P(r"(^|/)(package(-lock)?\.json|yarn\.lock|pnpm-lock\.yaml|[^/]+\.csproj|packages\.lock\.json|"
                   r"Directory\.(Build|Packages)\.props|go\.(mod|sum)|requirements[^/]*\.txt|poetry\.lock|uv\.lock|"
                   r"Gemfile(\.lock)?|Cargo\.(toml|lock))$")


def _incidental(path: str) -> bool:
    return bool(DOC_PATH.search(path) or MANIFEST_PATH.search(path))

CI_PATH = _P(r"(^|/)\.github/(workflows|actions)/|(^|/)CODEOWNERS$")

BIG_DIFF_LINES = 800
BIG_DIFF_FILES = 30
MED_DIFF_LINES = 200


def classify_path(path: str) -> tuple[str, str]:
    """``(tier, category)`` for one changed file. CI workflows first (a
    "unit-test.yml" workflow is still supply chain), then tests and docs (a
    test under auth/ is not an auth change), then the HIGH paths."""
    if CI_PATH.search(path):
        return "HIGH", "security"
    if TEST_PATH.search(path):
        return "LOW", "tests"
    if DOC_PATH.search(path):
        return "LOW", "docs"
    for cat, rx in HIGH_PATHS:
        if rx.search(path):
            return "HIGH", cat
    if COPY_PATH.search(path):
        return "LOW", "UI copy/assets"
    if MED_PATHS.search(path):
        return "MED", "API/backend"
    if CODE_EXT.search(path):
        return "MED", "code"
    if CONFIG_EXT.search(path):
        return "MED", "config/deps"
    return "LOW", "other"


def risk_tier(repo: str, files: list[dict], *, additions: int, deletions: int, changed_files: int) -> dict:
    """``{"tier", "reasons"}``; reasons name the category and an example path."""
    by_tier: dict[str, dict[str, list[str]]] = {t: {} for t in RISKS}
    for f in files:
        p = str(f.get("path") or "")
        tier, cat = classify_path(p)
        by_tier[tier].setdefault(cat, []).append(p)
    reasons: list[str] = []
    repo_name = split_repo(repo)[1] or repo
    repo_hit = next((cat for cat, rx in HIGH_REPOS if rx.search(repo_name)), None)
    lines = int(additions or 0) + int(deletions or 0)
    tier = "LOW"
    for t in RISKS:
        if by_tier[t]:
            tier = t
            break
    if repo_hit:
        tier = "HIGH"
        reasons.append(f"HIGH: {repo_hit} ({repo})")
    for t in RISKS:
        for cat, paths in sorted(by_tier[t].items(), key=lambda kv: -len(kv[1])):
            more = f" (+{len(paths) - 1} more)" if len(paths) > 1 else ""
            reasons.append(f"{t}: {cat}: {paths[0]}{more}")
    if lines > BIG_DIFF_LINES or int(changed_files or 0) > BIG_DIFF_FILES:
        tier = "HIGH"
        reasons.insert(0, f"HIGH: large diff (+{additions}/-{deletions}, {changed_files} files)")
    elif lines > MED_DIFF_LINES and tier == "LOW":
        tier = "MED"
        reasons.insert(0, f"MED: diff over {MED_DIFF_LINES} lines (+{additions}/-{deletions})")
    if int(changed_files or 0) > len(files):
        if tier == "LOW":
            tier = "MED"
        reasons.append(f"{tier}: file list cut at {len(files)} of {changed_files}; unread files not classified")
    if not files and not int(changed_files or 0):
        reasons.append("LOW: no file changes")
    # Keep the tier's own reasons first, then the rest.
    reasons.sort(key=lambda r: 0 if r.startswith(tier) else 1)
    return {"tier": tier, "reasons": reasons}


RED_ON_BASE_RE = re.compile(
    r"red[- ]on[- ](base|main|master)|green[- ]on[- ](fix|branch|head)|red\s*(/|->|→|then)\s*green"
    r"|fails? (on|against) (the )?(base|main|master|unfixed)"
    r"|(failed|fails|failing) (before|without) the (fix|change)"
    r"|(with|after) the fix (reverted|removed|undone)[^.\n]{0,80}fail"
    r"|revert(ed|ing)? the fix[^.\n]{0,80}fail"
    r"|(fail|red)[^.\n]{0,60}(on|at) (the )?base (commit|branch)",
    re.IGNORECASE,
)


def test_proof(files: list[dict], body: str) -> dict:
    tests = [str(f.get("path") or "") for f in files if TEST_PATH.search(str(f.get("path") or ""))]
    m = RED_ON_BASE_RE.search(body or "")
    evidence = m.group(0) if m else None
    if tests and evidence:
        level, summary = "strong", f"{len(tests)} test file(s) + red-on-base evidence (\"{evidence}\")"
    elif tests:
        level, summary = "tests_only", f"{len(tests)} test file(s) changed; no red-on-base evidence in body"
    elif evidence:
        level, summary = "claim_only", f"red-on-base claimed (\"{evidence}\") but no test files changed"
    else:
        level, summary = "none", "no test files changed"
    return {"level": level, "summary": summary, "test_files": tests, "evidence": evidence}


PASS = {"SUCCESS", "NEUTRAL", "SKIPPED"}
FAIL = {"FAILURE", "ERROR", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE", "STALE"}


def _check_state(ctx: dict) -> str:
    if ctx.get("__typename") == "StatusContext":
        s = str(ctx.get("state") or "").upper()
        return "pass" if s == "SUCCESS" else "fail" if s in {"FAILURE", "ERROR"} else "pending"
    if str(ctx.get("status") or "").upper() != "COMPLETED":
        return "pending"
    c = str(ctx.get("conclusion") or "").upper()
    return "pass" if c in PASS else "fail" if c in FAIL else "pending"


def _check_name(ctx: dict) -> str:
    return str(ctx.get("name") or ctx.get("context") or "?")


# Required checks that only wait for a human approval (branch-protection
# helpers). Nearly every open PR has one pending, so they are review state,
# not CI, and never route a PR to "Fix CI".
def _waiting_for_approval(ctx: dict) -> bool:
    return (ctx.get("__typename") == "CheckRun"
            and ctx.get("name") == "App or code owner approval"
            and ctx.get("status") in {"IN_PROGRESS", "WAITING"}
            and not ctx.get("conclusion"))


def ci_state(pr: dict) -> dict:
    commit = (((pr.get("commits") or {}).get("nodes") or [{}])[0] or {}).get("commit") or {}
    rollup = commit.get("statusCheckRollup")
    if not rollup:
        return {"state": "none", "summary": "no CI checks reported", "required": {}, "failing": [],
                "pending": [], "optional_failing": [], "complete": True, "checks": [], "approval_gates": []}
    ctxs = ((rollup.get("contexts") or {}).get("nodes") or [])
    total = int((rollup.get("contexts") or {}).get("totalCount") or len(ctxs))
    checks, gates = [], []
    for ctx in ctxs:
        if isinstance(ctx, dict):
            target = gates if _waiting_for_approval(ctx) else checks
            target.append({"name": _check_name(ctx), "state": _check_state(ctx),
                           "required": bool(ctx.get("isRequired"))})
    required = [c for c in checks if c["required"]]
    judged = required or checks
    basis = "required" if required else "all (none marked required)"
    counts = Counter(c["state"] for c in judged)
    failing = [c["name"] for c in judged if c["state"] == "fail"]
    pending = [c["name"] for c in judged if c["state"] == "pending"]
    optional_failing = [c["name"] for c in checks if not c["required"] and c["state"] == "fail"] if required else []
    state = "fail" if failing else "pending" if pending else "pass"
    summary = f"{basis}: {counts.get('pass', 0)} pass, {counts.get('fail', 0)} fail, {counts.get('pending', 0)} pending"
    complete = total == len(ctxs) == len(checks) + len(gates)
    if not complete:
        summary += f" (first {len(ctxs)} of {total} checks read)"
        if state == "pass":
            state = "pending"
    if not judged or (state == "pass" and rollup.get("state") in FAIL and not optional_failing):
        state = "none"
        summary = "only approval-gate checks reported" if gates and not checks else "no usable CI checks"
        if rollup.get("state") in FAIL:
            complete, summary = False, "failed CI rollup without a matching check"
    return {"state": state, "summary": summary, "required": dict(counts), "failing": failing,
            "pending": pending, "optional_failing": optional_failing, "complete": complete, "checks": checks,
            "approval_gates": [f"{c['name']}: {c['state']}" for c in gates]}


# Reviewer bots by login (lower-case, no [bot]) and check-run names.
REVIEW_BOTS: dict[str, dict] = {
    "Daybreak": {"login": _P(r"daybreak"), "check": _P(r"daybreak")},
    "CodeRabbit": {"login": _P(r"^coderabbit"), "check": _P(r"^coderabbit")},
    "Codex": {"login": _P(r"codex"), "check": _P(r"codex")},
    "Swarm": {"login": _P(r"swarm"), "check": _P(r"swarm")},
    "Copilot": {"login": _P(r"copilot"), "check": _P(r"copilot")},
    "cowboyshane": {"login": _P(r"^cowboyshane$"), "check": None},
}


def _bot_for(login: str) -> str | None:
    b = bare_login(login)
    for name, spec in REVIEW_BOTS.items():
        if spec["login"].search(b):
            return name
    return None


def review_state(pr: dict, ci: dict) -> dict:
    author = bare_login(_login(pr))
    latest: dict[str, str] = {}
    bot_logins: set[str] = set()
    for r in ((pr.get("reviews") or {}).get("nodes") or []):
        lg, st = bare_login(_login(r)), (r or {}).get("state")
        if (((r or {}).get("author") or {}).get("__typename")) == "Bot":
            bot_logins.add(lg)
        if not lg or not st or st == "PENDING":
            continue
        # A later plain comment does not undo an approval or a change request.
        if st == "COMMENTED" and latest.get(lg) in ("APPROVED", "CHANGES_REQUESTED"):
            continue
        latest[lg] = st
    requested: list[str] = []
    for n in ((pr.get("reviewRequests") or {}).get("nodes") or []):
        rv = (n or {}).get("requestedReviewer") or {}
        who = rv.get("login") or (f"team:{rv['slug']}" if rv.get("slug") else None)
        if who:
            requested.append(bare_login(who) if not who.startswith("team:") else who)
    unresolved: Counter = Counter()
    for t in ((pr.get("reviewThreads") or {}).get("nodes") or []):
        if t and not t.get("isResolved") and not t.get("isOutdated"):
            first = (((t.get("comments") or {}).get("nodes") or [{}])[0]) or {}
            unresolved[bare_login(_login(first))] += 1
    bots: dict[str, dict] = {}
    for name, spec in REVIEW_BOTS.items():
        logins = {lg for lg in set(latest) | set(requested) | set(unresolved) if spec["login"].search(lg)}
        state = None
        for lg in logins:
            if lg in latest:
                state = latest[lg]
        threads = sum(unresolved[lg] for lg in logins)
        req = any(lg in requested for lg in logins)
        checks = [c for c in ci.get("checks", []) if spec["check"] is not None and spec["check"].search(c["name"])]
        check_state = ("fail" if any(c["state"] == "fail" for c in checks) else
                       "pending" if any(c["state"] == "pending" for c in checks) else
                       "pass" if checks else None)
        if not (logins or checks):
            continue
        active: list[str] = []
        if req and state is None:
            active.append("review requested, not submitted")
        if threads:
            active.append(f"{threads} unresolved thread(s)")
        if state == "CHANGES_REQUESTED":
            active.append("changes requested")
        if check_state == "pending":
            active.append("check still running")
        if check_state == "fail":
            active.append("check failing")
        bots[name] = {"review": state, "check": check_state, "unresolved_threads": threads,
                      "requested": req, "active": active}
    humans = {lg: s for lg, s in latest.items() if lg != author and _bot_for(lg) is None
              and lg not in bot_logins and not lg.startswith("github-")}
    human_pending = [r for r in requested if _bot_for(r) is None]
    return {"decision": pr.get("reviewDecision"), "bots": bots, "humans": humans,
            "human_requested": human_pending,
            "active_bots": [f"{n} ({', '.join(b['active'])})" for n, b in bots.items() if b["active"]],
            "human_unresolved": sum(c for lg, c in unresolved.items() if _bot_for(lg) is None and lg != author)}


def route(*, detail_ok: bool, detail_error: str | None, risk: dict, ci: dict, reviews: dict, proof: dict,
          overlap: dict, pr: dict) -> dict:
    """``{"route", "reasons"}`` — deterministic, first matching rule wins."""
    if not detail_ok:
        return {"route": f"Not checked ({detail_error})", "reasons": [f"PR detail not read: {detail_error}"]}
    fix: list[str] = []
    if ci["state"] == "fail":
        fix.append("failing check(s): " + ", ".join(ci["failing"][:5]))
    if ci["state"] == "pending":
        fix.append("check(s) still pending: " + ", ".join(ci["pending"][:5] or ["(check list cut short)"]))
    if reviews.get("decision") == "CHANGES_REQUESTED":
        fix.append("changes requested by a reviewer")
    if reviews["active_bots"]:
        fix.append("reviewer bot(s) still active: " + "; ".join(reviews["active_bots"]))
    if reviews.get("human_unresolved"):
        fix.append(f"{reviews['human_unresolved']} unresolved human review thread(s)")
    if pr.get("isDraft"):
        fix.append("draft PR")
    if pr.get("mergeable") == "CONFLICTING":
        fix.append("merge conflict with base")
    if fix:
        return {"route": ROUTE_FIX, "reasons": fix}
    live: list[str] = []
    tier = risk["tier"]
    if tier == "HIGH":
        live.append("HIGH risk paths: " + "; ".join(r for r in risk["reasons"] if r.startswith("HIGH"))[:300])
    elif tier == "MED" and proof["level"] != "strong":
        live.append(f"MED risk without red-on-base proof ({proof['summary']})")
    if ci["state"] == "none":
        live.append("no CI checks reported, so nothing proves it builds")
    if not overlap.get("checked"):
        live.append(f"overlap {overlap.get('status')}")
    elif overlap.get("with"):
        live.append("shares files with open PR(s) " + ", ".join(f"#{o['number']}" for o in overlap["with"][:5])
                    + "; test them together")
    if live:
        return {"route": ROUTE_LIVE, "reasons": live}
    why = [f"{tier} risk", f"CI {ci['summary']}"]
    if tier == "MED":
        why.append(proof["summary"])
    return {"route": ROUTE_UNIT, "reasons": why}


# ---------------------------------------------------------------------------
# The run
# ---------------------------------------------------------------------------


@dataclass
class RadarParams:
    orgs: list[str]
    days: int = 7
    authors: list[str] = field(default_factory=list)
    repos: list[str] = field(default_factory=list)
    limit: int = 50
    max_calls: int = DEFAULT_MAX_CALLS
    min_remaining: int = DEFAULT_MIN_REMAINING
    any_ai: bool = False


def _norm_repos(repos: list[str], orgs: list[str]) -> list[str]:
    out = []
    for r in repos:
        r = r.strip().strip("/")
        if not r:
            continue
        if "/" not in r:
            if len(orgs) != 1:
                raise RadarError(f"--repo {r} needs owner/name when more than one org is searched")
            r = f"{orgs[0]}/{r}"
        out.append(r)
    return out


def run(params: RadarParams, *, token: str | None, transport=None,
        now: Callable[[], datetime] | None = None) -> dict:
    """The whole radar as one JSON-able dict. ``status`` is ``ok``,
    ``partial`` (some reads failed; those PRs/overlaps say so) or
    ``not_checked`` (the search itself failed: no PR list at all)."""
    clock = (now or (lambda: datetime.now(timezone.utc)))()
    since = (clock - timedelta(days=max(0, int(params.days)))).date().isoformat()
    gql = GraphQL(token, max_calls=params.max_calls, min_remaining=params.min_remaining, transport=transport)
    result: dict[str, Any] = {
        "generated_at": clock.isoformat(timespec="seconds"), "status": "ok", "reason": None,
        "params": {"orgs": params.orgs, "days": params.days, "since": since, "authors": params.authors,
                   "repos": params.repos, "limit": params.limit, "max_calls": params.max_calls,
                   "any_ai": params.any_ai},
        "search": None, "prs": [], "not_scored": [], "notes": [], "summary": None, "github": None,
    }
    try:
        repos = _norm_repos(params.repos, params.orgs)
        if not params.orgs and not repos:
            raise RadarError("no GitHub org to search (pass --org or set GITHUB_ORGS)")
        queries = search_queries(params.orgs, since=since, authors=params.authors, repos=repos)
        result["search"] = {"queries": queries}
        nodes, coverage = run_search(gql, queries)
        result["search"].update(coverage)
    except RadarError as e:
        result.update(status="not_checked", reason=str(e), github=gql.usage())
        return result

    if coverage["truncated"]:
        result["status"] = "partial"
        result["notes"].extend(coverage["truncated"])

    targets = []
    for n in nodes:
        reasons = detect(n, named_authors=params.authors, any_ai=params.any_ai)
        if reasons:
            targets.append((n, reasons))
    targets.sort(key=lambda t: str(t[0].get("updatedAt") or ""), reverse=True)
    scored, skipped = targets[:max(0, params.limit)], targets[max(0, params.limit):]
    result["not_scored"] = [{"url": n["url"], "title": n.get("title") or "", "repo": n["repository"]["nameWithOwner"],
                             "detected": r} for n, r in skipped]
    if skipped:
        result["status"] = "partial"
        result["notes"].append(f"{len(skipped)} detected PR(s) not scored (--limit {params.limit})")

    details = fetch_details(gql, [n for n, _ in scored]) if scored else {}
    good_repos = sorted({n["repository"]["nameWithOwner"] for n, _ in scored if details.get(n["url"], {}).get("ok")})
    scans = fetch_open_files(gql, good_repos) if good_repos else {}

    for n, detected in scored:
        repo = n["repository"]["nameWithOwner"]
        d = details.get(n["url"]) or {"ok": False, "error": "not read"}
        row: dict[str, Any] = {
            "url": n["url"], "number": n.get("number"), "repo": repo, "title": n.get("title") or "",
            "author": _login(n), "branch": n.get("headRefName") or "", "created_at": n.get("createdAt"),
            "updated_at": n.get("updatedAt"), "draft": bool(n.get("isDraft")), "detected": detected,
        }
        if not d["ok"]:
            row.update(checked=False, error=d["error"], risk={"tier": "UNKNOWN", "reasons": [f"not checked ({d['error']})"]},
                       ci=None, reviews=None, proof=None,
                       overlap={"status": f"not checked ({d['error']})", "checked": False, "with": [],
                                "incidental": []})
            row["routing"] = route(detail_ok=False, detail_error=d["error"], risk=row["risk"], ci={}, reviews={},
                                   proof={}, overlap=row["overlap"], pr={})
            result["status"] = "partial"
        else:
            pr = d["pr"]
            files = [f for f in ((pr.get("files") or {}).get("nodes") or []) if f]
            risk = risk_tier(repo, files, additions=int(pr.get("additions") or 0),
                             deletions=int(pr.get("deletions") or 0), changed_files=int(pr.get("changedFiles") or 0))
            ci = ci_state(pr)
            reviews = review_state(pr, ci)
            proof = test_proof(files, str(n.get("body") or ""))
            ov = overlap_for(n["url"], [f.get("path") for f in files if f.get("path")], scans.get(repo))
            if not ov["checked"]:
                result["status"] = "partial"
            row.update(checked=True, error=None, additions=pr.get("additions"), deletions=pr.get("deletions"),
                       changed_files=pr.get("changedFiles"), mergeable=pr.get("mergeable"), risk=risk,
                       ci={k: v for k, v in ci.items() if k != "checks"}, reviews=reviews, proof=proof, overlap=ov)
            row["routing"] = route(detail_ok=True, detail_error=None, risk=risk, ci=ci, reviews=reviews,
                                   proof=proof, overlap=ov, pr=pr)
        result["prs"].append(row)

    result["github"] = gql.usage()
    result["summary"] = summarize(result)
    return result


def summarize(result: dict) -> dict:
    prs = result["prs"]
    risk = Counter(p["risk"]["tier"] for p in prs)
    routing = Counter(p["routing"]["route"] if p["routing"]["route"] in ROUTES else "Not checked" for p in prs)
    repos = Counter(p["repo"] for p in prs)
    pairs = set()
    for p in prs:
        for o in p["overlap"]["with"]:
            pairs.add(tuple(sorted((p["url"], o["url"]))))
    return {"prs_found": len(prs) + len(result.get("not_scored") or []), "prs_scored": len(prs),
            "risk": {k: risk.get(k, 0) for k in (*RISKS, "UNKNOWN")},
            "routing": {k: routing.get(k, 0) for k in (*ROUTES, "Not checked")},
            "repos": dict(repos.most_common()),
            "overlap_pairs": len(pairs),
            "overlap_unchecked": sum(1 for p in prs if not p["overlap"]["checked"]),
            "authors": dict(Counter(p["author"] for p in prs).most_common())}


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

_RISK_ORDER = {"HIGH": 0, "UNKNOWN": 1, "MED": 2, "LOW": 3}
_ROUTE_ORDER = {ROUTE_FIX: 0, ROUTE_LIVE: 1, ROUTE_UNIT: 2}


def sorted_prs(result: dict) -> list[dict]:
    return sorted(result["prs"], key=lambda p: (_RISK_ORDER.get(p["risk"]["tier"], 9),
                                                _ROUTE_ORDER.get(p["routing"]["route"], -1), p["repo"],
                                                -(p["number"] or 0)))


def headline(result: dict) -> str:
    if result["status"] == "not_checked":
        return f"Swarm PRs: not checked ({result['reason']})"
    s = result["summary"]
    return (f"Swarm PRs: {s['prs_found']} found, {s['prs_scored']} scored · "
            f"risk HIGH {s['risk']['HIGH']} / MED {s['risk']['MED']} / LOW {s['risk']['LOW']}"
            + (f" / unknown {s['risk']['UNKNOWN']}" if s['risk']['UNKNOWN'] else "")
            + f" · overlap pairs {s['overlap_pairs']}")


def _safe_url(url: Any) -> str | None:
    u = str(url or "")
    return u if re.fullmatch(r"https://github\.com/[A-Za-z0-9_.\-]+/[A-Za-z0-9_.\-]+/pull/\d+", u) else None


def _e(x: Any) -> str:
    return html.escape(str(x if x is not None else ""), quote=True)


def _slug(x: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(x).lower()).strip("-") or "none"


def _link(url: Any, text: str) -> str:
    safe = _safe_url(url)
    if not safe:
        return _e(text)
    return f'<a href="{_e(safe)}" target="_blank" rel="noopener noreferrer">{_e(text)}</a>'


_CSS = """
:root{--bg:#0b0f17;--panel:#121826;--panel2:#182032;--line:#243049;--text:#e6ebf5;--mute:#8b97b0;
--high:#ff5d6c;--med:#ffb547;--low:#3ddc97;--unk:#a78bfa;--fix:#ff7a59;--live:#5aa9ff;--unit:#3ddc97;--acc:#7c9cff}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);
font:14px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif}
header{padding:28px 32px 8px}h1{margin:0;font-size:22px;letter-spacing:.2px}
.sub{color:var(--mute);margin-top:4px;font-size:13px}
.banner{margin:16px 32px;padding:14px 16px;border-radius:10px;border:1px solid var(--high);
background:rgba(255,93,108,.08);color:#ffc2c8}
.banner.partial{border-color:var(--med);background:rgba(255,181,71,.08);color:#ffe0ad}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;padding:16px 32px}
.kpi{background:linear-gradient(180deg,var(--panel2),var(--panel));border:1px solid var(--line);
border-radius:12px;padding:14px 16px}.kpi .v{font-size:26px;font-weight:650}
.kpi .l{color:var(--mute);font-size:12px;text-transform:uppercase;letter-spacing:.6px}
.kpi.high .v{color:var(--high)}.kpi.med .v{color:var(--med)}.kpi.low .v{color:var(--low)}
.kpi.fix .v{color:var(--fix)}.kpi.live .v{color:var(--live)}.kpi.unit .v{color:var(--unit)}
.filters{padding:4px 32px 8px;display:flex;flex-direction:column;gap:8px}
.group{display:flex;flex-wrap:wrap;gap:6px;align-items:center}.group .gl{color:var(--mute);font-size:12px;
width:64px;text-transform:uppercase;letter-spacing:.6px}
.pill{border:1px solid var(--line);background:var(--panel);color:var(--text);border-radius:999px;
padding:4px 11px;font-size:12px;cursor:pointer}.pill.on{border-color:var(--acc);background:rgba(124,156,255,.18)}
.pill .n{color:var(--mute);margin-left:4px}
main{padding:8px 32px 40px}.card{background:var(--panel);border:1px solid var(--line);border-radius:12px;
margin:10px 0;padding:14px 16px}.card.hide{display:none}
.row1{display:flex;gap:10px;align-items:baseline;flex-wrap:wrap}.row1 a{color:var(--text);font-weight:600;
text-decoration:none}.row1 a:hover{text-decoration:underline}.repo{color:var(--mute);font-size:12px}
.tag{font-size:11px;font-weight:700;border-radius:6px;padding:2px 7px;letter-spacing:.4px}
.t-HIGH{background:rgba(255,93,108,.15);color:var(--high)}.t-MED{background:rgba(255,181,71,.15);color:var(--med)}
.t-LOW{background:rgba(61,220,151,.15);color:var(--low)}.t-UNKNOWN{background:rgba(167,139,250,.15);color:var(--unk)}
.r-fix{background:rgba(255,122,89,.15);color:var(--fix)}.r-live{background:rgba(90,169,255,.15);color:var(--live)}
.r-unit{background:rgba(61,220,151,.15);color:var(--unit)}.r-nc{background:rgba(167,139,250,.15);color:var(--unk)}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:10px 18px;margin-top:10px}
.sec h4{margin:0 0 4px;font-size:11px;color:var(--mute);text-transform:uppercase;letter-spacing:.6px}
.sec ul{margin:0;padding-left:16px}.sec li{margin:1px 0;word-break:break-word}.sec a{color:var(--acc)}
.meta{color:var(--mute);font-size:12px;margin-top:2px}
footer{color:var(--mute);font-size:12px;padding:0 32px 32px}
.empty{color:var(--mute);padding:20px 0}
"""

_JS = """
(function(){
  var active={risk:null,route:null,repo:null};
  function apply(){
    var shown=0;
    document.querySelectorAll('.card[data-risk]').forEach(function(c){
      var ok=(!active.risk||c.dataset.risk===active.risk)&&(!active.route||c.dataset.route===active.route)
        &&(!active.repo||c.dataset.repo===active.repo);
      c.classList.toggle('hide',!ok); if(ok){shown++;}
    });
    var s=document.getElementById('shown'); if(s){s.textContent=shown;}
  }
  document.querySelectorAll('.pill[data-k]').forEach(function(p){
    p.addEventListener('click',function(){
      var k=p.dataset.k,v=p.dataset.v;
      active[k]=(active[k]===v||v==='')?null:v;
      document.querySelectorAll('.pill[data-k="'+k+'"]').forEach(function(q){
        q.classList.toggle('on',(active[k]===null&&q.dataset.v==='')||q.dataset.v===active[k]);
      });
      apply();
    });
  });
  apply();
})();
"""


def _route_class(route_name: str) -> str:
    return {ROUTE_FIX: "r-fix", ROUTE_LIVE: "r-live", ROUTE_UNIT: "r-unit"}.get(route_name, "r-nc")


def _route_key(route_name: str) -> str:
    return route_name if route_name in ROUTES else "Not checked"


def _ul(items: Iterable[str]) -> str:
    items = list(items)
    if not items:
        return "<ul><li>none</li></ul>"
    return "<ul>" + "".join(f"<li>{x}</li>" for x in items) + "</ul>"


def render_html(result: dict) -> str:
    """One self-contained page: no external scripts, styles or fonts. Every
    piece of PR text is escaped; links are only github.com PR URLs."""
    p = result["params"]
    title = "Swarm PR radar"
    scope = ", ".join(p.get("repos") or []) or ", ".join(p.get("orgs") or [])
    sub = (f"{_e(scope)} · open PRs updated since {_e(p.get('since'))} ({_e(p.get('days'))} days)"
           + (f" · authors {_e(', '.join(p['authors']))}" if p.get("authors") else "")
           + f" · generated {_e(result.get('generated_at'))}")
    parts = [f"<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
             f"<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
             f"<meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; "
             f"style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src data:\">"
             f"<title>{title}</title><style>{_CSS}</style></head><body>",
             f"<header><h1>{title}</h1><div class=\"sub\">{sub}</div></header>"]
    gh = result.get("github") or {}
    if result["status"] == "not_checked":
        parts.append(f"<div class=\"banner\"><b>Not checked</b> ({_e(result['reason'])}). "
                     "No PR list was read, so this page shows no counts: it is not a clean result.</div>")
        parts.append(f"<footer>GitHub GraphQL calls used: {_e(gh.get('graphql_calls'))} "
                     f"({_e(gh.get('points'))} points).</footer></body></html>")
        return "".join(parts)
    s = result["summary"]
    if result["status"] == "partial":
        notes = list(result.get("notes") or [])
        bad = [x for x in result["prs"] if not x.get("checked")]
        if bad:
            notes.append(f"{len(bad)} PR(s) not checked; they show as Not checked, never as safe")
        if s["overlap_unchecked"]:
            notes.append(f"overlap not checked for {s['overlap_unchecked']} PR(s)")
        parts.append("<div class=\"banner partial\"><b>Partial read.</b> " + _e("; ".join(notes)) + "</div>")
    kpis = [("", "PRs found", s["prs_found"]), ("high", "HIGH risk", s["risk"]["HIGH"]),
            ("med", "MED risk", s["risk"]["MED"]), ("low", "LOW risk", s["risk"]["LOW"]),
            ("fix", ROUTE_FIX, s["routing"][ROUTE_FIX]), ("live", ROUTE_LIVE, s["routing"][ROUTE_LIVE]),
            ("unit", ROUTE_UNIT, s["routing"][ROUTE_UNIT]), ("", "Overlap pairs", s["overlap_pairs"])]
    if s["routing"]["Not checked"]:
        kpis.append(("", "Not checked", s["routing"]["Not checked"]))
    parts.append("<section class=\"kpis\">" + "".join(
        f"<div class=\"kpi {c}\"><div class=\"v\">{_e(v)}</div><div class=\"l\">{_e(label)}</div></div>"
        for c, label, v in kpis) + "</section>")

    def pills(key: str, label: str, counts: dict) -> str:
        out = [f"<div class=\"group\"><span class=\"gl\">{_e(label)}</span>"
               f"<button class=\"pill on\" data-k=\"{key}\" data-v=\"\">All</button>"]
        for v, n in counts.items():
            if n:
                out.append(f"<button class=\"pill\" data-k=\"{key}\" data-v=\"{_e(_slug(v))}\">{_e(v)}"
                           f"<span class=\"n\">{_e(n)}</span></button>")
        return "".join(out) + "</div>"

    parts.append("<section class=\"filters\">" + pills("risk", "Risk", s["risk"])
                 + pills("route", "Routing", s["routing"]) + pills("repo", "Repo", s["repos"])
                 + f"<div class=\"meta\">Showing <span id=\"shown\">{len(result['prs'])}</span> of "
                   f"{len(result['prs'])} scored PRs</div></section><main>")
    if not result["prs"]:
        parts.append("<div class=\"empty\">No AI/Swarm PRs detected in a complete read of this window.</div>")
    for pr in sorted_prs(result):
        tier, rt = pr["risk"]["tier"], pr["routing"]["route"]
        head = (f"<div class=\"row1\"><span class=\"tag t-{_e(tier)}\">{_e(tier)}</span>"
                f"<span class=\"tag {_route_class(rt)}\">{_e(rt)}</span>"
                f"{_link(pr['url'], f'#{pr['number']} {pr['title']}')}"
                f"<span class=\"repo\">{_e(pr['repo'])} · {_e(pr['author'])} · {_e(pr['branch'])}</span></div>")
        sections = [("Why it's a target", _ul(_e(x) for x in pr["detected"])),
                    ("Routing reasons", _ul(_e(x) for x in pr["routing"]["reasons"])),
                    ("Risk reasons", _ul(_e(x) for x in pr["risk"]["reasons"]))]
        if pr.get("checked"):
            ci, rv = pr["ci"], pr["reviews"]
            ci_items = [_e(ci["summary"])] + [f"failing: {_e(x)}" for x in ci["failing"]] \
                + [f"pending: {_e(x)}" for x in ci["pending"]] \
                + [f"optional failing: {_e(x)}" for x in ci["optional_failing"]] \
                + [f"approval gate: {_e(x)}" for x in ci.get("approval_gates", [])]
            sections.append(("CI", _ul(ci_items)))
            rv_items = [f"decision: {_e(rv['decision'] or 'none')}"]
            for name, b in rv["bots"].items():
                state = ", ".join(x for x in [b["review"] and f"review {b['review']}",
                                               b["check"] and f"check {b['check']}"] if x) or "seen"
                rv_items.append(f"{_e(name)}: {_e(state)}" + (f" · <b>active</b>: {_e(', '.join(b['active']))}"
                                                               if b["active"] else ""))
            for lg, st in rv["humans"].items():
                rv_items.append(f"{_e(lg)}: {_e(st)}")
            if rv["human_requested"]:
                rv_items.append("requested: " + _e(", ".join(rv["human_requested"])))
            sections.append(("Reviews", _ul(rv_items)))
            sections.append(("Test proof", _ul([_e(pr["proof"]["summary"])])))
            ov = pr["overlap"]
            ov_items = [_e(ov["status"])] + [
                f"{_link(o['url'], '#' + str(o['number']) + ' ' + o['title'])} · {_e(o['author'])} · "
                f"{_e(', '.join(o['shared'][:4]))}{_e(' …' if len(o['shared']) > 4 else '')}" for o in ov["with"]] + [
                f"docs/manifests only: {_link(o['url'], '#' + str(o['number']) + ' ' + o['title'])} · "
                f"{_e(', '.join(o['shared'][:2]))}" for o in ov.get("incidental", [])]
            sections.append(("Overlap", _ul(ov_items)))
        body = "<div class=\"grid\">" + "".join(
            f"<div class=\"sec\"><h4>{_e(h)}</h4>{c}</div>" for h, c in sections) + "</div>"
        diff = (f"<div class=\"meta\">+{_e(pr.get('additions'))}/-{_e(pr.get('deletions'))} · "
                f"{_e(pr.get('changed_files'))} files · updated {_e(pr.get('updated_at'))}"
                + (" · draft" if pr.get("draft") else "") + "</div>") if pr.get("checked") else ""
        parts.append(f"<div class=\"card\" data-risk=\"{_e(_slug(tier))}\" "
                     f"data-route=\"{_e(_slug(_route_key(rt)))}\" data-repo=\"{_e(_slug(pr['repo']))}\">"
                     f"{head}{diff}{body}</div>")
    if result.get("not_scored"):
        parts.append("<div class=\"card\"><div class=\"sec\"><h4>Detected but not scored (--limit)</h4>"
                     + _ul(f"{_link(x['url'], x['title'])} · {_e(x['repo'])}" for x in result["not_scored"])
                     + "</div></div>")
    parts.append("</main>")
    parts.append(f"<footer>Zero-LLM, read-only. GitHub GraphQL calls used: {_e(gh.get('graphql_calls'))} of "
                 f"{_e(gh.get('max_calls'))} ({_e(gh.get('points'))} points; {_e(gh.get('remaining'))} left). "
                 f"Search scanned {_e((result.get('search') or {}).get('scanned'))} open PRs.</footer>")
    parts.append(f"<script>{_JS}</script></body></html>")
    return "".join(parts)
