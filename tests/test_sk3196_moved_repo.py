"""n60: a repo moved into a monorepo, and another ticket's draft built on the fix (SK-3196).

What happened (read-only GitHub reads, 2026-12-21)
-------------------------------------------------
SK-3196's fix is skyslope/digisign.sender.envelope#134 (branch
``swarm/sk-3196-…``), merged 2026-12-19 as 84da346. On 2026-12-20 the team
imported 27 DigiSign repos into skyslope/digisign: every commit was rewritten
under a folder (new ids; 84da346 is cc08d52 there), the old repo was archived
(it still answers 200, no redirect), and the import left one old-to-new commit
map per repo at docs/migration/commit-maps/<old name>.tsv. Integ then ran a
monorepo build (tag main-54a1740).

Two answers went wrong:

* auto-intake skipped SK-3196 on ``pr_state_unknown (skyslope/digisign#75)``,
  and the sign-off deploy check said "#75 not merged, so the fix is on no
  environment". digisign#75 is an open draft titled ``AP-3913 fix: verify
  signer phone codes on the server``: another ticket's change, built on
  SK-3196's commits, so its commits name SK-3196. ``AP`` is not one of the
  team's projects, so its title read as untagged and its commits matched.
* the deploy check compared 84da346 with 54a1740 in the old repo: a 404,
  "couldn't confirm deploy", for a fix integ runs.

Every GitHub and Jira call here is a stub.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

from src.app import repo_moves
from src.app.build_targets import annotate_ticket_match
from src.app.config import settings
from src.app.deploy_state import read_deploy_state
from src.app.models import PullRequest
from src.app.services import auto_intake, plan_service, uat_gap

OLD = "skyslope/digisign.sender.envelope"
NEW = "skyslope/digisign"
MAP_PATH = "docs/migration/commit-maps/digisign.sender.envelope.tsv"
FIX_OLD = "84da3468a65140c82e5f64b89160d4bb2c211878"
FIX_NEW = "cc08d52a9029b7a5305cf19c8df6e23b69588f01"
INTEG_TAG = "main-54a1740"
COMMIT_MAP = (
    "old\tnew\n"
    "004b7a80408f68fccedad94e95e55e688025b4c4\ta6ebd231e120a073d7c3ae7e3cf5f3d9220e0bc2\n"
    f"{FIX_OLD}\t{FIX_NEW}\n"
)
SOURCE = "skyslope/ds-deployments/sender-envelope/integ/values.yaml"


@pytest.fixture(autouse=True)
def moved(monkeypatch):
    monkeypatch.setattr(settings, "repo_moves", {OLD: {"repo": NEW, "commit_map": MAP_PATH}})
    repo_moves.clear_cache()
    yield
    repo_moves.clear_cache()


class FakeGitHub:
    """Answers like GitHub after the move: compares in the old repo fail
    (the build commit is not there); the monorepo holds both commits."""

    def __init__(self, *, commit_map=COMMIT_MAP, compares=None, commits=None):
        self.commit_map = commit_map
        self.compares = compares if compares is not None else {(NEW, FIX_NEW, "54a1740"): "ahead"}
        self.compared: list[tuple] = []
        self.map_reads = 0
        self.commits = commits or {}

    async def fetch_files_at_ref(self, repo, ref, paths, max_bytes=300_000):
        out = {}
        for p in paths:
            if repo == NEW and p == MAP_PATH:
                self.map_reads += 1
                if self.commit_map is not None:
                    out[p] = self.commit_map
            elif f"{repo}/{p}" == SOURCE:
                out[p] = f"image:\n  tag: {INTEG_TAG}\n"
        return out

    async def compare_commits(self, repo, base, head):
        self.compared.append((repo, base, head))
        status = self.compares.get((repo, base, head))
        return {"status": status, "ahead_by": 1, "behind_by": 0} if status else None

    async def fetch_pr_commit_messages(self, url):
        return self.commits.get(url, [])


PR134 = {"repository": OLD, "number": 134, "url": f"https://github.com/{OLD}/pull/134",
         "status": "MERGED", "merge_commit_sha": FIX_OLD,
         "title": "SK-3196 Limit in-person verification calls and texts",
         "source_branch": "swarm/sk-3196-sms-voice-toll-fraud-guards"}


async def _integ(github):
    [entry] = await read_deploy_state(github, [dict(PR134)], {OLD: {"integ": SOURCE}})
    return entry, entry["prs"][0]


# --- the commit map ---------------------------------------------------------

def test_commit_map_parses_pairs_and_looks_up_by_prefix():
    cmap = repo_moves.parse_commit_map(COMMIT_MAP + "garbage line\n# note\n")
    assert len(cmap) == 2 and cmap[FIX_OLD] == FIX_NEW
    assert repo_moves.lookup(cmap, "84DA346") == FIX_NEW
    assert repo_moves.lookup(cmap, "84da3469" + "0" * 32) is None
    assert repo_moves.lookup(cmap, "not-a-sha") is None


def test_no_moves_configured_by_default(monkeypatch):
    monkeypatch.setattr(settings, "repo_moves", {})
    assert repo_moves.move_for(OLD) is None
    assert type(settings).model_fields["repo_moves"].default == {}  # public repo: nothing team-specific


@pytest.mark.asyncio
async def test_a_bare_new_name_keeps_commit_ids(monkeypatch):
    monkeypatch.setattr(settings, "repo_moves", {"acme/old": "acme/new"})
    r = await repo_moves.resolve(FakeGitHub(), "acme/old", "abc1234", "def5678")
    assert (r.repo, r.base, r.head, r.problem) == ("acme/new", "abc1234", "def5678", None)


# --- the sign-off deploy check (deploy_state) --------------------------------

@pytest.mark.asyncio
async def test_moved_fix_is_compared_in_the_monorepo_and_found_on_integ():
    github = FakeGitHub()
    entry, pr = await _integ(github)
    assert entry["deployed_commit"] == "54a1740" and entry["error"] is None
    assert pr["included"] is True and not pr["detail"]
    assert pr["moved"] == f"compared in {NEW} (moved from {OLD})"
    assert github.compared == [(NEW, FIX_NEW, "54a1740")]  # never the old repo


@pytest.mark.asyncio
async def test_without_the_move_the_old_repo_compare_fails_as_before(monkeypatch):
    monkeypatch.setattr(settings, "repo_moves", {})
    github = FakeGitHub()
    _, pr = await _integ(github)
    assert pr["included"] is None and pr["detail"] == "GitHub compare failed"
    assert github.compared == [(OLD, FIX_OLD, "54a1740")]


@pytest.mark.asyncio
async def test_a_pre_move_build_is_translated_too():
    old_build, new_build = "004b7a80408f68fccedad94e95e55e688025b4c4", "a6ebd231e120a073d7c3ae7e3cf5f3d9220e0bc2"
    r = await repo_moves.resolve(FakeGitHub(), OLD, FIX_OLD, old_build[:7])
    assert (r.repo, r.base, r.head) == (NEW, FIX_NEW, new_build)


@pytest.mark.asyncio
async def test_a_fix_missing_from_the_map_is_could_not_check_never_missing():
    github = FakeGitHub(commit_map="old\tnew\n" + "1" * 40 + "\t" + "2" * 40 + "\n")
    _, pr = await _integ(github)
    assert pr["included"] is None and "is not in its commit map" in pr["detail"]
    assert github.compared == []


@pytest.mark.asyncio
async def test_an_unreadable_map_is_could_not_check_and_is_read_again_next_time():
    github = FakeGitHub(commit_map=None)
    _, pr = await _integ(github)
    assert pr["included"] is None and "could not be read" in pr["detail"]
    github.commit_map = COMMIT_MAP
    _, pr = await _integ(github)
    assert pr["included"] is True and github.map_reads == 2


@pytest.mark.asyncio
async def test_the_map_is_read_once_per_process():
    github = FakeGitHub()
    await _integ(github)
    await _integ(github)
    assert github.map_reads == 1


@pytest.mark.asyncio
async def test_gap_build_proof_follows_the_move(monkeypatch):
    github = FakeGitHub(compares={(NEW, FIX_NEW, "54a1740"): "ahead"})
    monkeypatch.setattr("src.app.github_client.GitHubClient", lambda *a, **k: github)
    proof = await uat_gap.prove_build([{"repo": OLD, "commit": FIX_OLD}],
                                      [{"repo": None, "commit": "54a1740", "source": "integ"}],
                                      compare=github.compare_commits)
    assert proof["proven"] is True, proof


# --- GitHub redirects (renamed / transferred repos) -------------------------

@pytest.mark.asyncio
async def test_github_client_follows_a_renamed_repos_redirect():
    from src.app.github_client import GitHubClient

    def respond(request):
        if request.url.path == "/repos/acme/old-name/pulls/7":
            return httpx.Response(301, headers={"Location": "https://api.github.com/repositories/42/pulls/7"})
        if request.url.path == "/repositories/42/pulls/7":
            return httpx.Response(200, json={"state": "open", "draft": False, "merged_at": None})
        return httpx.Response(404)

    real = httpx.AsyncClient
    client = GitHubClient()
    client.token = "test-token"
    with patch("src.app.github_client.httpx.AsyncClient",
               side_effect=lambda **kw: real(transport=httpx.MockTransport(respond), **kw)):
        meta = await client.fetch_pr_metadata("https://github.com/acme/old-name/pull/7")
    assert meta and meta["state"] == "open"


# --- another ticket's draft built on the fix (digisign#75, AP-3913) ----------

def _sk3196_prs():
    def pr(repo, n, status, title, branch):
        return {"repository": repo, "number": n, "url": f"https://github.com/{repo}/pull/{n}",
                "status": status, "title": title, "source_branch": branch}
    return [
        pr(NEW, 83, "DRAFT", "AP-4851 fix: let a failed in-person session start be retried with the same code",
           "swarm/ap-4851-recoverable-session-start"),
        pr(NEW, 75, "DRAFT", "AP-3913 fix: verify signer phone codes on the server",
           "swarm/phone-verify-server-side"),
        pr(OLD, 196, "DECLINED", "AP-4851 fix: let a failed in-person session start be retried with the same code",
           "swarm/ap-4851-recoverable-session-start"),
        pr(OLD, 144, "DECLINED", "AP-3913 fix: verify signer phone codes on the server",
           "swarm/phone-verify-server-side"),
        pr(OLD, 134, "MERGED", "SK-3196 Limit in-person verification calls and texts",
           "swarm/sk-3196-sms-voice-toll-fraud-guards"),
    ]


# #75 and #144 carry SK-3196's commits; #83 and #196 do not.
COMMITS = {f"https://github.com/{NEW}/pull/75": ["SK-3196 Limit in-person verification calls and texts",
                                                 "AP-3913 verify codes server side"],
           f"https://github.com/{OLD}/pull/144": ["SK-3196 Limit in-person verification calls and texts"]}


@pytest.mark.asyncio
async def test_a_draft_titled_for_another_ticket_is_set_aside_once_the_ticket_has_its_own_pr():
    prs = _sk3196_prs()
    await annotate_ticket_match(FakeGitHub(commits=COMMITS), prs, ["SK-3196"])
    match = {p["number"]: p["ticket_match"] for p in prs}
    assert match == {83: "other", 75: "other", 196: "other", 144: "other", 134: "branch"}
    why = next(p for p in prs if p["number"] == 75)["ticket_match_reason"]
    assert "AP-3913" in why and "its own tagged PR" in why


@pytest.mark.asyncio
async def test_without_a_tagged_pr_the_commit_match_stands():
    prs = [p for p in _sk3196_prs() if p["number"] != 134]
    await annotate_ticket_match(FakeGitHub(commits=COMMITS), prs, ["SK-3196"])
    match = {p["number"]: p["ticket_match"] for p in prs}
    assert match[75] == "commit" and match[83] == "none"


@pytest.mark.asyncio
async def test_a_lowercase_or_key_less_title_is_not_a_foreign_tag():
    from src.app.build_targets import foreign_title_keys

    assert foreign_title_keys("AP-3913 fix: verify codes", ["SK-3196"]) == ["AP-3913"]
    assert foreign_title_keys("utf-8 decoding fix", ["SK-3196"]) == []
    assert foreign_title_keys("SK-3196 AP-3913 both", ["SK-3196"]) == []
    assert foreign_title_keys("Limit verification texts", ["SK-3196"]) == []


# --- auto-intake (SK-3196) ----------------------------------------------------

class GateJira:
    def __init__(self, prs):
        self.prs = prs

    async def get_issue_pull_requests(self, issue_id, key):
        return [PullRequest(**{k: v for k, v in p.items()}) for p in self.prs], False


@pytest.fixture
def intake_github(monkeypatch):
    github = FakeGitHub(commits=COMMITS)

    async def fetch_pr_metadata(url):
        return {"state": "open", "draft": True, "merged_at": None}
    github.fetch_pr_metadata = fetch_pr_metadata
    monkeypatch.setattr("src.app.github_client.GitHubClient", lambda *a, **k: github)
    return github


@pytest.mark.asyncio
async def test_sk3196_intake_no_longer_stops_on_another_tickets_draft(intake_github):
    skip, source = await auto_intake._pr_gate(GateJira(_sk3196_prs()), "SK-3196", "id-1", "Story")
    assert skip is None and source == "dev_panel"


@pytest.mark.asyncio
async def test_a_tickets_own_draft_waits_as_open_not_unreadable(intake_github):
    prs = _sk3196_prs()
    prs[-1] = {**prs[-1], "status": "DRAFT", "number": 140,
               "url": f"https://github.com/{NEW}/pull/140", "repository": NEW}
    skip, _ = await auto_intake._pr_gate(GateJira(prs), "SK-3196", "id-1", "Story")
    assert skip.reason == "pr_open" and "skyslope/digisign#140" in skip.detail


@pytest.mark.asyncio
async def test_the_annotation_runs_for_real_in_the_gate(intake_github, monkeypatch):
    # plan_service._annotate_ticket_match is the real one here (not stubbed):
    # it is what the gate calls, and it must reach the set-aside pass.
    assert plan_service._annotate_ticket_match.__module__ == "src.app.services.plan_service"
    prs = _sk3196_prs()
    dev = {"pull_requests": prs}
    await plan_service._annotate_ticket_match(dev, ["SK-3196"])
    assert next(p for p in prs if p["number"] == 75)["ticket_match"] == "other"
