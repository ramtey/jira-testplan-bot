"""n81 swarm-radar: detection, risk tiers, overlap, routing, HTML escaping and
fail-closed reads, all against mocked GitHub GraphQL answers."""

from __future__ import annotations

import functools
import json
import re
from datetime import datetime, timezone

import httpx
import pytest
from typer.testing import CliRunner

from src.app.services import swarm_radar as svc

NOW = lambda: datetime(2026, 12, 31, 18, 0, tzinfo=timezone.utc)  # noqa: E731


# ---------------------------------------------------------------------------
# Fixture builders
# ---------------------------------------------------------------------------


def search_node(repo="acme/api", number=1, *, author="dev", author_type="User", title="Fix a thing", body="",
                branch="fix/thing", labels=(), commenters=(), reviewers=(), updated="2026-12-31T10:00:00Z"):
    return {"number": number, "url": f"https://github.com/{repo}/pull/{number}", "title": title, "body": body,
            "isDraft": False, "createdAt": updated, "updatedAt": updated, "headRefName": branch,
            "author": {"login": author, "__typename": author_type}, "repository": {"nameWithOwner": repo},
            "labels": {"nodes": [{"name": x} for x in labels]},
            "reviews": {"nodes": [{"author": {"login": x}} for x in reviewers]},
            "comments": {"nodes": [{"author": {"login": x}} for x in commenters]}}


def check(name, conclusion="SUCCESS", status="COMPLETED", required=True):
    return {"__typename": "CheckRun", "name": name, "status": status, "conclusion": conclusion,
            "isRequired": required}


def detail(number=1, *, files=(("src/api/handler.ts", 10, 2),), checks=(check("build"), check("test")),
           reviews=(), threads=(), requests=(), decision=None, draft=False, mergeable="MERGEABLE",
           additions=None, deletions=None, changed=None, author="dev", rollup=True):
    files = [{"path": p, "additions": a, "deletions": d} for p, a, d in files]
    return {"number": number, "url": f"https://github.com/acme/api/pull/{number}", "title": "t", "isDraft": draft,
            "additions": additions if additions is not None else sum(f["additions"] for f in files),
            "deletions": deletions if deletions is not None else sum(f["deletions"] for f in files),
            "changedFiles": changed if changed is not None else len(files), "reviewDecision": decision,
            "mergeable": mergeable, "headRefName": "b", "author": {"login": author},
            "files": {"nodes": files},
            "reviewRequests": {"nodes": [{"requestedReviewer": r} for r in requests]},
            "reviews": {"nodes": list(reviews)},
            "reviewThreads": {"nodes": list(threads)},
            "commits": {"nodes": [{"commit": {"oid": "abc", "statusCheckRollup": (
                {"state": "SUCCESS", "contexts": {"totalCount": len(checks), "nodes": list(checks)}}
                if rollup else None)}}]}}


def thread(login, resolved=False, outdated=False):
    return {"isResolved": resolved, "isOutdated": outdated, "comments": {"nodes": [{"author": {"login": login}}]}}


def review(login, state, typename="User"):
    return {"author": {"login": login, "__typename": typename}, "state": state, "submittedAt": "2026-12-31T00:00:00Z"}


class FakeGitHub:
    """Answers the radar's three query shapes from in-memory data."""

    def __init__(self, nodes, details=None, open_prs=None, *, fail=None, rate_remaining=4000):
        self.nodes = nodes
        self.details = details or {}
        self.open_prs = open_prs or {}
        self.fail = fail or {}  # phase -> httpx.Response | Exception
        self.rate_remaining = rate_remaining
        self.calls: list[str] = []

    def _rl(self):
        return {"cost": 1, "remaining": self.rate_remaining, "resetAt": "2026-12-31T19:00:00Z"}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        q = json.loads(request.content)
        text = q["query"]
        phase = "search" if "search(query" in text else "detail" if "pullRequest(number" in text else "overlap"
        self.calls.append(phase)
        if phase in self.fail:
            f = self.fail[phase]
            if isinstance(f, Exception):
                raise f
            return f
        if phase == "search":
            return httpx.Response(200, json={"data": {"rateLimit": self._rl(), "search": {
                "issueCount": len(self.nodes), "pageInfo": {"hasNextPage": False, "endCursor": None},
                "nodes": self.nodes}}})
        data = {"rateLimit": self._rl()}
        errors = []
        if phase == "detail":
            for alias, number in re.findall(r"(p\d+): repository\(owner: \"[^\"]+\", name: \"[^\"]+\"\) "
                                            r"\{ pullRequest\(number: (\d+)\)", text):
                d = self.details.get(int(number))
                if d is None:
                    data[alias] = None
                    errors.append({"path": [alias], "message": "Could not resolve to a PullRequest"})
                else:
                    data[alias] = {"pullRequest": d}
        else:
            for alias, owner, name in re.findall(r"(r\d+): repository\(owner: \"([^\"]+)\", name: \"([^\"]+)\"\)",
                                                 text):
                prs = self.open_prs.get(f"{owner}/{name}", [])
                data[alias] = {"pullRequests": {"totalCount": len(prs), "nodes": prs}}
        payload = {"data": data}
        if errors:
            payload["errors"] = errors
        return httpx.Response(200, json=payload)


def open_pr(number, files, repo="acme/api", author="dev", title="other"):
    return {"number": number, "url": f"https://github.com/{repo}/pull/{number}", "title": title,
            "changedFiles": len(files), "author": {"login": author}, "files": {"nodes": [{"path": f} for f in files]}}


def radar(fake, **kw):
    params = svc.RadarParams(orgs=["acme"], **kw)
    return svc.run(params, token="t", transport=httpx.MockTransport(fake), now=NOW)


# ---------------------------------------------------------------------------
# Detection
# ---------------------------------------------------------------------------


def test_detection_signatures_and_plain_human_prs():
    assert any("Swarm author" in r for r in svc.detect(search_node(author="skyslope-swarm-9", author_type="Bot")))
    assert any("Swarm branch" in r for r in svc.detect(search_node(branch="swarm/ap-5251-auth")))
    assert any("Swarm label" in r for r in svc.detect(search_node(labels=["swarm-fix"])))
    assert any("[agent]" in r for r in svc.detect(search_node(title="[agent] bump deps")))
    assert svc.detect(search_node(
        body="> [!NOTE]\n> Claude Opus 5.6 in Claude Code via T3 Code (Swarm), posting on behalf of SkySlope.")
    ) == ["Swarm disclosure in body"]
    assert any("Swarm review" in r for r in svc.detect(search_node(reviewers=["skyslope-swarm"])))
    # "agent" as a plain word (GitHub search ignores the brackets) is not a signal.
    assert svc.detect(search_node(title="ZIP-5442: take GCI off before the agent split")) == []
    assert svc.detect(search_node()) == []


def test_generic_ai_disclosure_alone_is_opt_in():
    # Most of the org's PRs carry one (691 of 995 on 2026-12-31): not a target by itself.
    morgan = search_node(body="> [!NOTE]\n> Claude Opus 5.6 in Claude Code via T3 Code, posting on behalf of Morgan.")
    assert svc.detect(morgan) == []
    assert svc.detect(morgan, any_ai=True) == ["AI-agent disclosure in body"]
    assert svc.detect(search_node(body="🤖 Generated with [Claude Code](x)"), any_ai=True)
    # Alongside a real signal it is listed as support.
    assert svc.detect(search_node(branch="swarm/x", body=morgan["body"])) == [
        "Swarm branch (swarm/x)", "AI-agent disclosure in body"]


def test_named_author_captures_prs_without_signals():
    # Morgan's CI-speed PR had no note, branch chore/optimize-ci-speed.
    n = search_node(author="callmemorgan", branch="chore/optimize-ci-speed")
    assert svc.detect(n) == []
    reasons = svc.detect(n, named_authors=["callmemorgan"])
    assert reasons and "no AI signal" in reasons[0]


def test_author_and_repo_filters_shape_the_search():
    qs = svc.search_queries(["acme"], since="2026-12-24", authors=["kszombathy-skyslope", "skyslope-swarm-9[bot]"],
                            repos=["acme/digisign"])
    assert len(qs) == 2
    assert all("repo:acme/digisign" in q and "org:" not in q for q in qs)
    assert "author:kszombathy-skyslope" in qs[0] and "author:app/skyslope-swarm-9" in qs[1]
    assert "is:open" in qs[0] and "updated:>=2026-12-24" in qs[0]


def test_run_scores_only_detected_prs():
    fake = FakeGitHub([search_node(number=1, branch="swarm/x"), search_node(number=2)],
                      details={1: detail(1, files=(("README.md", 1, 0),))})
    r = radar(fake)
    assert [p["number"] for p in r["prs"]] == [1]
    assert r["status"] == "ok" and fake.calls == ["search", "detail", "overlap"]
    assert r["github"]["graphql_calls"] == 3


# ---------------------------------------------------------------------------
# Risk tiers
# ---------------------------------------------------------------------------


def _tier(repo, *paths, adds=10, dels=0, changed=None):
    files = [{"path": p} for p in paths]
    return svc.risk_tier(repo, files, additions=adds, deletions=dels,
                         changed_files=changed if changed is not None else len(files))


@pytest.mark.parametrize("path", [
    "services/user/Infrastructure/Auth/InternalServiceAuthExtensions.cs", "src/okta/client.ts",
    "infra/main.tf", "db/migrations/0042_add_col.sql", "argo/applicationset.yaml",
    ".github/workflows/unit-test.yml", "src/pii/redact.py", "libs/shared-utils/index.ts",
])
def test_high_paths(path):
    r = _tier("acme/api", path)
    assert r["tier"] == "HIGH" and r["reasons"][0].startswith("HIGH")


def test_high_repo_and_large_diff():
    assert _tier("acme/books-deployments", "overlays/integ/config.json")["tier"] == "HIGH"
    big = _tier("acme/api", "src/ui/Button.tsx", adds=900)
    assert big["tier"] == "HIGH" and "large diff" in big["reasons"][0]


def test_med_and_low_paths():
    assert _tier("acme/api", "src/api/controllers/Contacts.cs")["tier"] == "MED"
    assert _tier("acme/api", "src/components/Banner.tsx")["tier"] == "MED"
    low = _tier("acme/api", "tests/auth/test_login.py", "docs/guide.md", "src/locales/en.json")
    assert low["tier"] == "LOW"
    # A shared *service* is not a shared library.
    assert _tier("acme/shared-contacts-api", "README.md")["tier"] == "LOW"
    # Live false positives from the 2026-12-31 run.
    assert _tier("acme/api", "services/x/DigiSign.Sender.Application.csproj")["tier"] == "MED"  # not "csp"
    assert _tier("acme/api", "integration-tests/test-rets-login-logout.js")["tier"] == "LOW"
    assert _tier("acme/api", "apps/ui/src/shared/app/label.ts")["tier"] == "MED"


def test_truncated_file_list_is_never_low():
    r = _tier("acme/api", "docs/a.md", changed=20)
    assert r["tier"] == "MED" and any("file list cut" in x for x in r["reasons"])


# ---------------------------------------------------------------------------
# Test proof, CI and reviews
# ---------------------------------------------------------------------------


def test_red_on_base_proof():
    files = [{"path": "src/x.ts"}, {"path": "src/x.test.ts"}]
    assert svc.test_proof(files, "The new test is red on base and green on fix.")["level"] == "strong"
    assert svc.test_proof(files, "With the fix reverted, the test fails.")["level"] == "strong"
    assert svc.test_proof(files, "Adds tests.")["level"] == "tests_only"
    assert svc.test_proof([{"path": "src/x.ts"}], "red on base")["level"] == "claim_only"
    assert svc.test_proof([{"path": "src/x.ts"}], "")["level"] == "none"


def test_approval_gate_is_not_ci():
    pr = detail(checks=(check("build"), check("App or code owner approval", conclusion=None, status="IN_PROGRESS")))
    ci = svc.ci_state(pr)
    assert ci["state"] == "pass" and ci["approval_gates"] == ["App or code owner approval: pending"]


def test_bot_reviewers_still_active():
    pr = detail(checks=(check("build"), check("CodeRabbit", conclusion=None, status="IN_PROGRESS", required=False)),
                reviews=(review("chatgpt-codex-connector", "COMMENTED", "Bot"), review("alice", "APPROVED"),
                         review("alice", "COMMENTED")),
                threads=(thread("chatgpt-codex-connector"), thread("chatgpt-codex-connector", resolved=True)),
                requests=({"__typename": "Bot", "login": "copilot-pull-request-reviewer"},))
    ci = svc.ci_state(pr)
    rv = svc.review_state(pr, ci)
    assert rv["bots"]["Codex"]["unresolved_threads"] == 1
    assert rv["bots"]["CodeRabbit"]["active"] == ["check still running"]
    assert rv["bots"]["Copilot"]["active"] == ["review requested, not submitted"]
    assert rv["humans"] == {"alice": "APPROVED"}  # a later comment does not undo the approval
    assert len(rv["active_bots"]) == 3


# ---------------------------------------------------------------------------
# Overlap
# ---------------------------------------------------------------------------


def _scanned(number, files, author="dev"):
    return {"number": number, "url": f"https://github.com/acme/api/pull/{number}", "title": "other",
            "author": author, "files": files, "files_complete": True}


def test_overlap_code_vs_incidental_and_partial_scan():
    scan = {"ok": True, "total": 80, "prs": [
        _scanned(1, ["src/api/handler.ts"]),  # itself
        _scanned(2, ["src/api/handler.ts", "README.md"], author="bob"),
        _scanned(3, ["README.md"]),
        _scanned(4, ["src/other.ts"]),
        _scanned(5, ["apps/api/package.json", "docs/threat-model.md"]),
    ]}
    ov = svc.overlap_for("https://github.com/acme/api/pull/1",
                         ["src/api/handler.ts", "README.md", "apps/api/package.json", "docs/threat-model.md"], scan)
    assert [o["number"] for o in ov["with"]] == [2] and ov["with"][0]["shared"] == ["README.md", "src/api/handler.ts"]
    assert [o["number"] for o in ov["incidental"]] == [3, 5]  # docs/manifests only: not a routing reason
    assert "5 most recently updated of 80" in ov["status"]


def test_overlap_unread_is_not_no_overlap():
    ov = svc.overlap_for("u", ["a.ts"], {"ok": False, "error": "GitHub API error (502)"})
    assert ov["checked"] is False and ov["status"] == "not checked (GitHub API error (502))"


# ---------------------------------------------------------------------------
# Routing (end to end through run)
# ---------------------------------------------------------------------------


def _one(details, open_prs=None, **node_kw):
    node_kw.setdefault("branch", "swarm/x")
    fake = FakeGitHub([search_node(number=1, **node_kw)], details={1: details}, open_prs=open_prs or {})
    return radar(fake)["prs"][0]


def test_route_fix_when_required_check_fails():
    p = _one(detail(checks=(check("build", "FAILURE"), check("test"))))
    assert p["routing"]["route"] == svc.ROUTE_FIX and "build" in p["routing"]["reasons"][0]


def test_route_fix_when_bot_still_active():
    p = _one(detail(threads=(thread("coderabbitai"),)))
    assert p["routing"]["route"] == svc.ROUTE_FIX
    assert "CodeRabbit" in p["routing"]["reasons"][0]


def test_route_live_for_high_risk_green():
    p = _one(detail(files=(("src/auth/session.ts", 5, 1), ("src/auth/session.test.ts", 9, 0))),
             body="red on base, green on fix")
    assert p["risk"]["tier"] == "HIGH" and p["routing"]["route"] == svc.ROUTE_LIVE


def test_route_unit_only_for_med_with_strong_proof_and_no_overlap():
    p = _one(detail(files=(("src/api/handler.ts", 5, 1), ("src/api/handler.test.ts", 9, 0))),
             open_prs={"acme/api": [open_pr(9, ["src/unrelated.ts"])]},
             body="The new test fails on the base commit and passes with the fix.")
    assert p["proof"]["level"] == "strong"
    assert p["routing"]["route"] == svc.ROUTE_UNIT


def test_route_live_for_med_without_proof():
    p = _one(detail(files=(("src/api/handler.ts", 5, 1),)))
    assert p["routing"]["route"] == svc.ROUTE_LIVE and "without red-on-base proof" in p["routing"]["reasons"][0]


def test_route_unit_only_for_low():
    p = _one(detail(files=(("docs/guide.md", 5, 1),)))
    assert p["risk"]["tier"] == "LOW" and p["routing"]["route"] == svc.ROUTE_UNIT


def test_route_live_when_overlapping_open_pr():
    p = _one(detail(files=(("docs/guide.md", 5, 1), ("src/locales/en.json", 1, 1))),
             open_prs={"acme/api": [open_pr(7, ["src/locales/en.json"])]})
    assert p["routing"]["route"] == svc.ROUTE_LIVE and "#7" in p["routing"]["reasons"][-1]


def test_route_live_when_no_ci_reported():
    p = _one(detail(files=(("docs/guide.md", 1, 0),), rollup=False))
    assert p["ci"]["state"] == "none" and p["routing"]["route"] == svc.ROUTE_LIVE


# ---------------------------------------------------------------------------
# Fail closed
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("response,reason", [
    (httpx.Response(401, json={"message": "Bad credentials"}), "auth failed (401"),
    (httpx.Response(403, json={"message": "API rate limit exceeded"}), "quota exhausted"),
    (httpx.Response(200, json={"data": None, "errors": [{"type": "RATE_LIMITED", "message": "limit"}]}),
     "quota exhausted"),
    (httpx.Response(502, text="bad gateway"), "GitHub API error (502)"),
    (httpx.ConnectError("boom"), "GitHub unreachable (ConnectError)"),
])
def test_search_failure_is_not_checked_never_zero(response, reason):
    r = radar(FakeGitHub([], fail={"search": response}))
    assert r["status"] == "not_checked" and reason in r["reason"]
    assert r["prs"] == [] and r["summary"] is None
    assert svc.headline(r).startswith("Swarm PRs: not checked (")
    page = svc.render_html(r)
    assert "Not checked" in page and "PRs found" not in page


def test_no_token_and_quota_floor():
    r = svc.run(svc.RadarParams(orgs=["acme"]), token=None, transport=httpx.MockTransport(FakeGitHub([])), now=NOW)
    assert r["status"] == "not_checked" and "no GitHub token" in r["reason"]
    fake = FakeGitHub([search_node(number=1, branch="swarm/x")], details={1: detail()}, rate_remaining=100)
    r = radar(fake, min_remaining=300)
    assert r["status"] == "partial" and fake.calls == ["search"]
    p = r["prs"][0]
    assert p["routing"]["route"].startswith("Not checked (shared GitHub GraphQL quota low (100 points left")
    assert p["risk"]["tier"] == "UNKNOWN"


def test_detail_failure_never_routes_safe():
    fake = FakeGitHub([search_node(number=1, branch="swarm/x")], fail={"detail": httpx.Response(500)})
    r = radar(fake)
    p = r["prs"][0]
    assert r["status"] == "partial"
    assert p["routing"]["route"] == "Not checked (GitHub API error (500))"
    assert r["summary"]["routing"][svc.ROUTE_UNIT] == 0 and r["summary"]["routing"]["Not checked"] == 1


def test_missing_pr_in_batch_is_not_checked():
    fake = FakeGitHub([search_node(number=1, branch="swarm/x"), search_node(number=2, branch="swarm/y")],
                      details={1: detail(1, files=(("docs/a.md", 1, 0),))})
    r = radar(fake)
    by = {p["number"]: p for p in r["prs"]}
    assert by[1]["checked"] and not by[2]["checked"]
    assert "Could not resolve" in by[2]["routing"]["route"]


def test_overlap_failure_and_call_cap():
    fake = FakeGitHub([search_node(number=1, branch="swarm/x")],
                      details={1: detail(1, files=(("docs/a.md", 1, 0),))}, fail={"overlap": httpx.Response(502)})
    p = radar(fake)["prs"][0]
    assert p["overlap"]["checked"] is False and p["routing"]["route"] == svc.ROUTE_LIVE
    fake = FakeGitHub([search_node(number=1, branch="swarm/x")], details={1: detail(1)})
    r = radar(fake, max_calls=1)
    assert r["prs"][0]["routing"]["route"].startswith("Not checked (call cap reached (1 GraphQL calls")


def test_limit_marks_run_partial():
    nodes = [search_node(number=i, branch="swarm/x", updated=f"2026-12-31T1{i}:00:00Z") for i in range(3)]
    fake = FakeGitHub(nodes, details={i: detail(i, files=(("docs/a.md", 1, 0),)) for i in range(3)})
    r = radar(fake, limit=2)
    assert [p["number"] for p in r["prs"]] == [2, 1] and len(r["not_scored"]) == 1
    assert r["status"] == "partial" and r["summary"]["prs_found"] == 3


# ---------------------------------------------------------------------------
# HTML + terminal rendering
# ---------------------------------------------------------------------------

EVIL = '<script>alert(1)</script>"><img src=x onerror=alert(2)>'


def test_html_is_self_contained_and_escapes_pr_text():
    fake = FakeGitHub([search_node(number=1, branch="swarm/<b>x</b>", title=EVIL, author="skyslope-swarm-3")],
                      details={1: detail(1, files=(("src/<svg onload=alert(3)>.ts", 1, 0),))},
                      open_prs={"acme/api": [open_pr(5, ["src/<svg onload=alert(3)>.ts"], title=EVIL)]})
    page = svc.render_html(radar(fake))
    assert "<script>alert" not in page and "<img src=x" not in page and "<svg onload" not in page
    assert "&lt;script&gt;alert(1)&lt;/script&gt;&quot;&gt;&lt;img" in page
    # No external resources of any kind.
    assert not re.search(r"<link\b|src=\"https?:|@import|url\(\s*['\"]?https?:", page)
    assert "Content-Security-Policy" in page
    # Exactly one script tag (the inline filter), and the PR link is a github.com PR URL.
    assert page.count("<script>") == 1
    assert 'href="https://github.com/acme/api/pull/1"' in page
    # KPI cards and filter pills by risk, routing and repo.
    assert 'class="kpis"' in page and 'data-k="risk"' in page and 'data-k="route"' in page and 'data-k="repo"' in page


def test_html_never_links_a_non_github_url():
    node = search_node(number=1, branch="swarm/x")
    node["url"] = "javascript:alert(1)"
    fake = FakeGitHub([node], details={1: detail(1, files=(("docs/a.md", 1, 0),))})
    page = svc.render_html(radar(fake))
    assert 'href="javascript' not in page


def test_cli_table_json_html_and_exit_codes(tmp_path, monkeypatch):
    from src.app.config import settings
    from src.cli.main import app

    fake = FakeGitHub([search_node(number=1, branch="swarm/x", title="[bold red]not markup[/bold red]")],
                      details={1: detail(1, files=(("docs/a.md", 1, 0),))})
    monkeypatch.setattr(settings, "github_token", "t")
    monkeypatch.setattr(svc, "run", functools.partial(svc.run, transport=httpx.MockTransport(fake), now=NOW))
    out = CliRunner().invoke(app, ["swarm-radar", "--org", "acme", "--html", str(tmp_path / "r.html"),
                                   "--json-out", str(tmp_path / "r.json")], env={"COLUMNS": "200"})
    assert out.exit_code == 0, out.output
    assert "[bold red]not markup[/bold red]" in out.output  # titles are text, not rich markup
    assert "GitHub GraphQL calls used: 3 of 40" in out.output
    assert json.loads((tmp_path / "r.json").read_text())["summary"]["prs_found"] == 1
    assert (tmp_path / "r.html").read_text().startswith("<!doctype html>")

    out = CliRunner().invoke(app, ["swarm-radar", "--org", "acme", "--json"])
    assert out.exit_code == 0 and json.loads(out.output)["status"] == "ok"

    bad = FakeGitHub([], fail={"search": httpx.Response(401)})
    monkeypatch.setattr(svc, "run", functools.partial(svc.run.func, transport=httpx.MockTransport(bad), now=NOW))
    out = CliRunner().invoke(app, ["swarm-radar", "--org", "acme"])
    assert out.exit_code == 2 and "not checked (GitHub auth failed" in out.output


@pytest.mark.parametrize("name", ["approval workflow integration tests", "codeowners lint",
                                  "App or code owner approval", None])
def test_failed_rollup_never_routes_to_unit_only_without_an_explanation(name):
    pr = detail(checks=(check("build"), check(name, "FAILURE")) if name else ())
    pr["commits"]["nodes"][0]["commit"]["statusCheckRollup"]["state"] = "FAILURE"
    ci = svc.ci_state(pr)
    assert ci["state"] == ("fail" if name else "none")
    assert not ci["approval_gates"]
    result = svc.route(detail_ok=True, detail_error=None, risk={"tier": "LOW"}, ci=ci,
                       reviews={"active_bots": []}, proof={}, overlap={"checked": True}, pr=pr)
    assert result["route"] != svc.ROUTE_UNIT


def test_unexplained_negative_rollup_and_similarly_named_pending_checks():
    pr = detail(checks=(check("build"),))
    rollup = pr["commits"]["nodes"][0]["commit"]["statusCheckRollup"]
    rollup["state"] = "FAILURE"
    assert svc.ci_state(pr)["state"] == "none"
    rollup["contexts"]["nodes"].append(check("lint", "FAILURE", required=False))
    rollup["contexts"]["totalCount"] = 2
    assert svc.ci_state(pr)["state"] == "pass"
    ci = svc.ci_state(detail(checks=(check("build"), check("Approval integration", None, "IN_PROGRESS"))))
    assert ci["state"] == "pending" and not ci["approval_gates"]
