"""n73: gap-ready alerts group cases by capability; a run no read-only worker can
run is recorded once, not announced; a failed deployments search is never
"no deploy source"; a configured multi-image source (agent-coach) is read
without a code search.
"""

from __future__ import annotations

import httpx
import pytest

from src.app import build_targets
from src.app.github_client import GitHubClient, GitHubSearchFailed, GitHubSearchThrottled
from src.app.services import gap_ready
from tests.test_gap_ready import THREAD, Sender, _moved, _run, _flags, db  # noqa: F401

pytestmark = pytest.mark.asyncio


def _gap_with(labels: dict[str, list[str]]):
    """A gap_fn giving every case of the run the labels named for it."""
    async def fn(db, run):
        ids = list(run.routing)
        gaps = [{"id": i, "code": "not_automatable", "worker_can_try": True,
                 "capabilities": labels.get(i, [])} for i in ids]
        from src.app import runner_capabilities as rc
        return {"total_cases": len(ids), "worker_case_ids": ids, "gap": gaps,
                "capability_buckets": rc.buckets(gaps, ids),
                "read_only_case_ids": rc.read_only_runnable(gaps, ids)}
    return fn


async def test_the_alert_groups_open_cases_by_capability(db):
    await _moved(db, "SK-1")
    await _run(db, 1, "SK-1", cases=3)
    send = Sender()
    result = await gap_ready.sweep(db, gap_fn=_gap_with({"c0": ["needs-sim"], "c1": ["needs-vault-caps"]}),
                                   send=send)
    assert result.sent == [1]
    msg = send.calls[0][1]
    assert ("By capability: needs-sim 1 (`c0`) · needs-vault-caps 1 (`c1`) · "
            "no-special-capability 1 (`c2`). A read-only worker can run 2.") in msg
    assert "uat-gap <KEY> --preflight" in msg and "no needs-sim, needs-card-host or manual-only" in msg


async def test_a_run_only_a_sim_or_card_host_can_run_is_recorded_once_not_announced(db):
    await _moved(db, "SK-1")
    await _run(db, 1, "SK-1", cases=2)
    await _run(db, 2, "SK-1", cases=1)
    send = Sender()
    fn = _gap_with({"c0": ["needs-sim"], "c1": ["needs-card-host", "needs-sentry"]})

    async def gap_fn(db, run):
        out = await fn(db, run)
        if run.id == 2:  # run 2's one case needs nothing special
            out["gap"][0]["capabilities"] = []
            from src.app import runner_capabilities as rc
            out["capability_buckets"] = rc.buckets(out["gap"], out["worker_case_ids"])
            out["read_only_case_ids"] = rc.read_only_runnable(out["gap"], out["worker_case_ids"])
        return out

    first = await gap_ready.sweep(db, gap_fn=gap_fn, send=send)
    assert first.sent == [2]
    assert first.not_runnable == [(1, "all 2 open case(s) need needs-sim or needs-card-host; "
                                      "a read-only worker cannot run any")]
    assert "run 1," not in send.calls[0][1] and "run 2," in send.calls[0][1]
    row = await db[gap_ready.DISPATCHES].find_one({"_id": 1})
    assert row["state"] == gap_ready.STATE_NOT_RUNNABLE
    assert row["not_runnable_reason"].startswith("all 2 open case(s) need")
    assert row["buckets"] == {"needs-sim": ["c0"], "needs-card-host": ["c1"], "needs-sentry": ["c1"]}
    assert any("not announced, recorded not_runnable" in ln for ln in first.log_lines())

    second = await gap_ready.sweep(db, gap_fn=gap_fn, send=send)
    assert second.not_runnable == [] and second.sent == [] and len(send.calls) == 1


async def test_dry_run_names_the_not_runnable_run_and_writes_nothing(db):
    await _moved(db, "SK-1")
    await _run(db, 1, "SK-1", cases=1)
    result = await gap_ready.sweep(db, dry_run=True, gap_fn=_gap_with({"c0": ["needs-sim"]}), send=Sender())
    assert result.not_runnable and result.message is None
    assert any("would be recorded not_runnable" in ln for ln in result.log_lines())
    assert await db[gap_ready.DISPATCHES].count_documents({}) == 0


async def test_a_gap_without_capability_fields_is_announced_as_before(db):
    await _moved(db, "SK-1")
    await _run(db, 1, "SK-1", cases=1)

    async def old(db, run):
        return {"total_cases": 1, "worker_case_ids": ["c0"], "gap": [{"id": "c0", "code": "x"}]}

    assert (await gap_ready.sweep(db, gap_fn=old, send=Sender())).sent == [1]


# --- deploy sources -------------------------------------------------------------------


@pytest.mark.parametrize("status", [500, 502, 422])
async def test_a_failed_code_search_raises_and_is_never_no_matches(monkeypatch, status):
    class Resp:
        status_code = status
        headers: dict = {}

        def json(self):
            return {"message": "Server Error"}

    class Client:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, headers=None):
            return Resp()

    monkeypatch.setattr(httpx, "AsyncClient", Client)
    gh = GitHubClient(token="t")
    monkeypatch.setattr(gh, "_throttle_retry_after", lambda r: None)
    with pytest.raises(GitHubSearchFailed) as e:
        await gh.search_code_hits('"repoName: agent-coach"', "repo:acme/deployments")
    assert isinstance(e.value, GitHubSearchThrottled)  # every throttle-aware caller handles it


async def test_a_failed_deployments_search_is_an_error_not_no_source():
    class GH:
        async def list_tree(self, repo, ref):
            return ["team/pipelines/coach-api/values.yaml"]

        async def fetch_files_at_ref(self, repo, ref, paths):
            return {}

        async def search_code_hits(self, query, scope, max_hits=8):
            raise GitHubSearchFailed("GitHub code search failed (status 500)")

    out = await build_targets.discover_deployments(
        GH(), [{"repository": "acme/coach", "files_changed": []}], deployments_repos=["acme/deployments"])
    assert out["deploy_sources"] == {}
    assert any("could not search" in e and "acme/coach" in e for e in out["errors"])


async def test_a_configured_multi_image_source_is_read_without_a_search():
    """agent-coach ships three Argo apps; naming them in DEPLOY_STATE_SOURCES
    means no code search decides whether its deploy is read."""
    searched = []

    class GH:
        async def list_tree(self, repo, ref):
            return ["mobile/agent-coach-api/integ-west/values.yaml"]

        async def fetch_files_at_ref(self, repo, ref, paths):
            return {}

        async def search_code_hits(self, query, scope, max_hits=8):
            searched.append(query)
            return []

    configured = {"acme/agent-coach": {
        "integ-west (agent-coach-api)": "acme/deployments/mobile/agent-coach-api/integ-west/values.yaml",
        "integ-west (ayce-public-ui)": "acme/deployments/mobile/ayce-public-ui/integ-west/values.yaml"}}
    out = await build_targets.discover_deployments(
        GH(), [{"repository": "acme/agent-coach", "files_changed": []}],
        configured_sources=configured, deployments_repos=["acme/deployments"])
    assert searched == [] and out["errors"] == []
    assert "acme/agent-coach" not in out["deploy_sources"]  # the configured map is used as written
