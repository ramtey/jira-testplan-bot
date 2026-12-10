"""Only the ticket's own PRs ground a plan once it has one.

SK-3325 plan 892: Jira linked SK-3355's unmerged files-ui #573 and
agent-calculator #1527 to SK-3325 (they reuse its ``resolveBackgroundLoadTarget``
and mention its key). Plan generation used every linked PR, so integration,
security and regression cases covered /auth/native-sso and Okta, and the
deploy banner warned "#1527 not deployed". The sign-off deploy check already
matched PRs to the key (f744ab0); generation now does too, before anything
reads ``development_info`` (``source_grounding.scope_to_ticket``).
"""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from src.app.build_targets import annotate_ticket_match
from src.app.models import GenerateTestPlanRequest, PullRequest
from src.app.services import plan_service
from src.app.source_grounding import filter_development_info, scope_to_ticket

from .test_plan_service import _issue, _stub_llm


def _pr(number, repo, branch, title, *, merged=True):
    return {
        "number": number,
        "repository": f"skyslope/{repo}",
        "url": f"https://github.com/skyslope/{repo}/pull/{number}",
        "title": title,
        "source_branch": branch,
        "status": "MERGED" if merged else "OPEN",
        "merged_at": "2026-12-10T00:01:33Z" if merged else None,
        "head_sha": f"{number:040d}",
    }


def _sk3325_dev():
    return {
        "pull_requests": [
            _pr(573, "files-ui", "ss/SK-3355_bulkfill-sso",
                "SK-3355 feat(auth): sign Pilot agents in to bulk fill with Okta native SSO", merged=False),
            _pr(572, "files-ui", "ss/SK-3325_background-load",
                "SK-3325 fix(background-load): only open allowlisted bulk fill targets"),
            _pr(1527, "agent-calculator", "ss/SK-3355_bulkfill-sso",
                "SK-3355 feat(expo): sign agents in to Forms bulk fill with Okta native-to-web SSO", merged=False),
        ],
        "branches": ["ss/SK-3325_background-load", "ss/SK-3355_bulkfill-sso"],
        "commits": [
            {"message": "SK-3325 only open allowlisted targets"},
            {"message": "SK-3355 reuse SK-3325's resolveBackgroundLoadTarget for native SSO"},
            {"message": "fix lint"},
        ],
    }


async def _scoped(dev, key="SK-3325"):
    dev, prov = filter_development_info(dev)
    await annotate_ticket_match(None, dev["pull_requests"], [key])
    return scope_to_ticket(dev, prov, key)


@pytest.mark.asyncio
async def test_sk3325_keeps_only_its_own_pr_and_sets_the_others_aside_with_reasons():
    dev, prov = await _scoped(_sk3325_dev())

    assert [p["number"] for p in dev["pull_requests"]] == [572]
    assert dev["branches"] == ["ss/SK-3325_background-load"]
    assert [c["message"] for c in dev["commits"]] == ["SK-3325 only open allowlisted targets", "fix lint"]

    rows = {e["number"]: e for e in prov["pull_requests"]}
    assert rows[572]["used_as_grounding"] and not rows[572].get("set_aside")
    for n in (573, 1527):
        assert rows[n]["used_as_grounding"] is False and rows[n]["set_aside"] is True
        assert rows[n]["set_aside_reason"].startswith("another ticket's PR (branch starts with SK-3355")
    # Only #572 grounds the plan, and it merged: no "rests on unmerged code" banner.
    assert prov["grounded_on_unmerged"] is False and prov["authoritative"] is True
    assert prov["ticket_scope"]["own_pr_count"] == 1
    assert {s["number"] for s in prov["ticket_scope"]["set_aside"]} == {573, 1527}
    # Closed-unmerged stays its own count.
    assert prov["excluded_pr_count"] == 0


@pytest.mark.asyncio
async def test_a_ticket_with_only_other_keys_prs_keeps_them_and_says_so():
    """SK-2756's work merged under SK-2758; dropping it would leave no plan."""
    dev = {"pull_requests": [_pr(27, "offer-management", "ss/SK-2758_retire",
                                 "SK-2758 fix(auth): stop requesting the data-extractor scope")],
           "branches": ["ss/SK-2758_retire"], "commits": []}
    scoped, prov = await _scoped(dev, "SK-2756")
    assert [p["number"] for p in scoped["pull_requests"]] == [27]
    assert prov["pull_requests"][0]["used_as_grounding"] is True
    assert "SK-2758" in prov["ticket_scope"]["note"] and "SK-2756" in prov["ticket_scope"]["note"]


@pytest.mark.asyncio
async def test_an_untagged_pr_beside_an_own_pr_is_a_related_note_not_a_source():
    dev = {"pull_requests": [
        _pr(1, "files-ui", "ss/SK-3325_x", "SK-3325 the fix"),
        _pr(2, "files-ui", "chore/bump", "chore: bump deps"),
    ]}
    # No GitHub: the untagged PR's commits are unread.
    scoped, prov = await _scoped(dev)
    assert [p["number"] for p in scoped["pull_requests"]] == [1]
    row = next(e for e in prov["pull_requests"] if e["number"] == 2)
    assert row["set_aside"] and row["set_aside_reason"].startswith("not tagged with SK-3325 while another linked PR is")


@pytest.mark.asyncio
async def test_an_untagged_pr_whose_commits_name_the_key_is_the_tickets_own():
    class _GH:
        calls = 0

        async def fetch_pr_commit_messages(self, url):
            _GH.calls += 1
            return ["SK-3325 part two"]

    dev, prov = filter_development_info({"pull_requests": [
        _pr(1, "files-ui", "ss/SK-3325_x", "SK-3325 the fix"),
        _pr(2, "ios-client", "fix/keyboard", "Fix the keyboard"),
    ]})
    await annotate_ticket_match(_GH(), dev["pull_requests"], ["SK-3325"])
    scoped, _ = scope_to_ticket(dev, prov, "SK-3325")
    assert [p["number"] for p in scoped["pull_requests"]] == [1, 2]
    # The build-evidence pass re-annotates the same PRs: no second commit read.
    await annotate_ticket_match(_GH(), scoped["pull_requests"], ["SK-3325"])
    assert _GH.calls == 1


def test_unannotated_prs_are_left_alone():
    dev, prov = filter_development_info(_sk3325_dev())
    assert scope_to_ticket(dev, prov, "SK-3325") == (dev, prov)


@pytest.mark.asyncio
async def test_generate_single_never_shows_the_set_aside_prs_to_the_generator():
    """End to end: the prompt, and so every case, sees #572 only."""
    captured: dict = {}
    issue = _issue(key="SK-3325")
    issue.development_info.pull_requests = [
        PullRequest(title="SK-3325 fix(background-load): only open allowlisted bulk fill targets",
                    status="MERGED", url="https://github.com/skyslope/files-ui/pull/572",
                    source_branch="ss/SK-3325_background-load", repository="skyslope/files-ui",
                    number=572, head_sha="d" * 40, merged_at="2026-12-10T00:01:33Z"),
        PullRequest(title="SK-3355 feat(auth): sign Pilot agents in to bulk fill with Okta native SSO",
                    status="OPEN", url="https://github.com/skyslope/files-ui/pull/573",
                    source_branch="ss/SK-3355_bulkfill-sso", repository="skyslope/files-ui",
                    number=573, head_sha="2" * 40),
    ]
    issue.development_info.branches = ["ss/SK-3325_background-load", "ss/SK-3355_bulkfill-sso"]
    payload = plan_service.prompt_payload(plan_service.serialize_issue(issue))
    with (
        patch.object(plan_service.JiraClient, "download_image_as_base64", AsyncMock(return_value=None)),
        patch.object(plan_service, "get_llm_client", return_value=_stub_llm(captured)),
    ):
        response = await plan_service.generate_single(GenerateTestPlanRequest(**payload))

    prs = captured["development_info"]["pull_requests"]
    assert [p["number"] for p in prs] == [572]
    assert "ss/SK-3355_bulkfill-sso" not in captured["development_info"]["branches"]
    rows = {e["number"]: e for e in response["source_provenance"]["pull_requests"]}
    assert rows[573]["set_aside"] and not rows[573]["used_as_grounding"]
    assert response["source_provenance"]["grounded_on_unmerged"] is False
