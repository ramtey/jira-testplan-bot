"""n50: PR links pasted in a ticket's description or comments."""
from __future__ import annotations

from src.app import pr_links
from src.app.config import settings


def _comment(*nodes):
    return {"body": {"type": "doc", "content": [{"type": "paragraph", "content": list(nodes)}]}}


def test_finds_text_smart_link_and_link_mark_urls_deduped(monkeypatch):
    monkeypatch.setattr(settings, "github_orgs", ["skyslope"])
    desc = "Shipped in https://github.com/skyslope/skyslope-mcp/pull/202."
    comments = [
        _comment({"type": "inlineCard", "attrs": {"url": "https://github.com/skyslope/skyslope-mcp/pull/202/files"}}),
        _comment({"type": "text", "text": "this one",
                  "marks": [{"type": "link", "attrs": {"href": "https://www.github.com/SkySlope/skyslope-mcp/pulls/203"}}]}),
    ]
    assert pr_links.pr_urls_in(desc, comments) == [
        "https://github.com/skyslope/skyslope-mcp/pull/202",
        "https://github.com/SkySlope/skyslope-mcp/pull/203",
    ]


def test_other_orgs_and_non_pr_urls_are_ignored(monkeypatch):
    monkeypatch.setattr(settings, "github_orgs", ["skyslope"])
    text = ("https://github.com/facebook/react/pull/1 "
            "https://github.com/skyslope/app/issues/2 "
            "https://github.com/skyslope/app/commit/abc")
    assert pr_links.pr_urls_in(text) == []


def test_orgs_default_to_the_configured_repos_owners(monkeypatch):
    monkeypatch.setattr(settings, "github_orgs", [])
    monkeypatch.setattr(settings, "deployments_repos", ["acme/deployments"])
    monkeypatch.setattr(settings, "deploy_state_sources", {"beta/web": {}})
    monkeypatch.setattr(settings, "github_healthcheck_repo", None)
    assert pr_links.github_orgs() == {"acme", "beta"}


def test_no_configured_repos_means_any_org(monkeypatch):
    monkeypatch.setattr(settings, "github_orgs", [])
    monkeypatch.setattr(settings, "deployments_repos", [])
    monkeypatch.setattr(settings, "deploy_state_sources", {})
    monkeypatch.setattr(settings, "github_healthcheck_repo", None)
    assert pr_links.pr_urls_in("https://github.com/x/y/pull/3") == ["https://github.com/x/y/pull/3"]


def test_canonical_url():
    assert pr_links.canonical_pr_url("https://github.com/a/b/pull/0012#discussion") == \
        "https://github.com/a/b/pull/12"
    assert pr_links.canonical_pr_url("https://github.com/a/b/issues/1") is None


import pytest


@pytest.mark.asyncio
async def test_planner_fallback_uses_the_same_links(monkeypatch):
    """get_issue's text fallback (plan generation, UAT build check, deploy
    check) reads raw ADF, scopes to the org and skips dev-panel duplicates."""
    from src.app.jira_client import JiraClient

    monkeypatch.setattr(settings, "github_orgs", ["skyslope"])
    monkeypatch.setattr(settings, "github_token", None)
    jira = JiraClient.__new__(JiraClient)
    desc = {"type": "doc", "content": [{"type": "paragraph", "content": [
        {"type": "inlineCard", "attrs": {"url": "https://github.com/skyslope/mcp/pull/202"}}]}]}
    comments = [_comment({"type": "text", "text": "https://github.com/skyslope/mcp/pull/1 "
                                                  "https://github.com/other/lib/pull/9"})]
    prs = await jira._find_prs_from_text(desc, comments, {"https://github.com/skyslope/mcp/pull/1/"})
    assert [(p.url, p.repository) for p in prs] == [("https://github.com/skyslope/mcp/pull/202", "skyslope/mcp")]
