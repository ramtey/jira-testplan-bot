"""
GitHub API client for fetching PR information and code diffs.

This module integrates with GitHub to enrich test plan context with:
- PR descriptions and titles
- Code diffs (what changed)
- File change statistics
- Modified file paths

Every request follows redirects: GitHub answers a renamed or transferred
repo's old name with a 301 to the new one (same commit ids), and a read that
stopped at the 301 reported a moved repo as unreadable. A move that rewrote
history is not a redirect; see repo_moves.py (n60).
"""

import asyncio
import collections
import logging
import re
import time
from dataclasses import dataclass

import httpx

from .config import settings

logger = logging.getLogger(__name__)

# Cap on how long a single search will block on a rate-limit backoff. A plan
# generation already runs for minutes, so a short wait is worth the evidence;
# waiting out a full window is not, and the critic degrades honestly instead.
_MAX_SEARCH_BACKOFF_SECONDS = 15.0

# GitHub's code-search quota: 10 requests per minute, far tighter than the
# 5000/hour `core` budget the rest of this client spends. A plan issues one
# search per recheckable grounding warning *plus* one per control-naming
# regression-checklist line, so an ordinary ticket blows through it in a
# burst and the regression critic — the last pass to run — is the one left
# with no evidence. Pace the calls instead of discovering the wall.
_CODE_SEARCH_LIMIT = 10
_CODE_SEARCH_WINDOW_SECONDS = 60.0

# Minimum gap between two code searches. GitHub's secondary rate limits
# police burstiness separately from the published quota — ten searches in
# six seconds trips them even with budget left — and a second apart is the
# spacing GitHub's own docs ask for.
_MIN_SEARCH_INTERVAL_SECONDS = 1.0

# Slack added to a stated reset before trusting it.
_RESET_CUSHION_SECONDS = 2.0

# How long a search will wait for a pacing slot before giving up. Sized to ride
# out one full window and no more: a plan needing 18 searches should take the
# extra minute and come back with its regression checklist actually checked,
# rather than return in six seconds having skipped eight lines. That trade is
# the whole reason the critic exists — the plan is a document a tester acts on,
# and generation already runs for minutes.
#
# It is still a bound, not "wait forever": each call waits at most one window,
# so the cost grows linearly with searches and cannot stall a generation
# indefinitely behind someone else's quota.
_MAX_SEARCH_WAIT_SECONDS = _CODE_SEARCH_WINDOW_SECONDS + 10.0


class GitHubAuthError(Exception):
    """Raised when GitHub returns 401 or 403 auth-related errors."""

    def __init__(self, message: str, status_code: int, error_type: str = "invalid") -> None:
        """
        Initialize GitHubAuthError.

        Args:
            message: Error message
            status_code: HTTP status code (401 or 403)
            error_type: Type of error - "invalid", "expired", "insufficient_permissions", "rate_limited"
        """
        super().__init__(message)
        self.status_code = status_code
        self.error_type = error_type


class GitHubSearchThrottled(Exception):
    """Raised when GitHub's code-search endpoint refuses us for rate reasons.

    Deliberately NOT a subclass of GitHubAuthError. A throttled search and a
    search that legitimately found nothing are different facts, and conflating
    them is what let the code-grounding critic report "no evidence in code"
    when it had in fact never been allowed to look. Callers that can degrade
    gracefully must still be able to tell which happened.
    """

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class GitHubSearchFailed(GitHubSearchThrottled):
    """GitHub code search answered with an error that is not a rate limit (5xx,
    a 403 or 422 it gave no reason for). Like a throttle it means "the search
    did not run", never "nothing matched": a deployments search that came back
    500 used to read as "agent-coach has no deploy source" (n73). A subclass,
    so every caller that already tells a throttle from "no matches" tells
    this one too.
    """


class _CodeSearchRateLimiter:
    """Process-wide pacing for GitHub code search.

    Two things this has to get right, both learned the hard way on 2026-09-18:

    *Whose budget.* Module-level state, not per-client: the code-grounding
    critic and the regression-grounding critic each construct their own
    ``GitHubClient``, and GitHub bills the quota to the token, not the object.
    A per-instance budget lets the second critic spend one the first already
    exhausted, which is exactly the observed failure.

    *Whose clock.* The quota is a **fixed** 60s window with a server-side
    reset — ``x-ratelimit-reset`` is an absolute epoch and the resource is
    named ``code_search``. A locally-guessed sliding window drifts out of
    phase with it and refuses calls GitHub would have allowed while allowing
    calls it refuses. So the authority here is GitHub's own headers, fed back
    by ``note_response``; the local window is only the estimate used before
    any header has been seen.
    """

    def __init__(self, limit: int, window: float) -> None:
        self._limit = limit
        self._window = window
        self._calls: collections.deque[float] = collections.deque()
        self._lock = asyncio.Lock()
        # Set when GitHub itself refuses us. Kept separate from the call log
        # because GitHub's reset can be far longer than our window — a spent
        # secondary limit has quoted 2.8 days — and a window-shaped budget
        # cannot express that.
        self._blocked_until = 0.0
        # Last thing GitHub told us about the code_search resource.
        self._remaining: int | None = None
        self._reset_at = 0.0  # monotonic
        self._last_call = 0.0

    def _prune(self, now: float) -> None:
        while self._calls and now - self._calls[0] >= self._window:
            self._calls.popleft()

    def _wait_needed(self, now: float) -> float:
        """Seconds to wait before the next search may be issued."""
        # 1. An explicit refusal outranks everything.
        wait = max(0.0, self._blocked_until - now)

        # 2. GitHub's own accounting, when we have it. The cushion matters:
        #    waking exactly on the stated reset still drew a 403 in testing —
        #    our clock and GitHub's disagree by a little, and the boundary is
        #    not worth arriving early for.
        if self._remaining is not None and self._remaining <= 0:
            wait = max(wait, (self._reset_at - now) + _RESET_CUSHION_SECONDS)
        elif self._remaining is None:
            # 3. No headers yet this process — fall back to the local window.
            self._prune(now)
            if len(self._calls) >= self._limit:
                wait = max(wait, self._window - (now - self._calls[0]))

        # 4. Space requests out regardless. GitHub's *secondary* limits punish
        #    bursts independently of the published quota, and a plan that
        #    fires ten searches in six seconds trips them even with budget
        #    left. A second apart is GitHub's own documented guidance.
        wait = max(wait, _MIN_SEARCH_INTERVAL_SECONDS - (now - self._last_call))
        return max(0.0, wait)

    async def acquire(self) -> None:
        """Reserve a slot, waiting if the quota or the spacing rule says to.

        Raises:
            GitHubSearchThrottled: the wait would exceed
                ``_MAX_SEARCH_WAIT_SECONDS``. Raising the same exception the
                HTTP 403/429 path raises is what lets callers treat "we paced
                ourselves out" and "GitHub refused us" identically — both mean
                the search did not run, and neither is evidence about the code.
        """
        async with self._lock:
            now = time.monotonic()
            wait = self._wait_needed(now)

            if wait > _MAX_SEARCH_WAIT_SECONDS:
                raise GitHubSearchThrottled(
                    f"code-search budget spent; next slot in {wait:.0f}s",
                    retry_after=wait,
                )
            if wait > 0:
                logger.info("code search paced: waiting %.1fs for the next slot", wait)
                await asyncio.sleep(wait)
                now = time.monotonic()

            # Spend the slot optimistically; note_response corrects us.
            if self._remaining is not None:
                self._remaining -= 1
            self._prune(now)
            self._calls.append(now)
            self._last_call = now

    def note_response(self, response: httpx.Response) -> None:
        """Adopt GitHub's accounting for the code_search resource.

        Ignores responses for other resources: the same client spends the
        5000/hour ``core`` budget on file fetches, and letting those headers
        overwrite the code-search state would report a budget that is almost
        never near zero.
        """
        if response.headers.get("x-ratelimit-resource") not in (None, "code_search"):
            return
        remaining = response.headers.get("x-ratelimit-remaining")
        reset = response.headers.get("x-ratelimit-reset")
        if remaining is None or reset is None:
            return
        try:
            self._remaining = int(remaining)
            # Absolute epoch -> monotonic, so a clock adjustment cannot strand us.
            self._reset_at = time.monotonic() + max(0.0, float(reset) - time.time())
        except ValueError:
            return

    def note_external_throttle(self, retry_after: float) -> None:
        """Treat a 403/429 from GitHub as proof the window is spent.

        Blocks every caller until GitHub's stated reset, so the rest of the
        pass stops issuing requests that can only fail instead of each one
        discovering the throttle for itself.
        """
        self._blocked_until = time.monotonic() + max(0.0, retry_after)


_code_search_limiter = _CodeSearchRateLimiter(
    _CODE_SEARCH_LIMIT, _CODE_SEARCH_WINDOW_SECONDS
)


def reset_code_search_limiter() -> None:
    """Drop the pacing state. For tests — the budget is process-wide."""
    global _code_search_limiter
    _code_search_limiter = _CodeSearchRateLimiter(
        _CODE_SEARCH_LIMIT, _CODE_SEARCH_WINDOW_SECONDS
    )


@dataclass
class FileChange:
    """Represents a file change in a pull request."""

    filename: str
    status: str  # "added", "modified", "removed", "renamed"
    additions: int
    deletions: int
    changes: int
    patch: str | None = None  # The actual diff patch (optional, can be large)


@dataclass
class PRComment:
    """Represents a comment on a pull request."""

    author: str
    body: str
    created_at: str
    comment_type: str  # "conversation" or "review_comment"


@dataclass
class PRDetails:
    """Detailed PR information from GitHub."""

    number: int
    title: str
    description: str | None
    state: str  # "open", "closed", "merged"
    merged: bool
    files_changed: list[FileChange]
    total_additions: int
    total_deletions: int
    total_changes: int
    comments: list[PRComment]
    author: str | None = None  # GitHub login of the PR author
    merged_at: str | None = None  # ISO 8601 timestamp; only set when merged=True
    # Tip commit of the PR branch. Recorded per run as provenance so a reader
    # can tell exactly which revision a plan's cases were written against —
    # a PR number alone keeps moving after the plan is posted.
    head_sha: str | None = None
    # Commit the merge produced on the base branch; None for unmerged PRs.
    merge_commit_sha: str | None = None
    # The base branch commit the PR was opened against. The ticket's "before"
    # code is the merge base of its first PR (rule T), found from this.
    base_sha: str | None = None


@dataclass
class RepositoryContext:
    """Repository documentation and context for test plan generation."""

    readme_content: str | None = None
    test_examples: list[str] | None = None  # Paths to example test files
    # Contents of a few existing unit/spec files so the planner can flag test
    # cases that are already covered by automated tests. Each entry:
    # {"path": "src/foo.test.ts", "content": "<source, truncated>"}.
    unit_test_sources: list[dict] | None = None
    testid_reference: str | None = None     # Auto-generated testID map (from .agents/skills/simulator-testing/references/testid-reference.md)
    screen_guide: str | None = None         # Screen navigation guide (from .agents/skills/simulator-testing/references/screen-guide.md)


class GitHubClient:
    """Client for interacting with GitHub API."""

    def __init__(self, token: str | None = None):
        """
        Initialize GitHub client.

        Args:
            token: GitHub personal access token (optional)
        """
        self.token = token or settings.github_token
        self.base_url = "https://api.github.com"
        # Code search is capped at 10 requests/minute, and one plan generation
        # can want more than that (test-file discovery per repo, then one
        # search per recheckable warning per repo). Memoize per (repo, query)
        # for the life of the client so a repeated query is free.
        self._code_search_cache: dict[tuple[str, str, int], list[dict]] = {}
        # ``{pr_url: {"kind", "status", "message"}}``: why ``fetch_pr_details``
        # last returned None for a URL (``_fetch_pr_details``).
        self.pr_read_failures: dict[str, dict] = {}

    def _headers(self) -> dict:
        """Build headers for GitHub API requests."""
        headers = {
            "Accept": "application/vnd.github.v3+json",
            "User-Agent": "jira-testplan-bot",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    def _parse_auth_error(self, response: httpx.Response) -> tuple[str, str]:
        """
        Parse authentication error from GitHub response.

        Returns:
            Tuple of (error_message, error_type)
        """
        error_msg = ""
        try:
            error_data = response.json()
            error_msg = error_data.get("message", "")
        except Exception:
            pass

        # Detect specific error types
        if response.status_code == 401:
            if "Bad credentials" in error_msg:
                return (
                    "GitHub token is invalid. Please generate a new Personal Access Token at https://github.com/settings/tokens",
                    "invalid"
                )
            elif "token" in error_msg.lower() and "expired" in error_msg.lower():
                return (
                    "GitHub token has expired. Please generate a new Personal Access Token at https://github.com/settings/tokens",
                    "expired"
                )
            else:
                return (
                    "GitHub authentication failed. Check your GITHUB_TOKEN in .env",
                    "invalid"
                )
        elif response.status_code == 403:
            if "rate limit" in error_msg.lower():
                return (
                    "GitHub API rate limit exceeded. Wait and try again later.",
                    "rate_limited"
                )
            else:
                return (
                    "GitHub token lacks required permissions. Ensure 'repo' scope is enabled at https://github.com/settings/tokens",
                    "insufficient_permissions"
                )
        else:
            return (f"GitHub API error: {error_msg}", "invalid")

    def _parse_blob_url(self, url: str) -> tuple[str, str, str, str, int | None, int | None] | None:
        """
        Parse a GitHub blob URL into (owner, repo, ref, path, start_line, end_line).

        Handles URLs like:
          https://github.com/owner/repo/blob/main/src/foo.py
          https://github.com/owner/repo/blob/abc1234/src/foo.py#L42-L50
        """
        pattern = r"github\.com/([^/]+)/([^/]+)/blob/([^/]+)/([^#\s>\"'\)]+)(?:#L(\d+)(?:-L(\d+))?)?"
        match = re.search(pattern, url)
        if not match:
            return None
        owner, repo, ref, path = match.group(1), match.group(2), match.group(3), match.group(4)
        path = path.rstrip(".,;)>]\"'")
        start_line = int(match.group(5)) if match.group(5) else None
        end_line = int(match.group(6)) if match.group(6) else None
        return owner, repo, ref, path, start_line, end_line

    def _parse_commit_url(self, url: str) -> tuple[str, str, str] | None:
        """Parse a GitHub commit URL into (owner, repo, sha)."""
        pattern = r"github\.com/([^/]+)/([^/]+)/commit/([0-9a-f]{7,40})"
        match = re.search(pattern, url)
        if not match:
            return None
        return match.group(1), match.group(2), match.group(3)

    async def fetch_file_from_blob_url(self, url: str) -> dict | None:
        """
        Fetch file content from a GitHub blob URL.

        If the URL includes a line anchor (#L42 or #L42-L50), returns only that
        region with surrounding context. Otherwise returns the full file capped
        at 200 lines.

        Returns a dict with keys: path, ref, content, and optionally lines.
        """
        parsed = self._parse_blob_url(url)
        if not parsed:
            return None
        owner, repo, ref, path, start_line, end_line = parsed

        import base64
        api_url = f"{self.base_url}/repos/{owner}/{repo}/contents/{path}?ref={ref}"
        try:
            async with httpx.AsyncClient(follow_redirects=True, timeout=30.0) as client:
                response = await client.get(api_url, headers=self._headers())
                if response.status_code != 200:
                    logger.warning(f"GitHub file fetch returned {response.status_code} for {url}")
                    return None
                data = response.json()
                content = base64.b64decode(data.get("content", "")).decode("utf-8")
        except Exception as e:
            logger.warning(f"Failed to fetch file from blob URL {url}: {e}")
            return None

        lines = content.splitlines()

        if start_line:
            ctx = 10
            lo = max(0, start_line - 1 - ctx)
            hi = min(len(lines), (end_line or start_line) + ctx)
            snippet = "\n".join(f"{i + 1}: {line}" for i, line in enumerate(lines[lo:hi], start=lo))
            label = f"L{start_line}" + (f"-L{end_line}" if end_line else "")
            return {"path": path, "ref": ref, "content": snippet, "lines": label}

        MAX_LINES = 200
        if len(lines) > MAX_LINES:
            content = "\n".join(lines[:MAX_LINES]) + f"\n... (truncated — {len(lines)} total lines)"
        return {"path": path, "ref": ref, "content": content}

    async def fetch_commit_from_url(self, url: str) -> dict | None:
        """
        Fetch a commit's metadata and diff from a GitHub commit URL.

        Returns a dict with keys: sha, message, files (list of changed files with patches).
        Patches are capped at 2 KB each and at most 10 files are included.
        """
        parsed = self._parse_commit_url(url)
        if not parsed:
            return None
        owner, repo, sha = parsed

        api_url = f"{self.base_url}/repos/{owner}/{repo}/commits/{sha}"
        try:
            async with httpx.AsyncClient(follow_redirects=True, timeout=30.0) as client:
                response = await client.get(api_url, headers=self._headers())
                if response.status_code != 200:
                    logger.warning(f"GitHub commit fetch returned {response.status_code} for {url}")
                    return None
                data = response.json()
        except Exception as e:
            logger.warning(f"Failed to fetch commit from URL {url}: {e}")
            return None

        commit_msg = data.get("commit", {}).get("message", "").split("\n")[0]
        files = [
            {
                "filename": f["filename"],
                "status": f["status"],
                "additions": f["additions"],
                "deletions": f["deletions"],
                "patch": f.get("patch", "")[:2000],
            }
            for f in data.get("files", [])[:10]
        ]
        return {"sha": sha[:8], "message": commit_msg, "files": files}

    # GitHub's documented code-search allowance is 10 requests/minute, and it
    # also applies an undocumented secondary limit to bursts. Both come back as
    # 403, so status alone can't distinguish them from a permissions failure —
    # the rate-limit headers can.
    _SEARCH_THROTTLE_STATUSES = (403, 429)

    @staticmethod
    def _throttle_retry_after(response: httpx.Response) -> float | None:
        """Seconds to wait, if this response is a rate-limit refusal.

        Returns None when the response isn't rate-related, which is how the
        caller tells a throttle apart from a genuine permissions 403.
        """
        if response.status_code not in GitHubClient._SEARCH_THROTTLE_STATUSES:
            return None

        retry_after = response.headers.get("retry-after")
        if retry_after:
            try:
                return max(0.0, float(retry_after))
            except ValueError:
                pass

        # Primary limit exhausted: remaining hits 0 and reset says when the
        # window rolls over.
        if response.headers.get("x-ratelimit-remaining") == "0":
            reset = response.headers.get("x-ratelimit-reset")
            if reset:
                try:
                    return max(0.0, float(reset) - time.time())
                except ValueError:
                    pass
            return 60.0

        # Secondary limit: no headers, but GitHub names it in the body.
        body = (response.text or "").lower()
        if "secondary rate limit" in body or "abuse detection" in body:
            return 60.0
        if "rate limit" in body:
            return 60.0
        return None

    @staticmethod
    def _retry_after_is_measured(response: httpx.Response) -> bool:
        """Whether GitHub actually told us when the window rolls over.

        ``_throttle_retry_after`` falls back to a flat 60s when it can only
        recognise a throttle from the body ("secondary rate limit"), and that
        guess must not be trusted the way a header is: secondary limits often
        clear in a couple of seconds, so treating the guess as authoritative
        would cancel a retry that would have succeeded. Only ``Retry-After``
        and ``X-RateLimit-Reset`` are measurements.
        """
        if response.headers.get("retry-after"):
            return True
        return bool(
            response.headers.get("x-ratelimit-remaining") == "0"
            and response.headers.get("x-ratelimit-reset")
        )

    async def search_relevant_files(self, repo: str, query: str, max_files: int = 3) -> list[dict]:
        """
        Search for code in a repo using GitHub code search, then fetch the content
        of the top matching files.

        Args:
            repo: Full "owner/repo" string (e.g. "acme/agent-calculator")
            query: Search terms derived from the ticket summary
            max_files: Maximum number of files to fetch content for

        Returns:
            List of dicts with keys: path, ref, content (same shape as fetch_file_from_blob_url)

        Raises:
            GitHubSearchThrottled: GitHub refused the search for rate reasons,
                after one backoff-and-retry. An empty return means the search
                ran and matched nothing — callers must not treat the two the
                same, since only one of them is evidence about the code.
        """
        import base64
        import urllib.parse

        cache_key = (repo, query, max_files)
        if cache_key in self._code_search_cache:
            return self._code_search_cache[cache_key]

        search_url = f"{self.base_url}/search/code?q={urllib.parse.quote(query)}+repo:{repo}&per_page={max_files}"
        results = []

        # Pace before spending the call. Checked after the cache so a repeated
        # query costs no budget.
        await _code_search_limiter.acquire()

        try:
            async with httpx.AsyncClient(follow_redirects=True, timeout=30.0) as client:
                response = await client.get(search_url, headers=self._headers())
                _code_search_limiter.note_response(response)

                # One backoff and retry — but only when the wait is one we are
                # actually willing to sit through. Sleeping the capped 15s when
                # GitHub has said the window rolls over in 50 guarantees the
                # retry lands inside the same window and fails: the old code
                # spent 15s per warning to learn nothing. If the reset is
                # further out than the cap, give up now and say so.
                retry_after = self._throttle_retry_after(response)
                if retry_after is not None:
                    _code_search_limiter.note_external_throttle(retry_after)
                    if (
                        retry_after > _MAX_SEARCH_BACKOFF_SECONDS
                        and self._retry_after_is_measured(response)
                    ):
                        raise GitHubSearchThrottled(
                            f"GitHub code search rate-limited for {repo} "
                            f"(status {response.status_code}); resets in "
                            f"{retry_after:.0f}s, longer than we will wait",
                            retry_after=retry_after,
                        )
                    wait = min(retry_after, _MAX_SEARCH_BACKOFF_SECONDS)
                    logger.warning(
                        "GitHub code search throttled for %s (status %d); "
                        "waiting %.1fs and retrying once",
                        repo, response.status_code, wait,
                    )
                    await asyncio.sleep(wait)
                    response = await client.get(search_url, headers=self._headers())
                    _code_search_limiter.note_response(response)
                    retry_after = self._throttle_retry_after(response)
                    if retry_after is not None:
                        _code_search_limiter.note_external_throttle(retry_after)
                        raise GitHubSearchThrottled(
                            f"GitHub code search rate-limited for {repo} "
                            f"(status {response.status_code}) after one retry",
                            retry_after=retry_after,
                        )

                if response.status_code != 200:
                    logger.warning(f"GitHub code search returned {response.status_code} for repo {repo}")
                    return []

                items = response.json().get("items", [])
                if not items:
                    self._code_search_cache[cache_key] = []
                    return []

                for item in items[:max_files]:
                    path = item.get("path", "")
                    # Use the default branch from the item's repository info
                    default_branch = item.get("repository", {}).get("default_branch", "main")
                    contents_url = f"{self.base_url}/repos/{repo}/contents/{path}?ref={default_branch}"

                    file_response = await client.get(contents_url, headers=self._headers())
                    if file_response.status_code != 200:
                        continue

                    data = file_response.json()
                    try:
                        content = base64.b64decode(data.get("content", "")).decode("utf-8")
                    except Exception:
                        continue

                    lines = content.splitlines()
                    MAX_LINES = 200
                    if len(lines) > MAX_LINES:
                        content = "\n".join(lines[:MAX_LINES]) + f"\n... (truncated — {len(lines)} total lines)"

                    results.append({"path": path, "ref": default_branch, "content": content})

        except GitHubSearchThrottled:
            # Must reach the caller — swallowing it here would restore exactly
            # the bug this method was changed to fix.
            raise
        except Exception as e:
            logger.warning(f"GitHub code search failed for repo {repo}: {e}")
            return results

        self._code_search_cache[cache_key] = results
        return results

    async def blame_line(
        self,
        repo: str,
        path: str,
        line: int,
        ref: str | None = None,
    ) -> dict | None:
        """
        Run `git blame` on a single line via the GitHub GraphQL API and return
        the introducing commit plus its associated PR (if any).

        Args:
            repo: "owner/repo" string.
            path: Repo-relative file path (e.g. "src/components/Foo.tsx").
            line: 1-indexed line number in the file.
            ref: Branch, tag, or commit to blame against. Defaults to HEAD.

        Returns:
            Dict with keys sha, short, message, date, author_name, author_email,
            pr_number, pr_title, pr_url — or None if blame cannot be resolved
            (missing token, unknown file, private repo without access, etc.).
        """
        if not self.token:
            return None
        if "/" not in repo or not path:
            return None
        owner, name = repo.split("/", 1)
        expression = f"{ref}:{path}" if ref else f"HEAD:{path}"
        # We need the branch/commit-ish for the blame() call itself — pass
        # `ref` when supplied, otherwise let GraphQL infer via `defaultBranchRef`.
        query = """
        query($owner: String!, $name: String!, $expr: String!, $blameExpr: String!, $path: String!) {
          repository(owner: $owner, name: $name) {
            object(expression: $blameExpr) {
              ... on Commit {
                blame(path: $path) {
                  ranges {
                    startingLine
                    endingLine
                    commit {
                      oid
                      abbreviatedOid
                      messageHeadline
                      committedDate
                      author { name email }
                      associatedPullRequests(first: 1) {
                        nodes { number title url }
                      }
                    }
                  }
                }
              }
            }
          }
        }
        """
        blame_expr = ref or "HEAD"
        variables = {
            "owner": owner,
            "name": name,
            "expr": expression,
            "blameExpr": blame_expr,
            "path": path,
        }
        try:
            async with httpx.AsyncClient(follow_redirects=True, timeout=30.0) as client:
                response = await client.post(
                    f"{self.base_url}/graphql",
                    headers={**self._headers(), "Content-Type": "application/json"},
                    json={"query": query, "variables": variables},
                )
                if response.status_code != 200:
                    logger.info(
                        f"GitHub blame GraphQL returned {response.status_code} for {repo}/{path}:{line}"
                    )
                    return None
                data = response.json()
        except Exception as e:
            logger.info(f"GitHub blame GraphQL failed for {repo}/{path}:{line}: {e}")
            return None

        obj = ((data.get("data") or {}).get("repository") or {}).get("object")
        if not obj:
            return None
        ranges = (obj.get("blame") or {}).get("ranges") or []
        for r in ranges:
            start = r.get("startingLine")
            end = r.get("endingLine")
            if not isinstance(start, int) or not isinstance(end, int):
                continue
            if start <= line <= end:
                commit = r.get("commit") or {}
                author = commit.get("author") or {}
                prs = (commit.get("associatedPullRequests") or {}).get("nodes") or []
                pr = prs[0] if prs else {}
                return {
                    "sha": commit.get("oid"),
                    "short": commit.get("abbreviatedOid"),
                    "message": commit.get("messageHeadline"),
                    "date": commit.get("committedDate"),
                    "author_name": author.get("name"),
                    "author_email": author.get("email"),
                    "pr_number": pr.get("number"),
                    "pr_title": pr.get("title"),
                    "pr_url": pr.get("url"),
                }
        return None

    def _parse_github_url(self, pr_url: str) -> tuple[str, str, int] | None:
        """
        Parse GitHub PR URL to extract owner, repo, and PR number.

        Args:
            pr_url: GitHub PR URL (e.g., https://github.com/owner/repo/pull/123)

        Returns:
            Tuple of (owner, repo, pr_number) or None if parsing fails
        """
        # Match: https://github.com/owner/repo/pull/123
        pattern = r"github\.com/([^/]+)/([^/]+)/pull/(\d+)"
        match = re.search(pattern, pr_url)

        if match:
            owner, repo, pr_number = match.groups()
            return (owner, repo, int(pr_number))

        logger.warning(f"Failed to parse GitHub PR URL: {pr_url}")
        return None

    async def fetch_user_profile(self, login: str) -> dict | None:
        """Fetch a GitHub user's display name and (public) email.

        `email` is only returned if the user has set it as public — which is
        rare. Callers should fall back to commit-based emails when this is None.
        """
        if not self.token or not login:
            return None
        url = f"{self.base_url}/users/{login}"
        try:
            async with httpx.AsyncClient(follow_redirects=True, timeout=15) as client:
                response = await client.get(url, headers=self._headers())
                if response.status_code != 200:
                    return None
                data = response.json()
                return {
                    "login": data.get("login"),
                    "name": data.get("name"),
                    "email": data.get("email"),
                }
        except Exception as e:
            logger.warning(f"Failed to fetch GitHub user profile for {login}: {e}")
            return None

    async def fetch_pr_author_commit_email(self, pr_url: str) -> str | None:
        """Return the git-author email of the most recent commit in a PR.

        Useful for mapping a PR opener to a real email address when their
        public profile email is hidden. GitHub's `noreply` emails are filtered
        out — they aren't searchable in Jira.
        """
        if not self.token:
            return None
        parsed = self._parse_github_url(pr_url)
        if not parsed:
            return None
        owner, repo, pr_number = parsed
        url = f"{self.base_url}/repos/{owner}/{repo}/pulls/{pr_number}/commits"
        try:
            async with httpx.AsyncClient(follow_redirects=True, timeout=15) as client:
                response = await client.get(url, headers=self._headers(), params={"per_page": 100})
                if response.status_code != 200:
                    return None
                commits = response.json() or []
        except Exception as e:
            logger.warning(f"Failed to fetch PR commits for {pr_url}: {e}")
            return None

        for commit in reversed(commits):
            email = (commit.get("commit", {}).get("author") or {}).get("email")
            if email and "noreply" not in email.lower():
                return email
        return None

    async def fetch_pr_metadata(self, pr_url: str) -> dict | None:
        """Read merge metadata without depending on files or comments enrichment."""
        parsed = self._parse_github_url(pr_url)
        if not self.token or not parsed:
            return None
        owner, repo, number = parsed
        try:
            async with httpx.AsyncClient(follow_redirects=True, timeout=10) as client:
                response = await client.get(
                    f"{self.base_url}/repos/{owner}/{repo}/pulls/{number}",
                    headers=self._headers(),
                )
                response.raise_for_status()
                data = response.json()
                return data if isinstance(data, dict) else None
        except (httpx.HTTPError, ValueError):
            logger.warning("Could not read merge metadata for %s", pr_url)
            return None

    async def fetch_pr_commit_messages(self, pr_url: str) -> list[str] | None:
        """Every commit message on a PR (first 300), or None when not read.

        None is "could not tell", never "no commit names the ticket": the
        build gate (build_targets.annotate_ticket_match) reports the two
        differently.
        """
        if not self.token:
            return None
        parsed = self._parse_github_url(pr_url)
        if not parsed:
            return None
        owner, repo, pr_number = parsed
        url = f"{self.base_url}/repos/{owner}/{repo}/pulls/{pr_number}/commits"
        messages: list[str] = []
        try:
            async with httpx.AsyncClient(follow_redirects=True, timeout=15) as client:
                for page in (1, 2, 3):
                    response = await client.get(url, headers=self._headers(),
                                                params={"per_page": 100, "page": page})
                    if response.status_code != 200:
                        return None
                    batch = response.json() or []
                    messages += [(c.get("commit") or {}).get("message") or "" for c in batch]
                    if len(batch) < 100:
                        break
        except Exception as e:
            logger.warning(f"Failed to fetch PR commits for {pr_url}: {e}")
            return None
        return messages

    async def _fetch_pr_comments(self, client: httpx.AsyncClient, owner: str, repo: str, pr_number: int) -> list[PRComment]:
        """
        Fetch all comments for a PR (conversation + review comments).

        Args:
            client: HTTP client to use
            owner: Repository owner
            repo: Repository name
            pr_number: PR number

        Returns:
            List of PRComment objects
        """
        comments = []

        try:
            # Fetch conversation comments (uses issues API since PRs are issues)
            issues_comments_url = f"{self.base_url}/repos/{owner}/{repo}/issues/{pr_number}/comments"
            conversation_response = await client.get(issues_comments_url, headers=self._headers())

            if conversation_response.status_code == 200:
                conversation_data = conversation_response.json()
                for comment in conversation_data:
                    comments.append(
                        PRComment(
                            author=comment.get("user", {}).get("login", "unknown"),
                            body=comment.get("body", ""),
                            created_at=comment.get("created_at", ""),
                            comment_type="conversation",
                        )
                    )

            # Fetch review comments (line-specific comments)
            review_comments_url = f"{self.base_url}/repos/{owner}/{repo}/pulls/{pr_number}/comments"
            review_response = await client.get(review_comments_url, headers=self._headers())

            if review_response.status_code == 200:
                review_data = review_response.json()
                for comment in review_data:
                    # Include file path context for review comments
                    body = comment.get("body", "")
                    file_path = comment.get("path", "")
                    if file_path:
                        body = f"[{file_path}] {body}"

                    comments.append(
                        PRComment(
                            author=comment.get("user", {}).get("login", "unknown"),
                            body=body,
                            created_at=comment.get("created_at", ""),
                            comment_type="review_comment",
                        )
                    )

            logger.info(f"Fetched {len(comments)} comments for PR #{pr_number}")
            return comments

        except Exception as e:
            logger.warning(f"Failed to fetch PR comments: {e}")
            return []

    async def fetch_pr_details(self, pr_url: str, include_patch: bool = False, include_comments: bool = True) -> PRDetails | None:
        """
        Fetch detailed PR information from GitHub.

        Args:
            pr_url: GitHub PR URL
            include_patch: Whether to include the actual diff patch (can be large)
            include_comments: Whether to fetch PR comments (conversation + review comments)

        Returns:
            PRDetails object or None if fetch fails
        """
        details, failure = await self._fetch_pr_details(pr_url, include_patch, include_comments)
        # Why the last read of this URL failed (SK-3020), for callers that
        # must say so. A later successful read clears it.
        failures = self.__dict__.setdefault("pr_read_failures", {})
        if failure is None:
            failures.pop(pr_url, None)
        else:
            failures[pr_url] = failure
        return details

    async def _fetch_pr_details(
        self, pr_url: str, include_patch: bool = False, include_comments: bool = True,
    ) -> tuple[PRDetails | None, dict | None]:
        """``(details, None)``, or ``(None, failure)`` saying why it was not read.

        ``failure`` is ``{"kind", "status", "message"}``; ``kind`` is
        ``not_found`` (404: the repo is archived, deleted or not visible to
        the token), ``forbidden`` (401/403 that is not a rate limit),
        ``rate_limited`` or ``transient`` (5xx, 408, timeouts, network: worth
        a retry), ``no_token``, ``bad_url`` or ``error`` (anything else: no
        claim either way). SK-3020: a bare None let an archived repo's PR read
        as "check GitHub/Jira access", the same as a GitHub outage.
        """
        if not self.token:
            logger.warning("GitHub token not configured - skipping PR details fetch")
            return None, {"kind": "no_token", "status": None, "message": "no GitHub token configured"}

        parsed = self._parse_github_url(pr_url)
        if not parsed:
            return None, {"kind": "bad_url", "status": None, "message": "not a GitHub PR URL"}

        owner, repo, pr_number = parsed

        try:
            async with httpx.AsyncClient(follow_redirects=True, timeout=30) as client:
                # Fetch PR details
                pr_url_api = f"{self.base_url}/repos/{owner}/{repo}/pulls/{pr_number}"
                pr_response = await client.get(pr_url_api, headers=self._headers())
                pr_response.raise_for_status()
                pr_data = pr_response.json()

                # Fetch PR files (changes)
                files_url = f"{self.base_url}/repos/{owner}/{repo}/pulls/{pr_number}/files"
                files_response = await client.get(files_url, headers=self._headers())
                files_response.raise_for_status()
                files_data = files_response.json()

                # Parse file changes
                file_changes = []
                total_additions = 0
                total_deletions = 0

                for file in files_data:
                    additions = file.get("additions", 0)
                    deletions = file.get("deletions", 0)
                    changes = file.get("changes", 0)

                    total_additions += additions
                    total_deletions += deletions

                    file_changes.append(
                        FileChange(
                            filename=file.get("filename", ""),
                            status=file.get("status", "unknown"),
                            additions=additions,
                            deletions=deletions,
                            changes=changes,
                            patch=file.get("patch") if include_patch else None,
                        )
                    )

                # Fetch PR comments if requested
                comments = []
                if include_comments:
                    comments = await self._fetch_pr_comments(client, owner, repo, pr_number)

                return PRDetails(
                    number=pr_data.get("number"),
                    title=pr_data.get("title", ""),
                    description=pr_data.get("body"),
                    state=pr_data.get("state", "unknown"),
                    merged=pr_data.get("merged", False),
                    files_changed=file_changes,
                    total_additions=total_additions,
                    total_deletions=total_deletions,
                    total_changes=total_additions + total_deletions,
                    comments=comments,
                    author=pr_data.get("user", {}).get("login"),
                    merged_at=pr_data.get("merged_at"),
                    head_sha=(pr_data.get("head") or {}).get("sha"),
                    merge_commit_sha=pr_data.get("merge_commit_sha"),
                    base_sha=(pr_data.get("base") or {}).get("sha"),
                ), None

        except httpx.HTTPStatusError as e:
            code = e.response.status_code
            try:
                reason = (e.response.json().get("message") or "")[:160]
            except (ValueError, AttributeError):
                reason = ""
            if code == 404:
                logger.warning(f"PR not found or no access: {pr_url}")
                return None, {"kind": "not_found", "status": 404, "message": reason or "Not Found"}
            limited = (code == 429 or e.response.headers.get("x-ratelimit-remaining") == "0"
                       or "rate limit" in reason.lower())
            if code in (401, 403):
                # GitHub's own message says which 403 this is; an org IP allow
                # list (off the VPN) reads exactly like a rate limit otherwise.
                logger.warning(f"GitHub refused {pr_url} ({code}): "
                               f"{reason or 'rate limit or insufficient permissions'}")
                if not limited:
                    return None, {"kind": "forbidden", "status": code, "message": reason}
            else:
                logger.error(f"Failed to fetch PR details from {pr_url}: {e}")
            if limited:
                return None, {"kind": "rate_limited", "status": code, "message": reason}
            if code >= 500 or code == 408:
                return None, {"kind": "transient", "status": code, "message": reason}
            return None, {"kind": "error", "status": code, "message": reason}
        except (httpx.TimeoutException, httpx.TransportError) as e:
            logger.error(f"Unexpected error fetching PR from {pr_url}: {e}")
            return None, {"kind": "transient", "status": None, "message": type(e).__name__}
        except Exception as e:
            logger.error(f"Unexpected error fetching PR from {pr_url}: {e}")
            return None, {"kind": "error", "status": None, "message": type(e).__name__}

    def format_pr_summary(self, pr_details: PRDetails) -> str:
        """
        Format PR details as a human-readable summary for LLM context.

        Args:
            pr_details: PR details from GitHub

        Returns:
            Formatted summary string
        """
        summary = f"**PR #{pr_details.number}: {pr_details.title}**\n"
        summary += f"Status: {pr_details.state}"
        if pr_details.merged:
            summary += " (merged)"
        summary += "\n\n"

        if pr_details.description:
            # Truncate long descriptions
            desc = pr_details.description[:500]
            if len(pr_details.description) > 500:
                desc += "..."
            summary += f"Description: {desc}\n\n"

        # File changes summary
        summary += f"**Code Changes ({len(pr_details.files_changed)} files changed):**\n"
        summary += f"- Total: +{pr_details.total_additions} additions, -{pr_details.total_deletions} deletions\n\n"

        # Group files by type/directory
        summary += "**Modified Files:**\n"
        for file_change in pr_details.files_changed[:20]:  # Limit to first 20 files
            status_icon = {
                "added": "✨",
                "modified": "📝",
                "removed": "🗑️",
                "renamed": "📛",
            }.get(file_change.status, "📄")

            summary += f"{status_icon} `{file_change.filename}` (+{file_change.additions}/-{file_change.deletions})\n"

        if len(pr_details.files_changed) > 20:
            summary += f"... and {len(pr_details.files_changed) - 20} more files\n"

        return summary

    async def fetch_repository_context(self, pr_url: str) -> RepositoryContext | None:
        """
        Fetch repository documentation and context from GitHub.

        Args:
            pr_url: GitHub PR URL (used to identify the repository)

        Returns:
            RepositoryContext object or None if fetch fails
        """
        if not self.token:
            logger.warning("GitHub token not configured - skipping repository context fetch")
            return None

        parsed = self._parse_github_url(pr_url)
        if not parsed:
            return None

        owner, repo, _ = parsed

        try:
            async with httpx.AsyncClient(follow_redirects=True, timeout=30) as client:
                # Fetch README.md
                readme_content = await self._fetch_file_content(client, owner, repo, "README.md")

                # Find test file examples
                test_examples = await self._find_test_files(client, owner, repo)

                # Fetch the contents of a few of those test files so the
                # planner can detect which generated cases are already covered
                # by existing unit/spec tests (and route them out of the manual
                # QA checklist). Cheap best-effort — skipped on any failure.
                unit_test_sources = await self._fetch_unit_test_sources(
                    client, owner, repo, test_examples
                )

                # Fetch simulator/UI testing context if present in this repo.
                # These files are created by the simulator-testing skill pattern.
                # Returns None silently for repos that don't use this convention.
                testid_reference = await self._fetch_file_content(
                    client, owner, repo,
                    ".agents/skills/simulator-testing/references/testid-reference.md",
                )
                screen_guide = await self._fetch_file_content(
                    client, owner, repo,
                    ".agents/skills/simulator-testing/references/screen-guide.md",
                )

                if testid_reference:
                    logger.info(f"Fetched testID reference from {owner}/{repo}")
                if screen_guide:
                    logger.info(f"Fetched screen guide from {owner}/{repo}")

                return RepositoryContext(
                    readme_content=readme_content,
                    test_examples=test_examples,
                    unit_test_sources=unit_test_sources,
                    testid_reference=testid_reference,
                    screen_guide=screen_guide,
                )

        except Exception as e:
            logger.warning(f"Failed to fetch repository context: {e}")
            return None

    async def _fetch_file_content(self, client: httpx.AsyncClient, owner: str, repo: str, file_path: str) -> str | None:
        """
        Fetch content of a specific file from the repository.

        Args:
            client: HTTP client to use
            owner: Repository owner
            repo: Repository name
            file_path: Path to the file in the repository

        Returns:
            File content as string or None if not found
        """
        try:
            # Try main branch first
            for branch in ["main", "master"]:
                url = f"{self.base_url}/repos/{owner}/{repo}/contents/{file_path}?ref={branch}"
                response = await client.get(url, headers=self._headers())

                if response.status_code == 200:
                    data = response.json()
                    # GitHub returns base64-encoded content
                    import base64
                    content = base64.b64decode(data.get("content", "")).decode("utf-8")
                    logger.info(f"Fetched {file_path} from {owner}/{repo}")
                    return content

            logger.info(f"File {file_path} not found in {owner}/{repo}")
            return None

        except Exception as e:
            logger.warning(f"Failed to fetch {file_path}: {e}")
            return None

    async def fetch_files_at_ref(
        self, repo: str, ref: str | None, paths: list[str], max_bytes: int = 300_000,
    ) -> dict[str, str]:
        """Fetch whole files from `repo` ("owner/name") at commit `ref`, or at
        the default branch when `ref` is None.

        Returns only the files that came back; a path that failed is absent,
        never an empty string, so a caller cannot mistake "could not read" for
        "the file is empty". Files over `max_bytes` are skipped — a generated
        or vendored blob is not worth a prompt.
        """
        if not self.token or not paths:
            return {}
        params = {"ref": ref} if ref else {}
        at = (ref or "default")[:7]
        headers = {**self._headers(), "Accept": "application/vnd.github.raw"}
        sem = asyncio.Semaphore(6)
        out: dict[str, str] = {}

        async def one(client: httpx.AsyncClient, path: str) -> None:
            async with sem:
                try:
                    r = await client.get(
                        f"{self.base_url}/repos/{repo}/contents/{path}",
                        params=params, headers=headers,
                    )
                except httpx.HTTPError as e:
                    logger.warning("Full file fetch failed for %s@%s:%s: %s", repo, at, path, e)
                    return
                if r.status_code != 200:
                    logger.warning("Full file fetch for %s@%s:%s returned %s",
                                   repo, at, path, r.status_code)
                    return
                if len(r.content) > max_bytes:
                    logger.info("Skipping full file %s (%d bytes)", path, len(r.content))
                    return
                out[path] = r.content.decode("utf-8", "replace")

        async with httpx.AsyncClient(follow_redirects=True, timeout=30) as client:
            await asyncio.gather(*(one(client, p) for p in paths))
        return out

    async def list_tree(self, repo: str, ref: str) -> list[str] | None:
        """Every file path in `repo` ("owner/name") at commit `ref`.

        None when GitHub did not answer or truncated the listing — a partial
        tree would let a caller conclude a file (a CI workflow, a lockfile) is
        absent when it was only not listed.
        """
        if not self.token or not ref:
            return None
        try:
            async with httpx.AsyncClient(follow_redirects=True, timeout=30) as client:
                r = await client.get(
                    f"{self.base_url}/repos/{repo}/git/trees/{ref}",
                    params={"recursive": "1"}, headers=self._headers(),
                )
        except httpx.HTTPError as e:
            logger.warning("Tree listing %s@%s failed: %s", repo, ref[:7], e)
            return None
        if r.status_code != 200:
            logger.warning("Tree listing %s@%s returned %s", repo, ref[:7], r.status_code)
            return None
        data = r.json()
        if data.get("truncated"):
            logger.warning("Tree listing %s@%s was truncated by GitHub", repo, ref[:7])
            return None
        return [t["path"] for t in data.get("tree") or [] if t.get("type") == "blob"]

    async def search_code_hits(self, query: str, scope: str, max_hits: int = 8) -> list[dict]:
        """GitHub code search under `scope` ("org:acme" or "repo:acme/x").

        Returns `[{"repo", "path", "fragments"}]`, the matched snippets only —
        reading a hit is a separate, deliberate call. Shares the code-search
        limiter with every other search here (GitHub allows ~10 a minute).

        Raises GitHubSearchThrottled when GitHub refuses for rate reasons, and
        its subclass GitHubSearchFailed for any other non-200 answer: an
        empty list must only ever mean the search ran and matched nothing.
        """
        import urllib.parse

        if not self.token:
            return []
        await _code_search_limiter.acquire()
        url = (f"{self.base_url}/search/code?q={urllib.parse.quote(query + ' ' + scope)}"
               f"&per_page={max_hits}")
        headers = {**self._headers(), "Accept": "application/vnd.github.text-match+json"}
        async with httpx.AsyncClient(follow_redirects=True, timeout=30.0) as client:
            response = await client.get(url, headers=headers)
        _code_search_limiter.note_response(response)
        retry_after = self._throttle_retry_after(response)
        if retry_after is not None:
            _code_search_limiter.note_external_throttle(retry_after)
            raise GitHubSearchThrottled(
                f"GitHub code search rate-limited (status {response.status_code})",
                retry_after=retry_after,
            )
        if response.status_code != 200:
            logger.warning("GitHub code search returned %s for %r", response.status_code, query)
            raise GitHubSearchFailed(f"GitHub code search failed (status {response.status_code})")
        return [
            {
                "repo": (item.get("repository") or {}).get("full_name"),
                "path": item.get("path"),
                "fragments": [m.get("fragment", "")[:400] for m in item.get("text_matches") or []][:2],
            }
            for item in (response.json().get("items") or [])[:max_hits]
        ]

    async def commit_before(self, repo: str, iso_time: str) -> str | None:
        """The default branch's last commit before ``iso_time``; None when GitHub
        would not say. Callers must not fall back to today's code on None."""
        if not self.token:
            return None
        try:
            async with httpx.AsyncClient(follow_redirects=True, timeout=30) as client:
                r = await client.get(f"{self.base_url}/repos/{repo}/commits",
                                     params={"until": iso_time, "per_page": 1}, headers=self._headers())
        except httpx.HTTPError as e:
            logger.warning("Commit lookup %s before %s failed: %s", repo, iso_time, e)
            return None
        if r.status_code != 200 or not r.json():
            return None
        return r.json()[0].get("sha")

    async def latest_commit_for_path(self, repo: str, path: str) -> dict | None:
        """``{"sha", "date"}`` of the default branch's newest commit touching
        ``path``; None when GitHub would not say (never "no commit")."""
        if not self.token or not path:
            return None
        try:
            async with httpx.AsyncClient(follow_redirects=True, timeout=30) as client:
                r = await client.get(f"{self.base_url}/repos/{repo}/commits",
                                     params={"path": path, "per_page": 1}, headers=self._headers())
        except httpx.HTTPError as e:
            logger.warning("Commit lookup %s:%s failed: %s", repo, path, e)
            return None
        if r.status_code != 200 or not r.json():
            return None
        c = r.json()[0]
        return {"sha": c.get("sha"),
                "date": ((c.get("commit") or {}).get("committer") or {}).get("date")}

    async def compare_commits(self, repo: str, base: str, head: str) -> dict | None:
        """GitHub's compare of `base...head` in `repo`: ``{"status", "ahead_by",
        "behind_by"}``, where status "ahead"/"identical" means `head` contains
        `base`. None when GitHub did not answer — never a guessed status.
        """
        if not self.token:
            return None
        try:
            async with httpx.AsyncClient(follow_redirects=True, timeout=30) as client:
                r = await client.get(
                    f"{self.base_url}/repos/{repo}/compare/{base}...{head}",
                    params={"per_page": 1}, headers=self._headers(),
                )
        except httpx.HTTPError as e:
            logger.warning("Compare %s %s...%s failed: %s", repo, base[:7], head[:7], e)
            return None
        if r.status_code != 200:
            logger.warning("Compare %s %s...%s returned %s", repo, base[:7], head[:7], r.status_code)
            return None
        data = r.json()
        return {"status": data.get("status"), "ahead_by": data.get("ahead_by", 0),
                "behind_by": data.get("behind_by", 0),
                "merge_base": (data.get("merge_base_commit") or {}).get("sha")}

    async def compare_detail(self, repo: str, base: str, head: str) -> dict | None:
        """``base...head`` with the commits `head` has that `base` lacks (GitHub
        lists up to 250) and the files they change since the merge base, each
        with its patch: what ``cherry_pick`` reads to find a fix in a build on
        another line. One call. None when GitHub did not answer.
        """
        if not self.token:
            return None
        try:
            async with httpx.AsyncClient(follow_redirects=True, timeout=60) as client:
                r = await client.get(f"{self.base_url}/repos/{repo}/compare/{base}...{head}",
                                     headers=self._headers())
        except httpx.HTTPError as e:
            logger.warning("Compare detail %s %s...%s failed: %s", repo, base[:7], head[:7], e)
            return None
        if r.status_code != 200:
            logger.warning("Compare detail %s %s...%s returned %s", repo, base[:7], head[:7], r.status_code)
            return None
        data = r.json()
        commits = [{"sha": c.get("sha"), "message": (c.get("commit") or {}).get("message") or ""}
                   for c in data.get("commits") or []]
        files = [{"filename": f.get("filename"), "patch": f.get("patch")} for f in data.get("files") or []]
        ahead = data.get("ahead_by", 0) or 0
        return {"status": data.get("status"), "ahead_by": ahead, "behind_by": data.get("behind_by", 0),
                "commits": commits, "files": files,
                "commits_complete": len(commits) >= ahead,
                # GitHub stops listing files at 300.
                "files_complete": len(files) < 300}

    async def commit_diff(self, repo: str, sha: str) -> str | None:
        """One commit's diff against its first parent, as ``git diff`` text.
        None when GitHub did not answer (or the diff is too large to serve)."""
        if not self.token or not sha:
            return None
        headers = {**self._headers(), "Accept": "application/vnd.github.diff"}
        try:
            async with httpx.AsyncClient(follow_redirects=True, timeout=60) as client:
                r = await client.get(f"{self.base_url}/repos/{repo}/commits/{sha}", headers=headers)
        except httpx.HTTPError as e:
            logger.warning("Commit diff %s %s failed: %s", repo, sha[:7], e)
            return None
        if r.status_code != 200:
            logger.warning("Commit diff %s %s returned %s", repo, sha[:7], r.status_code)
            return None
        return r.text

    async def _find_test_files(self, client: httpx.AsyncClient, owner: str, repo: str) -> list[str]:
        """
        Find test files in the repository to learn testing patterns.

        Args:
            client: HTTP client to use
            owner: Repository owner
            repo: Repository name

        Returns:
            List of test file paths (limited to 5 examples)
        """
        test_patterns = [
            "__tests__",
            "tests",
            "test",
            "spec",
        ]

        test_files = []

        try:
            # Search for test files using GitHub search API
            # Limit to common test file extensions
            query = f"repo:{owner}/{repo} extension:test OR extension:spec OR path:tests OR path:__tests__"
            search_url = f"{self.base_url}/search/code?q={query}&per_page=5"

            response = await client.get(search_url, headers=self._headers())

            if response.status_code == 200:
                data = response.json()
                items = data.get("items", [])

                for item in items[:5]:  # Limit to 5 examples
                    test_files.append(item.get("path", ""))

                if test_files:
                    logger.info(f"Found {len(test_files)} test file examples in {owner}/{repo}")

        except Exception as e:
            logger.warning(f"Failed to find test files: {e}")

        return test_files

    # How much of each test file to feed the planner, and how many files. Test
    # files can be large; the planner only needs enough to recognise which
    # behaviours are already asserted, not the whole suite.
    _UNIT_TEST_MAX_FILES = 3
    _UNIT_TEST_MAX_CHARS = 4000

    async def _fetch_unit_test_sources(
        self,
        client: httpx.AsyncClient,
        owner: str,
        repo: str,
        test_paths: list[str],
    ) -> list[dict]:
        """
        Fetch the contents of a few existing test files so the planner can flag
        generated cases that are already covered by automated tests.

        Args:
            client: HTTP client to use
            owner: Repository owner
            repo: Repository name
            test_paths: Candidate test file paths (from _find_test_files)

        Returns:
            List of {"path": str, "content": str} (content truncated), or [].
        """
        sources: list[dict] = []
        for path in [p for p in test_paths if p][: self._UNIT_TEST_MAX_FILES]:
            content = await self._fetch_file_content(client, owner, repo, path)
            if not content:
                continue
            if len(content) > self._UNIT_TEST_MAX_CHARS:
                content = content[: self._UNIT_TEST_MAX_CHARS] + "\n...(truncated)"
            sources.append({"path": path, "content": content})

        if sources:
            logger.info(f"Fetched {len(sources)} unit test sources from {owner}/{repo}")
        return sources
