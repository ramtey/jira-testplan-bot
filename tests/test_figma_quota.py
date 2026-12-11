"""Design context must cost as few Figma file reads as possible.

Pinned 2026-12-11. Figma bills /v1/files and /v1/files/:key/nodes as Tier 1,
and a View/Collab seat gets that tier per MONTH ("up to 20/month"; Figma's
own examples say 6). On 2026-12-07 the bot's budget ran out with a
Retry-After of 372304s and every plan with a Figma link lost its design for
4.3 days. Each regeneration, each sibling ticket, the parent fetch and the
health probe had been spending a whole-file read apiece.

The rules:
1. a design read once is served from the cache — regenerations and siblings
   that link the same frame cost no request;
2. a link to a frame reads only that frame (/nodes), never the whole file;
3. an error is never cached, and never turns into "no design";
4. a 429 stops every later fetch until Figma's Retry-After passes;
5. the health probe spends no Tier 1 read;
6. a run records "linked", "included" and "why not" separately.
"""
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from mongomock_motor import AsyncMongoMockClient

from src.app import figma_client as fc
from src.app import figma_design_cache
from src.app.figma_client import FigmaClient, parse_figma_url
from src.app.models import GenerateTestPlanRequest
from src.app.services.test_plan_generator import derive_context_flags, derive_figma_flags
from src.app.token_service import TokenErrorType, TokenHealthService

NODE_URL = ("https://www.figma.com/design/ZXO9bzWfJ0EQ1klg3hraMa/Sign-in-Person"
            "?node-id=4023-1549&m=dev&focus-id=4023-3194")
FILE_URL = "https://www.figma.com/design/ZXO9bzWfJ0EQ1klg3hraMa/Sign-in-Person"

NODES_BODY = {
    "name": "Sign in Person - NJ",
    "lastModified": "2026-12-01T00:00:00Z",
    "version": "111",
    "nodes": {
        "4023:1549": {
            "document": {
                "id": "4023:1549", "name": "Host signing", "type": "FRAME",
                "children": [
                    {"id": "1:2", "name": "Who's signing?", "type": "FRAME"},
                    {"id": "1:3", "name": "Start button", "type": "COMPONENT"},
                ],
            },
            "components": {"1:3": {"name": "Button/Primary", "description": "CTA"}},
        }
    },
}
FILE_BODY = {
    "name": "Sign in Person - NJ", "version": "111",
    "document": {"type": "DOCUMENT", "children": [
        {"id": "0:1", "name": "Page 1", "type": "CANVAS",
         "children": [{"id": "2:1", "name": "Home", "type": "FRAME"}]},
    ]},
}


def _resp(status, *, json_body=None, headers=None):
    return httpx.Response(status, json=json_body if json_body is not None else {},
                          headers=headers or {},
                          request=httpx.Request("GET", "https://api.figma.com/v1/x"))


@pytest.fixture
def figma(monkeypatch):
    """A token, a scratch cache, and a scripted Figma that logs each request."""
    monkeypatch.setattr(fc.settings, "figma_token", "fig-token", raising=False)
    monkeypatch.setattr(fc.settings, "figma_healthcheck_file_key", None, raising=False)
    monkeypatch.setattr(fc.settings, "figma_cache_ttl_hours", 168.0, raising=False)
    db = AsyncMongoMockClient(tz_aware=True)["figma_test"]
    monkeypatch.setattr(figma_design_cache, "get_db", lambda: db)
    fc._INFLIGHT.clear()
    calls: list[tuple[str, dict]] = []
    script: dict = {}

    async def _get(self, url, **kwargs):
        calls.append((url, dict(kwargs.get("params") or {})))
        for suffix, response in script.items():
            if url.endswith(suffix):
                return response() if callable(response) else response
        raise AssertionError(f"unexpected Figma request {url}")

    monkeypatch.setattr(httpx.AsyncClient, "get", _get)
    return script, calls, db


# 2. Only the linked frame ----------------------------------------------------

class TestTheLinkedFrameIsAllThatIsRead:
    def test_browser_node_id_becomes_api_form(self):
        assert parse_figma_url(NODE_URL) == ("ZXO9bzWfJ0EQ1klg3hraMa", "4023:1549")

    def test_encoded_colon_is_accepted(self):
        url = "https://www.figma.com/file/AbC123/x?node-id=2303%3A19451"
        assert parse_figma_url(url) == ("AbC123", "2303:19451")

    def test_no_node_id_means_a_file_read(self):
        assert parse_figma_url(FILE_URL) == ("ZXO9bzWfJ0EQ1klg3hraMa", None)

    def test_a_malformed_node_id_is_dropped_not_sent(self):
        url = "https://www.figma.com/proto/AbC123/x?node-id=garbage"
        assert parse_figma_url(url) == ("AbC123", None)

    def test_not_figma(self):
        assert parse_figma_url("https://example.com/design/x") == (None, None)

    @pytest.mark.asyncio
    async def test_a_frame_link_calls_nodes_with_depth_and_no_components(self, figma):
        script, calls, _ = figma
        script["/files/ZXO9bzWfJ0EQ1klg3hraMa/nodes"] = _resp(200, json_body=NODES_BODY)
        result = await FigmaClient().fetch_design(NODE_URL)
        assert [c[0] for c in calls] == [
            "https://api.figma.com/v1/files/ZXO9bzWfJ0EQ1klg3hraMa/nodes"]
        assert calls[0][1]["ids"] == "4023:1549"
        assert calls[0][1]["depth"] == fc._NODE_DEPTH
        ctx = result.context
        assert result.reason is None and result.source == "live"
        assert ctx.node_name == "Host signing"
        assert ctx.node_ids == ["4023:1549"]
        assert {f.name for f in ctx.frames} >= {"Host signing", "Who's signing?"}
        # Components come from the /nodes payload itself — no second request.
        assert [c.name for c in ctx.components] == ["Button/Primary"]

    @pytest.mark.asyncio
    async def test_a_file_link_reads_shallow_and_keeps_the_tier3_components_call(self, figma):
        script, calls, _ = figma
        script["/files/ZXO9bzWfJ0EQ1klg3hraMa"] = _resp(200, json_body=FILE_BODY)
        script["/components"] = _resp(200, json_body={"meta": {"components": [{"name": "Chip"}]}})
        result = await FigmaClient().fetch_design(FILE_URL)
        assert calls[0][1] == {"depth": fc._FILE_DEPTH}
        assert calls[1][0].endswith("/components")
        assert [f.name for f in result.context.frames] == ["Page 1", "Home"]
        assert [c.name for c in result.context.components] == ["Chip"]

    @pytest.mark.asyncio
    async def test_a_deleted_frame_still_returns_the_file_name(self, figma):
        script, _, _ = figma
        script["/nodes"] = _resp(200, json_body={**NODES_BODY, "nodes": {"4023:1549": None}})
        result = await FigmaClient().fetch_design(NODE_URL)
        assert result.context.file_name == "Sign in Person - NJ"
        assert result.context.frames == []


# 1. Cache ----------------------------------------------------------------------

class TestADesignIsReadOnce:
    @pytest.mark.asyncio
    async def test_a_regeneration_costs_no_request(self, figma):
        script, calls, _ = figma
        script["/nodes"] = _resp(200, json_body=NODES_BODY)
        first = await FigmaClient().fetch_design(NODE_URL)
        second = await FigmaClient().fetch_design(NODE_URL)
        assert len(calls) == 1
        assert second.source == "cache"
        assert second.context == first.context

    @pytest.mark.asyncio
    async def test_a_sibling_linking_the_same_frame_shares_the_read(self, figma):
        script, calls, _ = figma
        script["/nodes"] = _resp(200, json_body=NODES_BODY)
        await FigmaClient().fetch_design(NODE_URL)
        sibling = NODE_URL.replace("&m=dev&focus-id=4023-3194", "&t=abc-1")
        result = await FigmaClient().fetch_design(sibling)
        assert len(calls) == 1 and result.source == "cache"

    @pytest.mark.asyncio
    async def test_a_different_frame_is_a_different_entry(self, figma):
        script, calls, _ = figma
        script["/nodes"] = _resp(200, json_body=NODES_BODY)
        await FigmaClient().fetch_design(NODE_URL)
        await FigmaClient().fetch_design(NODE_URL.replace("4023-1549", "9-9"))
        assert len(calls) == 2

    @pytest.mark.asyncio
    async def test_ticket_and_parent_fetching_at_once_share_one_request(self, figma):
        import asyncio
        script, calls, _ = figma
        script["/nodes"] = _resp(200, json_body=NODES_BODY)
        a, b = await asyncio.gather(FigmaClient().fetch_design(NODE_URL),
                                    FigmaClient().fetch_design(NODE_URL))
        assert len(calls) == 1
        assert a.context and b.context

    @pytest.mark.asyncio
    async def test_past_the_ttl_an_unchanged_version_costs_only_a_meta_call(self, figma, monkeypatch):
        script, calls, db = figma
        script["/nodes"] = _resp(200, json_body=NODES_BODY)
        await FigmaClient().fetch_design(NODE_URL)
        old = datetime.now(timezone.utc) - timedelta(days=8)
        await db[figma_design_cache.COLLECTION].update_many({}, {"$set": {"fetched_at": old}})
        script["/meta"] = _resp(200, json_body={"file": {"version": "111"}})
        result = await FigmaClient().fetch_design(NODE_URL)
        assert [c[0].rsplit("/", 1)[-1] for c in calls] == ["nodes", "meta"]
        assert result.source == "cache"
        doc = await db[figma_design_cache.COLLECTION].find_one({})
        assert doc["fetched_at"] > old  # TTL restarted

    @pytest.mark.asyncio
    async def test_past_the_ttl_a_new_version_is_read_again(self, figma):
        script, calls, db = figma
        script["/nodes"] = _resp(200, json_body=NODES_BODY)
        await FigmaClient().fetch_design(NODE_URL)
        old = datetime.now(timezone.utc) - timedelta(days=8)
        await db[figma_design_cache.COLLECTION].update_many({}, {"$set": {"fetched_at": old}})
        script["/meta"] = _resp(200, json_body={"file": {"version": "222"}})
        result = await FigmaClient().fetch_design(NODE_URL)
        assert [c[0].rsplit("/", 1)[-1] for c in calls] == ["nodes", "meta", "nodes"]
        assert result.source == "live"

    @pytest.mark.asyncio
    async def test_a_cache_outage_costs_a_read_not_the_design(self, figma, monkeypatch):
        script, calls, _ = figma
        script["/nodes"] = _resp(200, json_body=NODES_BODY)

        def _down():
            raise RuntimeError("mongo down")
        monkeypatch.setattr(figma_design_cache, "get_db", _down)
        result = await FigmaClient().fetch_design(NODE_URL)
        assert result.context is not None and len(calls) == 1


# 3 + 4. Errors are never cached; a 429 stops the next request -----------------

class TestAFailureIsNeverNoDesign:
    @pytest.mark.asyncio
    async def test_a_429_is_a_reason_and_is_not_cached(self, figma):
        script, calls, db = figma
        script["/nodes"] = _resp(429, headers={"retry-after": "372304"})
        result = await FigmaClient().fetch_design(NODE_URL)
        assert result.context is None and result.reason == "rate_limited"
        assert await db[figma_design_cache.COLLECTION].count_documents({}) == 0

    @pytest.mark.asyncio
    async def test_after_a_429_no_request_is_made_until_retry_after(self, figma):
        script, calls, _ = figma
        script["/nodes"] = _resp(429, headers={"retry-after": "372304"})
        await FigmaClient().fetch_design(NODE_URL)
        other = "https://www.figma.com/design/OtherKey99/x?node-id=1-2"
        result = await FigmaClient().fetch_design(other)
        assert len(calls) == 1
        assert result.reason == "rate_limited"

    @pytest.mark.asyncio
    async def test_the_block_survives_a_change_of_probe_file(self, figma, monkeypatch):
        # 2026-12-11: unsetting FIGMA_HEALTHCHECK_FILE_KEY changed the probe
        # fingerprint and voided a still-running 4.3-day block.
        script, calls, _ = figma
        script["/nodes"] = _resp(429, headers={"retry-after": "372304"})
        await FigmaClient().fetch_design(NODE_URL)
        monkeypatch.setattr(fc.settings, "figma_healthcheck_file_key", "SOMEKEY", raising=False)
        result = await FigmaClient().fetch_design(NODE_URL.replace("4023-1549", "7-7"))
        assert len(calls) == 1 and result.reason == "rate_limited"

    @pytest.mark.asyncio
    async def test_a_new_token_is_not_blocked_by_the_old_ones_limit(self, figma, monkeypatch):
        script, calls, _ = figma
        script["/nodes"] = _resp(429, headers={"retry-after": "372304"})
        await FigmaClient().fetch_design(NODE_URL)
        monkeypatch.setattr(fc.settings, "figma_token", "new-token", raising=False)
        script["/nodes"] = _resp(200, json_body=NODES_BODY)
        result = await FigmaClient().fetch_design(NODE_URL)
        assert len(calls) == 2 and result.context is not None

    @pytest.mark.asyncio
    async def test_a_design_fetch_429_shows_on_the_health_check_without_probing(self, figma):
        script, calls, _ = figma
        script["/nodes"] = _resp(429, headers={"retry-after": "372304"})
        await FigmaClient().fetch_design(NODE_URL)
        status = await TokenHealthService().validate_figma_token()
        assert len(calls) == 1  # the health check read the shared verdict
        assert status.error_type == TokenErrorType.RATE_LIMITED
        assert not status.is_valid
        assert "4.3 days" in status.error_message

    @pytest.mark.asyncio
    async def test_a_404_is_no_access_and_is_not_cached(self, figma):
        script, calls, db = figma
        script["/nodes"] = _resp(404, json_body={"status": 404, "err": "Not found"})
        result = await FigmaClient().fetch_design(NODE_URL)
        assert result.reason == "no_access"
        assert await db[figma_design_cache.COLLECTION].count_documents({}) == 0
        await FigmaClient().fetch_design(NODE_URL)
        assert len(calls) == 2  # a miss is retried next time, not remembered

    @pytest.mark.asyncio
    async def test_no_token_is_a_reason_and_no_request(self, figma, monkeypatch):
        _, calls, _ = figma
        monkeypatch.setattr(fc.settings, "figma_token", None, raising=False)
        result = await FigmaClient(token="").fetch_design(NODE_URL)
        assert result.reason == "no_token" and calls == []

    @pytest.mark.asyncio
    async def test_an_expired_token_is_auth_failed_and_still_raises_for_old_callers(self, figma):
        script, _, _ = figma
        script["/nodes"] = _resp(403, json_body={"status": 403, "err": "Token expired"})
        result = await FigmaClient().fetch_design(NODE_URL)
        assert result.reason == "auth_failed"
        with pytest.raises(fc.FigmaAuthError):
            await FigmaClient().fetch_file_context(NODE_URL)

    @pytest.mark.asyncio
    async def test_a_failed_refresh_serves_the_older_copy_labelled_stale(self, figma):
        script, calls, db = figma
        script["/nodes"] = _resp(200, json_body=NODES_BODY)
        await FigmaClient().fetch_design(NODE_URL)
        old = datetime.now(timezone.utc) - timedelta(days=8)
        await db[figma_design_cache.COLLECTION].update_many({}, {"$set": {"fetched_at": old}})
        script["/meta"] = _resp(200, json_body={"file": {"version": "222"}})
        script["/nodes"] = _resp(429, headers={"retry-after": "600"})
        result = await FigmaClient().fetch_design(NODE_URL)
        assert result.context is not None
        assert result.source == "stale_cache" and result.stale_reason == "rate_limited"


# 5. Health probe spends no Tier 1 read --------------------------------------

class TestTheProbeIsFree:
    @pytest.mark.asyncio
    async def test_the_default_probe_asks_meta_of_a_file_that_cannot_exist(self, figma):
        script, calls, _ = figma
        script["/meta"] = _resp(404, json_body={"status": 404, "err": "Not found"})
        status = await TokenHealthService().validate_figma_token()
        assert len(calls) == 1
        assert calls[0][0] == "https://api.figma.com/v1/files/000000000000000000000000/meta"
        assert status.is_valid and status.details["quota_checked"] is False

    @pytest.mark.asyncio
    async def test_a_429_on_the_free_probe_still_reports(self, figma):
        script, _, _ = figma
        script["/meta"] = _resp(429, headers={"retry-after": "372304"})
        status = await TokenHealthService().validate_figma_token()
        assert status.error_type == TokenErrorType.RATE_LIMITED
        assert not status.is_valid

    @pytest.mark.asyncio
    async def test_a_real_key_warns_that_it_spends_quota(self, figma, monkeypatch, caplog):
        script, calls, _ = figma
        monkeypatch.setattr(fc.settings, "figma_healthcheck_file_key", "REALKEY", raising=False)
        script["/files/REALKEY?depth=1"] = _resp(200, json_body={"name": "x"})
        with caplog.at_level("WARNING"):
            await TokenHealthService().validate_figma_token()
        assert "spends the Tier 1 file-read budget" in caplog.text


# 6. linked vs included vs why -----------------------------------------------

def _req(**kw):
    return GenerateTestPlanRequest(ticket_key="SK-1", summary="s", issue_type="Story", **kw)


class TestTheRunSaysWhatHappenedToTheDesign:
    def test_no_link_is_all_false(self):
        assert derive_figma_flags(_req(description="no designs here")) == {
            "had_figma": False, "figma_linked": False, "figma_missing_reason": None}

    def test_own_context_included(self):
        flags = derive_figma_flags(_req(
            development_info={"figma_context": {"file_name": "x"}},
            figma_status={"linked": True, "included": True, "reason": None}))
        assert flags == {"had_figma": True, "figma_linked": True, "figma_missing_reason": None}

    def test_parent_context_counts_as_included(self):
        # had_figma used to read only development_info, so a parent's design
        # that did reach the prompt still recorded False.
        flags = derive_figma_flags(_req(parent_info={"key": "SK-0", "figma_context": {"file_name": "x"}}))
        assert flags["had_figma"] is True

    @pytest.mark.parametrize("reason", ["rate_limited", "no_access", "no_token"])
    def test_a_linked_design_that_did_not_arrive_says_why(self, reason):
        flags = derive_figma_flags(_req(
            description=NODE_URL, figma_unavailable=True,
            figma_status={"linked": True, "included": False, "reason": reason}))
        assert flags == {"had_figma": False, "figma_linked": True, "figma_missing_reason": reason}

    def test_a_browser_payload_without_status_is_unknown_not_none(self):
        flags = derive_figma_flags(_req(description=NODE_URL, figma_unavailable=True))
        assert flags["figma_linked"] and flags["figma_missing_reason"] == "unknown"

    def test_a_link_only_in_testing_notes_is_not_fetched(self):
        flags = derive_figma_flags(_req(testing_context={"notes": FILE_URL}))
        assert flags["figma_missing_reason"] == "not_fetched"

    def test_the_old_figma_word_match_is_gone(self):
        # "figma" anywhere in the testing context used to set had_figma,
        # claiming a design reached the plan when nothing was read.
        flags = derive_figma_flags(_req(testing_context={"notes": "check figma later"}))
        assert flags["had_figma"] is False

    def test_context_flags_carry_all_three(self):
        flags = derive_context_flags(_req(description=NODE_URL, figma_unavailable=True,
                                          figma_status={"linked": True, "reason": "no_access"}))
        assert flags["figma_linked"] and flags["figma_missing_reason"] == "no_access"


class TestTheStatusSurvivesTheTrip:
    def test_prompt_payload_carries_figma_status(self):
        from src.app.services.plan_service import prompt_payload
        status = {"linked": True, "included": False, "reason": "rate_limited"}
        out = prompt_payload({"key": "SK-1", "summary": "s", "issue_type": "Bug",
                              "figma_status": status})
        assert out["figma_status"] == status
        assert _req(**{k: out[k] for k in ("figma_status",)}).figma_status == status

    @pytest.mark.asyncio
    async def test_start_run_stores_all_three(self, monkeypatch):
        from src.app.db import mongo
        from src.app.services import run_tracker
        db = AsyncMongoMockClient(tz_aware=True)["runs_test"]
        monkeypatch.setattr(run_tracker, "get_db", lambda: db, raising=False)
        monkeypatch.setattr(mongo, "get_db", lambda: db)
        flags = derive_context_flags(_req(
            description=NODE_URL, figma_unavailable=True,
            figma_status={"linked": True, "included": False, "reason": "rate_limited"}))
        ctx = await run_tracker.start_run(run_type=run_tracker.RunType.test_plan,
                                          ticket_keys=["SK-1"], model="m", llm_provider="p",
                                          **flags)
        assert ctx.run_id is not None, ctx.failure
        doc = await db.runs.find_one({})
        assert doc["had_figma"] is False
        assert doc["figma_linked"] is True
        assert doc["figma_missing_reason"] == "rate_limited"


class TestJiraClientRecordsTheReason:
    @pytest.mark.asyncio
    async def test_a_parent_design_failure_is_no_longer_swallowed(self, monkeypatch):
        from src.app import jira_client as jc
        monkeypatch.setattr(jc.settings, "figma_token", "t", raising=False)

        async def _fetch(self, url):
            return fc.FigmaFetch(None, "rate_limited")
        monkeypatch.setattr(fc.FigmaClient, "fetch_design", _fetch)
        client = jc.JiraClient.__new__(jc.JiraClient)
        ctx, status = await client._read_figma(f"see {NODE_URL}", "parent")
        assert ctx is None
        assert status == {"linked": True, "included": False, "reason": "rate_limited",
                          "source": None, "where": "parent"}

    @pytest.mark.asyncio
    async def test_no_token_is_recorded_not_silent(self, monkeypatch):
        from src.app import jira_client as jc
        monkeypatch.setattr(jc.settings, "figma_token", None, raising=False)
        client = jc.JiraClient.__new__(jc.JiraClient)
        ctx, status = await client._read_figma(f"see {NODE_URL}", "ticket")
        assert status["reason"] == "no_token" and status["linked"] is True

    @pytest.mark.asyncio
    async def test_no_link_is_no_status(self):
        from src.app import jira_client as jc
        client = jc.JiraClient.__new__(jc.JiraClient)
        assert await client._read_figma("plain text", "ticket") == (None, None)
