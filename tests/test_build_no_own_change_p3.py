"""p3 (2026-12-22): "build unverifiable for skyslope/skyslope-mcp: comparison failed".

Seven skyslope-mcp verification tickets (SK-3428, 3397, 3399, 3398, 3480, 3477,
3479) have only PRs tagged with another key: their work merged under SK-3021 or
SK-2963. ``gate_prs`` sets every one aside, so the target has no commit and no
compare runs. ``_build_status`` then fell through to the "comparison failed"
fallback, and routing held 61 cases as blocked_environment. Run 284 (SK-3479)
held 25.

The honest answer: no commit of this ticket exists to compare, so the cases
run and the runner's UI gate is the only check (as the sign-off check already
said). What the same read says about the other ticket's PRs is a note only.
PR shapes and the deploy entry are copied from the live read on 2026-12-22.
"""

from __future__ import annotations

import pytest

from src.app import build_targets as bt
from src.app import deploy_check
from src.app.config import settings
from src.app.services import uat_runs
from src.app.services.uat_runs import _build_for

REPO = "skyslope/skyslope-mcp"
SRC = "skyslope/fnf-deployments/fnf/skyslope-mcp"


def _pr(n, status, title, sha, merged_at=None):
    return {"repository": REPO, "number": n, "url": f"https://github.com/{REPO}/pull/{n}",
            "status": status, "title": title, "source_branch": None,
            "merge_commit_sha": sha if status == "MERGED" else None,
            "head_sha": None if status == "MERGED" else sha, "merged_at": merged_at,
            "files_changed": [{"filename": "src/tools/digisign.ts"}]}


def sk3479_prs():
    return [
        _pr(242, "MERGED", "SK-3021 feat(digisign): drop templates mode, report formsLinked, bind standalone Send",
            "dc5c3e1eb707", "2026-12-01T00:00:00Z"),
        _pr(244, "MERGED", "SK-3021 refactor(digisign): compact draft receipts on create and update",
            "cfce85181d5d", "2026-12-03T00:00:00Z"),
        _pr(257, "MERGED", "SK-3021 feat(digisign): fill multiple draft signer roles in one save",
            "24d4fa82c287", "2026-12-15T00:00:00Z"),
        _pr(259, "OPEN", "SK-3021 feat(digisign): fill optional signer roles when copying a template",
            "3f9e92a79ef1"),
    ]


def _state(included: dict, error=None):
    """The deploy read: integ-west and staging-west, both serving copies."""
    def entry(env, tag):
        return {"repo": REPO, "env": env, "source": f"{SRC}/{env}/values.yaml", "tag": tag,
                "deployed_commit": "029d646", "error": error, "ships": None, "role": "serving",
                "prs": [{"number": n, "url": f"https://github.com/{REPO}/pull/{n}", "included": inc,
                         "detail": "" if inc is not None else "GitHub compare failed", "ships": None}
                        for n, inc in included.items()]}
    return [entry("integ-west", "main-029d646"), entry("staging-west", "refstagsv0.1.3-029d646")]


async def _target(included, error=None):
    prs = sk3479_prs()
    await bt.annotate_ticket_match(None, prs, ["SK-3479"])
    assert {p["ticket_match"] for p in prs} == {"other"}
    [t] = bt.build_targets(prs, None, _state(included, error), [])
    return t, prs


@pytest.mark.asyncio
async def test_sk3479_other_ticket_only_runs_with_the_ui_gate_not_comparison_failed(monkeypatch):
    monkeypatch.setattr(settings, "uat_test_env", "integ,integ-west")
    t, prs = await _target({242: True, 244: True, 257: True, 259: False})
    assert t["commit"] is None and t["gate"]["prs"] == []
    assert t["deploy"][0]["included"] is None  # nothing of this ticket was compared

    b = _build_for(t, prs, "integ,integ-west")
    assert b["status"] == "unverified"  # was "unverifiable" with "comparison failed"
    assert b["source"] == "no_ticket_commit"
    assert "comparison failed" not in b["detail"]
    assert b["detail"].startswith(
        "no PR linked in skyslope/skyslope-mcp is SK-3479's change (#242, #244, #257, #259: SK-3021's), "
        "so there is no commit of it to compare with integ-west (main-029d646); "
        "the cases run and the runner's UI gate is the only check")
    # The other ticket's PRs, from the same read: a note, never the verdict.
    assert b["detail"].endswith(
        "For reference only, SK-3021's PRs: integ-west contains #242, #244, #257; does not contain #259")
    assert b["env"] == "integ-west" and b["deployed_commit"] == "029d646"
    # #259 (SK-3021's, open) never makes this ticket "not merged".
    assert b["status"] != "pr_not_merged"


@pytest.mark.asyncio
async def test_routing_lets_the_cases_run(monkeypatch):
    monkeypatch.setattr(settings, "uat_test_env", "integ,integ-west")
    t, prs = await _target({242: True, 244: True, 257: True, 259: False})
    b = _build_for(t, prs, "integ,integ-west")
    cases = [{"id": "c1", "title": "List envelopes",
              "case": {"title": "List envelopes", "surface": "backend_http",
                       "steps": ["call skyslope-mcp digisign_list_envelopes"]}}]
    profiles = {"api": {"repos": [REPO], "surfaces": ["backend_http"]}}
    routing = uat_runs.route_cases(cases, [t], [b], profiles)
    assert routing["c1"]["repos"] == [REPO]
    assert routing["c1"]["not_run"] is None and routing["c1"]["leg"] == "api"


@pytest.mark.asyncio
async def test_unreadable_build_says_so_and_still_does_not_fake_a_verdict(monkeypatch):
    monkeypatch.setattr(settings, "uat_test_env", "integ-west")
    t, prs = await _target({242: None, 244: None, 257: None, 259: None},
                           error="could not read skyslope/fnf-deployments/fnf/skyslope-mcp/integ-west/values.yaml")
    b = _build_for(t, prs, "integ-west")
    assert b["status"] == "unverified"
    assert "integ-west could not be read: could not read" in b["detail"]
    assert "contains" not in b["detail"]


@pytest.mark.asyncio
async def test_unread_other_pr_is_said_as_unread(monkeypatch):
    monkeypatch.setattr(settings, "uat_test_env", "integ-west")
    t, prs = await _target({242: True, 244: None, 257: True, 259: False})
    b = _build_for(t, prs, "integ-west")
    assert "could not tell for #244 (GitHub compare failed)" in b["detail"]


@pytest.mark.asyncio
async def test_sign_off_check_agrees(monkeypatch):
    monkeypatch.setattr(settings, "uat_test_env", "integ-west")
    t, prs = await _target({242: True, 244: True, 257: True, 259: False})
    b = _build_for(t, prs, "integ-west")
    r = deploy_check.evaluate({"targets": [t], "builds": [b]}, "uat")
    assert r["status"] == "ok"
    assert r["notes"] == ["skyslope-mcp: no linked PR is this ticket's change, so its deploy was not checked"]


def test_own_pr_with_no_recorded_reason_no_longer_says_comparison_failed(monkeypatch):
    """The fallback is reached only when nothing of the ticket was compared."""
    monkeypatch.setattr(settings, "uat_test_env", "integ")
    target = {"repo": REPO, "commit": "abc1234", "platform": "backend",
              "gate": {"prs": [{"number": 7, "status": "MERGED"}]},
              "deploy": [{"env": "integ", "tag": "main-029d646", "deployed_commit": "029d646",
                          "error": None, "included": None, "detail": None}]}
    b = _build_for(target, [{"repository": REPO, "number": 7, "status": "MERGED"}])
    assert b["status"] == "unverifiable"
    assert b["detail"] == "no PR of this ticket was compared with this build"
