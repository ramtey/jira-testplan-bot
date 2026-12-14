"""Which PR is a ticket's fix (build_targets.match_ticket_reason).

SK-3235 (2026-12-09): the sign-off deploy check flagged the ticket because
agent-calculator #1444 was open. #1444 is "SK-3237 SK-3238 fix(expo): …" on
branch fix/sk-3237-value-wrap; it is in SK-3235's Jira dev panel only because
two SK-3235 branches were merged into it, so its commits name SK-3235. The
real fixes, #1438 and #1517, were merged. #1517's title carries the key only
as a trailing tag: "fix(expo): keep the selected Loan Type readable at AX5
(SK-3235)", on branch fix/sk-3235-loan-type-wrap.

The rule: a PR is a ticket's fix when its branch starts with the key (after
prefixes such as ``feat/``), or its title starts with it or ends with it as a
bracketed tag. A PR tagged only with other keys is another ticket's, whatever
its commits say. An untagged PR falls back to its commits. Shapes and titles
below are copied from the live dev panel (read 2026-12-09).
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from src.app import build_targets as bt
from src.app import deploy_check
from src.app.config import settings
from src.app.services import plan_service, uat_runs
from src.app.services.uat_runs import _build_for
from src.app.services.uat_runs import read_ticket_builds as REAL_READ_TICKET_BUILDS

REPO = "skyslope/agent-calculator"


def _pr(n, status, branch, title, sha, merged_at=None):
    return {"repository": REPO, "number": n, "url": f"https://github.com/{REPO}/pull/{n}",
            "status": status, "source_branch": branch, "title": title,
            "merge_commit_sha": sha if status == "MERGED" else None,
            "head_sha": None if status == "MERGED" else sha, "merged_at": merged_at,
            "files_changed": [{"filename": "expo/src/Estimator.tsx"}]}


def sk3235_prs():
    return [
        _pr(1517, "MERGED", "fix/sk-3235-loan-type-wrap",
            "fix(expo): keep the selected Loan Type readable at AX5 (SK-3235)", "69fd0791", "2026-12-08T20:00:00Z"),
        _pr(1438, "MERGED", "fix/sk-3235-label-wrap",
            "SK-3235 fix(expo): estimator field labels wrap between words at the largest text sizes",
            "e07ecf31", "2026-12-01T20:00:00Z"),
        _pr(1444, "OPEN", "fix/sk-3237-value-wrap",
            "SK-3237 SK-3238 fix(expo): show full estimator values and stack closing-cost rows at "
            "the largest text sizes", "4054485a"),
    ]


class CommitsNameSK3235:
    """#1444's commits really do name SK-3235 (merged-in branches)."""

    def __init__(self):
        self.calls = []

    async def fetch_pr_commit_messages(self, url):
        self.calls.append(url)
        return ["SK-3235 fix(expo): keep the unit next to a leading value"]


# ---------------------------------------------------------------------------
# The rule
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("branch,title,expected", [
    # Branch starts with the key, after any prefix segments.
    ("fix/sk-3235-loan-type-wrap", "anything", ("branch", "branch starts with SK-3235")),
    ("ss/SK-3235_responsive-tabs", "anything", ("branch", "branch starts with SK-3235")),
    ("feat/SK-3235-x", None, ("branch", "branch starts with SK-3235")),
    # Title starts with it, in the usual spellings.
    ("x", "SK-3235: fix", ("title", "title starts with SK-3235")),
    ("x", "[SK-3235] fix", ("title", "title starts with SK-3235")),
    ("x", "fix(SK-3235): wrap", ("title", "title starts with SK-3235")),
    ("x", "feat: SK-3235 wrap", ("title", "title starts with SK-3235")),
    ("x", "SK-3235 fix(expo): wrap", ("title", "title starts with SK-3235")),
    # Or ends with it as the PR's own tag.
    ("x", "fix(expo): keep the Loan Type readable (SK-3235)", ("title", "title is tagged (SK-3235)")),
    ("x", "fix: wrap [SK-1, SK-3235]", ("title", "title is tagged (SK-3235)")),
])
def test_a_pr_tagged_with_the_key_is_the_fix(branch, title, expected):
    assert bt.match_ticket_reason({"source_branch": branch, "title": title}, ["SK-3235"], None) == expected


def test_a_multi_ticket_pr_counts_for_each_leading_key_but_not_a_key_mentioned_later():
    pr = {"source_branch": "x", "title": "SK-3237/SK-3238 fix: wrap values, follows SK-3235"}
    assert bt.match_ticket(pr, ["SK-3237"]) == "title"
    assert bt.match_ticket(pr, ["SK-3238"]) == "title"
    assert bt.match_ticket(pr, ["SK-3235"], ["SK-3235 merged in"]) == "other"
    two = {"source_branch": "feat/SK-3237-SK-3238-values", "title": "values"}
    assert bt.match_ticket(two, ["SK-3238"]) == "branch"


def test_a_pr_tagged_with_another_key_is_never_the_fix_whatever_its_commits_say():
    found, why = bt.match_ticket_reason(sk3235_prs()[2], ["SK-3235"], ["SK-3235 fix: wrap"])
    assert found == "other"
    assert why == "branch starts with SK-3237 and title starts with SK-3237/SK-3238, not SK-3235"
    # A trailing tag does not rescue a PR whose title leads with another key.
    assert bt.match_ticket({"source_branch": "x", "title": "SK-3237 wrap (SK-3235)"}, ["SK-3235"]) == "other"


def test_an_untagged_pr_falls_back_to_its_commits_and_a_mention_is_not_a_tag():
    mention = {"source_branch": "patch-1", "title": "Follow-up to SK-3235 review"}
    assert bt.match_ticket(mention, ["SK-3235"], None) == "unread"
    assert bt.match_ticket_reason(mention, ["SK-3235"], ["SK-3235: wire it"]) == (
        "commit", "branch and title carry no ticket tag; its commits name SK-3235")
    assert bt.match_ticket(mention, ["SK-3235"], ["unrelated"]) == "none"
    # Not ticket keys: words that look like one in a project nobody has.
    assert bt.branch_keys("release-2026/hotfix-12", bt.ticket_projects(["SK-3235"])) == []
    # A key not at the start of its branch segment is a mention.
    assert bt.branch_keys("feat/foo-SK-3235", {"SK"}) == []


# ---------------------------------------------------------------------------
# SK-3235 end to end: gate, build, deploy check
# ---------------------------------------------------------------------------


def _deploy(included: dict[int, bool]) -> list[dict]:
    return [{"repo": REPO, "env": "integ", "source": "d/v/integ.yaml", "tag": "dev-aaaaaaa",
             "deployed_commit": "aaaaaaa", "error": None, "ships": None,
             "prs": [{"number": n, "url": f"https://github.com/{REPO}/pull/{n}", "included": inc,
                      "detail": "", "ships": None} for n, inc in included.items()]}]


@pytest.mark.asyncio
async def test_sk3235_matches_1517_and_sets_aside_1444(monkeypatch):
    monkeypatch.setattr(settings, "uat_test_env", "integ")
    prs = sk3235_prs()
    gh = CommitsNameSK3235()
    await bt.annotate_ticket_match(gh, prs, ["SK-3235"])
    assert [p["ticket_match"] for p in prs] == ["branch", "branch", "other"]
    assert gh.calls == []  # every PR is tagged, so no commits were read

    # #1444 is open and not in the integ build; #1438 and #1517 are.
    [t] = bt.build_targets(prs, None, _deploy({1517: True, 1438: True, 1444: False}), [])
    assert t["commit"] == "69fd0791"  # #1517's merge, the newest of this ticket's
    assert [p["number"] for p in t["gate"]["prs"]] == [1517, 1438]
    assert [p["number"] for p in t["gate"]["set_aside"]] == [1444]
    assert t["deploy"][0]["included"] is True

    build = _build_for(t, prs)
    assert build["status"] == "included"  # was pr_not_merged, for #1444
    assert build["pr_numbers"] == [1517, 1438]

    builds = {"targets": [t], "builds": [build], "deploy_errors": [], "dev_status_unavailable": False}
    r = deploy_check.evaluate(builds, "uat")
    assert r["status"] == "ok" and not r["needs_confirmation"]
    assert r["match"] == [
        "matched agent-calculator #1517 (branch starts with SK-3235), "
        "#1438 (branch starts with SK-3235); checked #1517's commit 69fd079, the newest",
        "set aside agent-calculator #1444 (branch starts with SK-3237 and title starts with "
        "SK-3237/SK-3238, not SK-3235)",
    ]
    assert r["repos"][0]["matched"][0]["checked"] is True
    assert "#1444" in bt.gate_sentence(t) and "belongs to another ticket" in bt.gate_sentence(t)


@pytest.mark.asyncio
async def test_an_open_pr_of_this_ticket_still_says_not_merged():
    prs = sk3235_prs()
    prs[0].update(status="OPEN", merge_commit_sha=None, head_sha="69fd0791")
    await bt.annotate_ticket_match(None, prs, ["SK-3235"])
    [t] = bt.build_targets(prs, None, [], [])
    b = _build_for(t, prs)
    assert b["status"] == "pr_not_merged" and b["detail"] == f"{REPO} #1517 not merged"


@pytest.mark.asyncio
async def test_a_repo_whose_only_pr_is_another_tickets_is_not_checked_not_unmerged():
    prs = [sk3235_prs()[2]]
    await bt.annotate_ticket_match(CommitsNameSK3235(), prs, ["SK-3235"])
    [t] = bt.build_targets(prs, None, _deploy({1444: False}), [])
    assert t["commit"] is None and t["gate"]["pr"] is None and t["gate"]["prs"] == []
    assert t["deploy"][0]["included"] is None
    b = _build_for(t, prs)
    assert b["status"] != "pr_not_merged"
    r = deploy_check.evaluate({"targets": [t], "builds": [b]}, "uat")
    assert r["status"] == "ok"
    assert r["notes"] == ["agent-calculator: no linked PR is this ticket's change, so its deploy was not checked"]
    assert r["match"][0].startswith("set aside agent-calculator #1444")
    assert bt.gate_sentence(t).startswith("No PR linked in skyslope/agent-calculator is this ticket's change")


@pytest.mark.asyncio
async def test_read_ticket_builds_matches_before_it_checks(monkeypatch):
    """The live path: read_ticket_builds annotates the dev panel's PRs, so the
    deploy check, the pass-ticket script and the UAT build gate all see it."""
    class Issue:
        issue_type, status, dev_status_unavailable, development_info = "Bug", "In Testing", False, object()

    class Jira:
        async def get_issue(self, key):
            return Issue()

    monkeypatch.setattr(uat_runs, "read_ticket_builds", REAL_READ_TICKET_BUILDS)
    monkeypatch.setattr(plan_service, "development_info_to_dict", lambda d: {"pull_requests": sk3235_prs()})
    monkeypatch.setattr(plan_service, "_discover_deployments", AsyncMock(return_value={
        "deployments_repos": [], "deploy_sources": {}, "pipelines": {}, "errors": []}))
    monkeypatch.setattr(plan_service, "_read_deploy_state", AsyncMock(return_value=[]))
    b = await uat_runs.read_ticket_builds("sk-3235", jira=Jira())
    [t] = b["targets"]
    assert [p["number"] for p in t["gate"]["prs"]] == [1517, 1438]
    assert b["builds"][0]["status"] != "pr_not_merged"
    r = deploy_check.evaluate(b, "release")
    assert r["match"][0].startswith("matched agent-calculator #1517 (branch starts with SK-3235)")


def test_sk2435_match_line_names_528():
    pr = {"repository": "example-org/files-ui", "number": 528, "status": "MERGED",
          "url": "https://github.com/example-org/files-ui/pull/528",
          "source_branch": "ss/SK-2435_responsive-tabs",
          "title": "SK-2435 feat(header): single-line scrollable file tabs on mobile",
          "merge_commit_sha": "e5817ee0"}
    pr["ticket_match"], pr["ticket_match_reason"] = bt.match_ticket_reason(pr, ["SK-2435"], [])
    [t] = bt.build_targets([pr], None, [], [])
    assert deploy_check.match_lines(t)[1] == ["matched files-ui #528 (branch starts with SK-2435)"]


@pytest.mark.asyncio
async def test_an_older_open_pr_beside_a_newer_merged_fix_is_superseded(monkeypatch):
    # SK-2321's shape: docs-only #1467 open, fix #1514 merged later. The open
    # one must not decide inclusion, block the check, or read "not merged".
    monkeypatch.setattr(settings, "uat_test_env", "integ")
    prs = sk3235_prs()[:2]
    prs[1].update(number=1600, url=f"https://github.com/{REPO}/pull/1600")   # merged fix, newer
    prs[0].update(number=1500, url=f"https://github.com/{REPO}/pull/1500",
                  status="OPEN", merge_commit_sha=None, head_sha="69fd0791")  # older, open
    await bt.annotate_ticket_match(None, prs, ["SK-3235"])
    [t] = bt.build_targets(prs, None, _deploy({1500: False, 1600: True}), [])
    assert [p["number"] for p in t["gate"]["superseded"]] == [1500]
    assert t["deploy"][0]["included"] is True
    b = _build_for(t, prs)
    assert b["status"] == "included" and "#1500 still open" in b["open_prs"]
    r = deploy_check.evaluate({"targets": [t], "builds": [b]}, "uat")
    assert r["status"] == "ok"
    assert any("#1500 still open" in n for n in r["notes"])


@pytest.mark.asyncio
async def test_a_newer_open_pr_that_only_changes_tests_or_docs_never_blocks(monkeypatch):
    # Ram, 2026-12-14: "tests/docs don't block". A newer open e2e + docs PR
    # beside the merged fix is a note; a newer open PR touching anything else
    # (package.json, like files-ui #582) still blocks.
    monkeypatch.setattr(settings, "uat_test_env", "integ")
    prs = sk3235_prs()[:2]          # #1517 (newer), #1438 (merged fix)
    prs[0].update(status="OPEN", merge_commit_sha=None, head_sha="69fd0791",
                  files_changed=[{"filename": "e2e/widget-reload.e2e.ts"},
                                 {"filename": "e2e/playwright.config.ts"},
                                 {"filename": "docs/threat-model.md"}, {"filename": "AGENTS.md"}])
    await bt.annotate_ticket_match(None, prs, ["SK-3235"])
    [t] = bt.build_targets(prs, None, _deploy({1517: False, 1438: True}), [])
    assert [(p["number"], p["note_reason"]) for p in t["gate"]["superseded"]] == [
        (1517, "only changes tests or docs")]
    assert t["deploy"][0]["included"] is True
    b = _build_for(t, prs)
    assert b["status"] == "included"
    assert b["open_prs"] == f"{REPO} #1517 still open (not merged; only changes tests or docs)"
    r = deploy_check.evaluate({"targets": [t], "builds": [b]}, "uat")
    assert r["status"] == "ok" and any("only changes tests or docs" in n for n in r["notes"])

    prs[0]["files_changed"].append({"filename": "package.json"})
    [t] = bt.build_targets(prs, None, _deploy({1517: False, 1438: True}), [])
    assert t["gate"]["superseded"] == []
    assert _build_for(t, prs)["status"] == "pr_not_merged"


def test_test_or_doc_paths():
    yes = ["e2e/harness/forms.tsx", "e2e/vite.config.mts", "src/a.test.ts", "tests/x.py",
           "docs/threat-model.md", "README.md", "AGENTS.md", "app/__tests__/b.js", "notes.txt"]
    no = ["package.json", "pnpm-lock.yaml", "tsconfig.json", ".gitignore", "src/app.ts",
          "Dockerfile", "src/constants/session-storage-item.ts", ""]
    assert all(bt.is_test_or_doc_path(p) for p in yes), [p for p in yes if not bt.is_test_or_doc_path(p)]
    assert not any(bt.is_test_or_doc_path(p) for p in no), [p for p in no if bt.is_test_or_doc_path(p)]
    assert not bt.tests_or_docs_only({"files_changed": []})   # unknown is never assumed
