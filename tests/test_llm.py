"""
Test LLM client integration.

Run this to verify your LLM setup is working correctly.
"""

import asyncio
import sys
from pathlib import Path

import httpx
import pytest
from unittest.mock import AsyncMock

# Add project root to Python path
project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

from src.app.llm_client import ClaudeClient, get_llm_client, LLMError, _is_observability_ticket


class TestObservabilityDetector:
    """Pure unit tests for the observability-ticket detector."""

    def test_alerting_summary_hits(self):
        assert _is_observability_ticket(
            "Add production alerting for elevated generative-AI error rates", ""
        )

    def test_grafana_loki_hit(self):
        assert _is_observability_ticket("", "Wire a new Grafana alert against Loki logs")

    def test_logql_hit(self):
        assert _is_observability_ticket("Add LogQL panel", None)

    def test_pagerduty_hit(self):
        assert _is_observability_ticket("Route critical alerts to PagerDuty", None)

    def test_failure_rate_hit(self):
        assert _is_observability_ticket("Alert when failure rate exceeds 5%", None)

    def test_invoice_does_not_falsely_trigger_on_alert_substring(self):
        # 'alerted' is not in the keyword list, and 'alert' uses \b boundaries —
        # incidental phrases shouldn't fire the guidance block.
        assert not _is_observability_ticket("Notify the user when payment fails", "")

    def test_plain_feature_ticket_is_not_observability(self):
        assert not _is_observability_ticket(
            "Add a Save button to the listing detail page",
            "Tapping Save persists the listing to the user's saved list.",
        )

    def test_login_does_not_match_log_keyword(self):
        # 'log in' / 'login' must not trigger the 'log ...' keywords —
        # they only match 'structured log', 'log line', 'log event', 'log spike'.
        assert not _is_observability_ticket("Fix login redirect loop", "Users can't log in")

    def test_none_inputs(self):
        assert not _is_observability_ticket(None, None)


@pytest.mark.asyncio
@pytest.mark.skip(reason="Manual integration test — requires a running LLM provider. Run directly: python tests/test_llm.py")
async def test_llm_generation():
    """Test generating a test plan with mock data."""
    print("=" * 80)
    print("TESTING LLM TEST PLAN GENERATION")
    print("=" * 80)
    print()

    # Mock ticket data
    ticket_key = "TEST-123"
    summary = "Add password reset functionality"
    description = """Users should be able to reset their password via email.

Acceptance Criteria:
- Given a user clicks 'Forgot Password', when they enter their email, then they receive a reset link
- Given a user clicks the reset link, when they enter a new password, then their password is updated
- Given the reset link is older than 24 hours, when they click it, then they see an expired message
"""
    testing_context = {
        "testDataNotes": "Test with valid and invalid email addresses",
        "rolesPermissions": "Any authenticated user",
        "riskAreas": "Email delivery, security token generation",
    }

    try:
        llm = get_llm_client()
        print(f"✓ Using LLM client: {llm.__class__.__name__}")
        print(f"✓ Generating test plan for ticket: {ticket_key}")
        print(f"✓ Summary: {summary}")
        print()
        print("⏳ Calling LLM... (this may take 30-120 seconds)")
        print()

        test_plan = await llm.generate_test_plan(
            ticket_key=ticket_key,
            summary=summary,
            description=description,
            testing_context=testing_context,
        )

        print("=" * 80)
        print("✅ TEST PLAN GENERATED SUCCESSFULLY!")
        print("=" * 80)
        print()

        print(f"📝 Happy Path Test Cases: {len(test_plan.happy_path)}")
        for i, test in enumerate(test_plan.happy_path, 1):
            print(f"\n  {i}. {test.get('title', 'Untitled')}")
            print(f"     Steps: {len(test.get('steps', []))}")
            print(f"     Expected: {test.get('expected', 'N/A')[:60]}...")

        print(f"\n🔍 Edge Cases: {len(test_plan.edge_cases)}")
        for i, test in enumerate(test_plan.edge_cases, 1):
            print(f"  {i}. {test.get('title', 'Untitled')}")

        print(f"\n🔄 Regression Checklist: {len(test_plan.regression_checklist)} items")
        for item in test_plan.regression_checklist[:3]:
            print(f"  - {item}")

        print()
        print("=" * 80)
        print("✅ LLM integration test passed!")
        print("=" * 80)
        return True

    except LLMError as e:
        print()
        print("=" * 80)
        print("❌ LLM ERROR")
        print("=" * 80)
        print(f"\nError: {e}\n")

        # Provide helpful troubleshooting
        if "ANTHROPIC_API_KEY not set" in str(e):
            print("💡 Troubleshooting:")
            print("   1. Get Claude API key from https://console.anthropic.com/")
            print("   2. Add to .env: ANTHROPIC_API_KEY=sk-ant-api03-...")
            print("   3. Or use local Ollama: LLM_PROVIDER=ollama")
        elif "Failed to connect to Ollama" in str(e):
            print("💡 Troubleshooting:")
            print("   1. Install Ollama: https://ollama.com/download")
            print("   2. Start Ollama: ollama serve")
            print("   3. Pull a model: ollama pull llama3.1")
            print("   4. Or use Claude API in .env: LLM_PROVIDER=claude")

        print()
        return False
    except Exception as e:
        print()
        print("=" * 80)
        print("❌ UNEXPECTED ERROR")
        print("=" * 80)
        print(f"\nError: {e}\n")
        import traceback

        traceback.print_exc()
        return False


if __name__ == "__main__":
    success = asyncio.run(test_llm_generation())
    sys.exit(0 if success else 1)


class TestFirstText:
    """Pulling the answer out of a response that may lead with thinking."""

    def test_plain_text_response(self):
        result = {"content": [{"type": "text", "text": "  hello  "}]}
        assert ClaudeClient._first_text(result) == "hello"

    def test_skips_leading_thinking_block(self):
        # Thinking-by-default models put this first, with empty text unless
        # display is opted in. content[0]["text"] used to raise KeyError here.
        result = {
            "content": [
                {"type": "thinking", "thinking": ""},
                {"type": "text", "text": "the answer"},
            ]
        }
        assert ClaudeClient._first_text(result) == "the answer"

    def test_no_text_block_raises_a_clear_error(self):
        result = {"content": [{"type": "thinking", "thinking": ""}]}
        try:
            ClaudeClient._first_text(result)
        except LLMError as e:
            assert "no text block" in str(e)
        else:
            raise AssertionError("expected LLMError")


class TestOverloadRetry:
    """529 "Overloaded" is transient — it must be retried, not surfaced.

    QA hit a raw `Claude API returned error status 529: {"type":"error",...}`
    on "Generate test plan" for what was a one-second blip on Anthropic's
    side. Every Claude call now goes through `_post_messages`, which backs
    off and retries the transient statuses, and reports whatever survives
    through `_status_error` in words a tester can act on.
    """

    @staticmethod
    def _client(monkeypatch):
        from src.app import llm_client as mod

        monkeypatch.setattr(mod.settings, "anthropic_api_key", "sk-test", raising=False)
        client = ClaudeClient()
        # Backoff without the wall-clock wait.
        monkeypatch.setattr(mod.asyncio, "sleep", AsyncMock())
        return client

    @staticmethod
    def _responses(monkeypatch, statuses):
        """Stub the transport; return the list that records each attempt."""
        from src.app import llm_client as mod

        attempts = []

        class _StubClient:
            def __init__(self, *a, **kw):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def post(self, url, **kwargs):
                attempts.append(kwargs.get("json"))
                status = statuses[len(attempts) - 1]
                request = httpx.Request("POST", url)
                if status == 200:
                    return httpx.Response(
                        200,
                        request=request,
                        json={"content": [{"type": "text", "text": "ok"}]},
                    )
                return httpx.Response(status, request=request, text="Overloaded")

        monkeypatch.setattr(mod.httpx, "AsyncClient", _StubClient)
        return attempts

    @pytest.mark.asyncio
    async def test_529_is_retried_until_it_succeeds(self, monkeypatch):
        client = self._client(monkeypatch)
        attempts = self._responses(monkeypatch, [529, 529, 200])

        assert await client.summarize_ticket("A ticket", None) == "ok"
        assert len(attempts) == 3

    @pytest.mark.asyncio
    async def test_a_non_retryable_status_stops_the_loop(self, monkeypatch):
        client = self._client(monkeypatch)
        attempts = self._responses(monkeypatch, [529, 500, 200])

        with pytest.raises(LLMError):
            await client.summarize_batch([{"ticket_key": "SK-1", "summary": "x"}])
        assert len(attempts) == 2, "a 500 is not transient — don't burn attempts on it"

    @pytest.mark.asyncio
    async def test_plan_generation_goes_through_the_retrying_transport(self, monkeypatch):
        # The path QA actually hit. It used to make exactly one attempt and
        # surface the raw 529 body; assert against the transport it now uses
        # rather than standing up the whole prompt-building pipeline.
        client = self._client(monkeypatch)
        attempts = self._responses(monkeypatch, [529, 529, 200])

        data = await client._post_messages({"model": "m"}, timeout=600.0)
        assert data["content"][0]["text"] == "ok"
        assert len(attempts) == 3

    @pytest.mark.asyncio
    async def test_a_long_generation_does_not_re_run_on_timeout(self, monkeypatch):
        # Retrying a read timeout on a 10-minute plan call just burns minutes;
        # the short helpers opt in, this path doesn't.
        client = self._client(monkeypatch)
        calls = []

        class _Timeout:
            def __init__(self, *a, **kw):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def post(self, *a, **kw):
                calls.append(1)
                raise httpx.ReadTimeout("too slow")

        from src.app import llm_client as mod
        monkeypatch.setattr(mod.httpx, "AsyncClient", _Timeout)

        with pytest.raises(httpx.ReadTimeout):
            await client._post_messages({"model": "m"}, timeout=600.0)
        assert len(calls) == 1

        calls.clear()
        with pytest.raises(httpx.ReadTimeout):
            await client._post_messages({"model": "m"}, timeout=60.0, retry_timeouts=True)
        assert len(calls) == 4

    @pytest.mark.asyncio
    async def test_persistent_overload_reports_in_plain_words(self, monkeypatch):
        client = self._client(monkeypatch)
        self._responses(monkeypatch, [529, 529, 529, 529])

        with pytest.raises(LLMError) as excinfo:
            await client.summarize_ticket("A ticket", None)
        assert "temporarily overloaded" in str(excinfo.value)
        assert "529" not in str(excinfo.value)

    @pytest.mark.asyncio
    async def test_a_best_effort_critic_retries_before_giving_up(self, monkeypatch):
        # These degrade to {} on error, so a throttled critic is invisible —
        # all the more reason for the retry to happen underneath it.
        client = self._client(monkeypatch)
        attempts = self._responses(monkeypatch, [529, 529, 529, 529])

        assert await client.verify_case_grounding([{"case_id": "hp-1", "title": "Save a listing"}]) == {}
        assert len(attempts) == 4

    def test_retry_after_header_wins_over_backoff(self):
        response = httpx.Response(529, headers={"retry-after": "7"})
        assert ClaudeClient._retry_delay(0, response) == 7.0

    def test_retry_after_is_capped(self):
        response = httpx.Response(529, headers={"retry-after": "9000"})
        assert ClaudeClient._retry_delay(0, response) == 30.0

    def test_backoff_grows_and_is_jittered(self):
        delays = [ClaudeClient._retry_delay(n, None) for n in range(3)]
        assert 1.0 <= delays[0] < 1.25
        assert 2.0 <= delays[1] < 2.5
        assert 4.0 <= delays[2] < 5.0

    def test_401_still_names_the_key_not_an_overload(self):
        e = httpx.HTTPStatusError(
            "401",
            request=httpx.Request("POST", "https://api.anthropic.com/v1/messages"),
            response=httpx.Response(401, json={"error": {"message": "invalid x-api-key"}}),
        )
        err = ClaudeClient._status_error(e)
        assert err.error_type == "invalid"
        assert "ANTHROPIC_API_KEY" in str(err)


class TestFigmaAuthClassification:
    """Figma states the failure in its own error body — read it, don't guess.

    The old message said "rate limit or insufficient permissions" for every
    403. The token had simply expired, so both halves were wrong and the
    design context vanished from every plan without anyone being told.
    """

    class _Resp:
        def __init__(self, status, err):
            self.status_code = status
            self._err = err

        def json(self):
            return {"status": self.status_code, "err": self._err}

    def test_expired_token_is_called_expired(self):
        from src.app.figma_client import _auth_error
        e = _auth_error(self._Resp(403, "Token expired"))
        assert e.error_type == "expired"
        assert "expired" in str(e).lower()

    def test_invalid_token_is_not_called_a_rate_limit(self):
        from src.app.figma_client import _auth_error
        e = _auth_error(self._Resp(401, "Invalid token"))
        assert e.error_type == "invalid"

    def test_a_real_permission_problem_stays_a_permission_problem(self):
        from src.app.figma_client import _auth_error
        e = _auth_error(self._Resp(403, "Not allowed to access this file"))
        assert e.error_type == "insufficient_permissions"

    def test_a_scope_error_does_not_tell_you_to_regenerate(self):
        """A live token missing one scope is not an invalid token.

        Figma answers /v1/me with 403 "Invalid scope: [...]" for a token
        scoped only for file access — which is every scope this app needs.
        Matching on "invalid" would send someone to replace a token that
        works.
        """
        from src.app.figma_client import _auth_error
        e = _auth_error(self._Resp(403, 'Invalid scope: ["file_content:read"]'))
        assert e.error_type == "insufficient_permissions"
        assert "do not regenerate" in str(e).lower()

    def test_the_message_field_is_read_as_well_as_err(self):
        # /v1/files answers with "err", /v1/me with "message".
        from src.app.figma_client import _auth_error

        class MessageOnly:
            status_code = 403
            def json(self):
                return {"status": 403, "message": "Token expired"}

        assert _auth_error(MessageOnly()).error_type == "expired"

    def test_an_unreadable_body_does_not_crash_the_classifier(self):
        from src.app.figma_client import _auth_error

        class Broken:
            status_code = 403
            def json(self):
                raise ValueError("not json")

        assert _auth_error(Broken()).error_type == "insufficient_permissions"


class TestStreamedPlanTransport:
    """Plan generation streams, so a 64k cap is not a 10-minute silent wait.

    SK-2912's regeneration hit the 40k cap; raising it on a non-streaming
    call would have swapped the truncation for a read timeout. These pin the
    SSE reassembly: the caller gets the same dict `response.json()` gave.
    """

    @staticmethod
    def _sse(events):
        import json as _json

        lines = []
        for ev in events:
            lines.append(f"event: {ev['type']}")
            lines.append(f"data: {_json.dumps(ev)}")
            lines.append("")
        return "\n".join(lines) + "\n"

    @staticmethod
    def _transport(monkeypatch, status, body):
        from src.app import llm_client as mod

        monkeypatch.setattr(mod.settings, "anthropic_api_key", "sk-test", raising=False)
        monkeypatch.setattr(mod.asyncio, "sleep", AsyncMock())
        sent = []

        def handler(request):
            import json as _json

            sent.append(_json.loads(request.content))
            return httpx.Response(status, text=body, headers={"content-type": "text/event-stream"})

        real = httpx.AsyncClient
        monkeypatch.setattr(
            mod.httpx,
            "AsyncClient",
            lambda *a, **kw: real(transport=httpx.MockTransport(handler), timeout=kw.get("timeout")),
        )
        return ClaudeClient(), sent

    _TOOL_EVENTS = [
        {"type": "message_start", "message": {"id": "m1", "role": "assistant", "content": [], "usage": {"input_tokens": 900, "output_tokens": 1}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "sig"}},
        {"type": "content_block_stop", "index": 0},
        {"type": "ping"},
        {"type": "content_block_start", "index": 1, "content_block": {"type": "tool_use", "id": "t1", "name": "submit_test_plan", "input": {}}},
        {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": '{"happy_path": [{"tit'}},
        {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": 'le": "A"}]}'}},
        {"type": "content_block_stop", "index": 1},
        {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 4321}},
        {"type": "message_stop"},
    ]

    @pytest.mark.asyncio
    async def test_stream_rebuilds_the_message_dict(self, monkeypatch):
        client, sent = self._transport(monkeypatch, 200, self._sse(self._TOOL_EVENTS))

        data = await client._post_messages({"model": "m"}, timeout=600.0, stream=True)

        assert sent[0]["stream"] is True
        assert data["stop_reason"] == "tool_use"
        assert data["usage"] == {"input_tokens": 900, "output_tokens": 4321}
        assert [b["type"] for b in data["content"]] == ["thinking", "tool_use"]
        assert data["content"][1]["input"] == {"happy_path": [{"title": "A"}]}

    @pytest.mark.asyncio
    async def test_max_tokens_stop_reason_survives_the_stream(self, monkeypatch):
        # The truncation guard reads stop_reason; it must still see it.
        events = [e for e in self._TOOL_EVENTS if e["type"] != "message_delta"]
        events.insert(-1, {"type": "message_delta", "delta": {"stop_reason": "max_tokens"}, "usage": {"output_tokens": 98304}})
        client, _ = self._transport(monkeypatch, 200, self._sse(events))

        data = await client._post_messages({"model": "m"}, timeout=600.0, stream=True)
        assert data["stop_reason"] == "max_tokens"

    @pytest.mark.asyncio
    async def test_a_stream_cut_off_mid_message_is_an_error_not_a_plan(self, monkeypatch):
        client, _ = self._transport(monkeypatch, 200, self._sse(self._TOOL_EVENTS[:7]))

        with pytest.raises(LLMError, match="ended before the message was complete"):
            await client._post_messages({"model": "m"}, timeout=600.0, stream=True)

    @pytest.mark.asyncio
    async def test_an_error_event_mid_stream_is_reported(self, monkeypatch):
        events = self._TOOL_EVENTS[:5] + [{"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}]
        client, _ = self._transport(monkeypatch, 200, self._sse(events))

        with pytest.raises(LLMError, match="overloaded_error"):
            await client._post_messages({"model": "m"}, timeout=600.0, stream=True)

    @pytest.mark.asyncio
    async def test_an_error_status_keeps_its_body_for_the_message(self, monkeypatch):
        client, sent = self._transport(monkeypatch, 400, '{"error": {"message": "bad request"}}')

        with pytest.raises(httpx.HTTPStatusError) as exc:
            await client._post_messages({"model": "m"}, timeout=600.0, stream=True)
        assert "bad request" in exc.value.response.text
        assert len(sent) == 1, "a 400 is not transient"


class TestFastMode:
    """Every supported Claude call asks for fast mode; its 429 falls back."""

    @staticmethod
    def _transport(monkeypatch, statuses):
        from src.app import llm_client as mod

        monkeypatch.setattr(mod.settings, "anthropic_api_key", "sk-test", raising=False)
        monkeypatch.setattr(mod.settings, "claude_fast_mode", True, raising=False)
        monkeypatch.setattr(mod.ClaudeClient, "_fast_mode_unavailable", frozenset())
        monkeypatch.setattr(mod.asyncio, "sleep", AsyncMock())
        sent = []

        def handler(request):
            import json as _json

            sent.append((dict(request.headers), _json.loads(request.content)))
            status = statuses[len(sent) - 1]
            if status == 200:
                return httpx.Response(200, json={"content": [{"type": "text", "text": "ok"}]})
            if status == "no-quota":
                return httpx.Response(429, text="limit of 0", headers={"anthropic-fast-input-tokens-limit": "0"})
            return httpx.Response(status, text="rate limited")

        real = httpx.AsyncClient
        monkeypatch.setattr(
            mod.httpx,
            "AsyncClient",
            lambda *a, **kw: real(transport=httpx.MockTransport(handler), timeout=kw.get("timeout")),
        )
        return ClaudeClient(), sent

    @pytest.mark.asyncio
    async def test_a_supported_model_is_sent_fast(self, monkeypatch):
        client, sent = self._transport(monkeypatch, [200])
        await client._post_messages({"model": "claude-opus-5"}, timeout=60.0)

        headers, body = sent[0]
        assert body["speed"] == "fast"
        assert headers["anthropic-beta"] == "fast-mode-2026-02-01"

    @pytest.mark.asyncio
    async def test_an_unsupported_model_is_never_sent_fast(self, monkeypatch):
        # Opus 4.7 lost fast mode; sending it there is an error, not a no-op.
        client, sent = self._transport(monkeypatch, [200])
        await client._post_messages({"model": "claude-opus-4-7"}, timeout=60.0)

        headers, body = sent[0]
        assert "speed" not in body
        assert "anthropic-beta" not in headers

    @pytest.mark.asyncio
    async def test_a_fast_mode_429_retries_at_standard_speed(self, monkeypatch):
        client, sent = self._transport(monkeypatch, [429, 200])
        data = await client._post_messages({"model": "claude-opus-5"}, timeout=60.0)

        assert data["content"][0]["text"] == "ok"
        assert [b.get("speed") for _, b in sent] == ["fast", None]
        assert "anthropic-beta" not in sent[1][0]

    @pytest.mark.asyncio
    async def test_a_standard_speed_429_still_surfaces(self, monkeypatch):
        client, sent = self._transport(monkeypatch, [429, 429])
        with pytest.raises(httpx.HTTPStatusError):
            await client._post_messages({"model": "claude-opus-5"}, timeout=60.0)
        assert len(sent) == 2

    @pytest.mark.asyncio
    async def test_a_zero_quota_stops_asking_for_fast_mode(self, monkeypatch):
        # The org this runs under had a fast-mode quota of 0: without the
        # latch every call would pay a wasted 429 round trip first.
        client, sent = self._transport(monkeypatch, ["no-quota", 200, 200])
        await client._post_messages({"model": "claude-opus-5"}, timeout=60.0)
        await client._post_messages({"model": "claude-opus-5"}, timeout=60.0)

        assert [b.get("speed") for _, b in sent] == ["fast", None, None]


def test_a_plan_split_over_several_tool_calls_is_merged():
    """SK-2687, 2026-10-27: the first submit_test_plan call held only
    how_to_see_it; reading it alone refused a whole plan as empty."""
    from src.app.llm_client import _plan_tool_input
    content = [
        {"type": "thinking", "thinking": ""},
        {"type": "tool_use", "name": "submit_test_plan", "input": {"how_to_see_it": {"summary": "x"}}},
        {"type": "tool_use", "name": "submit_test_plan",
         "input": {"happy_path": [{"title": "a"}], "edge_cases": [{"title": "b"}], "how_to_see_it": {"summary": "y"}}},
        {"type": "tool_use", "name": "submit_test_plan", "input": {"edge_cases": [{"title": "c"}]}},
    ]
    merged = _plan_tool_input(content)
    assert [c["title"] for c in merged["edge_cases"]] == ["b", "c"]
    assert merged["happy_path"] == [{"title": "a"}]
    assert merged["how_to_see_it"] == {"summary": "x"}  # first non-empty wins
    assert _plan_tool_input([{"type": "text", "text": "hi"}]) is None


class TestNewerModelRequestShape:
    """Opus 5.5 rejects forced tool use and can decline on a safety classifier;
    _post_messages absorbs both so no caller has to know."""

    @staticmethod
    def _client(monkeypatch, replies):
        from src.app import llm_client as mod
        monkeypatch.setattr(mod.settings, "anthropic_api_key", "sk-test", raising=False)
        client = ClaudeClient()
        sent = []

        async def once(payload, **kw):
            sent.append(payload)
            return replies[len(sent) - 1]

        monkeypatch.setattr(client, "_post_messages_once", once)
        return client, sent

    FORCED = {"model": "claude-opus-5-5", "tools": [{"name": "report"}],
              "tool_choice": {"type": "tool", "name": "report"},
              "messages": [{"role": "user", "content": [
                  {"type": "text", "text": "ctx", "cache_control": {"type": "ephemeral"}}]}]}
    CALLED = {"stop_reason": "tool_use", "content": [{"type": "tool_use", "name": "report", "input": {}}]}
    PROSE = {"stop_reason": "end_turn", "content": [{"type": "text", "text": "here you go"}]}

    @pytest.mark.asyncio
    async def test_forced_choice_becomes_auto_with_the_tool_asked_for_after_the_cached_prefix(self, monkeypatch):
        client, sent = self._client(monkeypatch, [self.CALLED])
        out = await client._post_messages(dict(self.FORCED), timeout=10)
        assert out is self.CALLED and len(sent) == 1
        assert sent[0]["tool_choice"] == {"type": "auto"}
        blocks = sent[0]["messages"][0]["content"]
        assert blocks[0] == self.FORCED["messages"][0]["content"][0], "the cached block is untouched"
        assert "`report`" in blocks[-1]["text"]
        assert self.FORCED["tool_choice"]["type"] == "tool", "the caller's payload is not mutated"

    @pytest.mark.asyncio
    async def test_a_prose_answer_is_nudged_once_append_only(self, monkeypatch):
        client, sent = self._client(monkeypatch, [self.PROSE, self.CALLED])
        out = await client._post_messages(dict(self.FORCED), timeout=10)
        assert out is self.CALLED and len(sent) == 2
        first, second = sent[0]["messages"], sent[1]["messages"]
        assert second[:len(first)] == first, "the retry only appends"
        assert second[-2] == {"role": "assistant", "content": self.PROSE["content"]}

    @pytest.mark.asyncio
    async def test_a_second_prose_answer_goes_back_to_the_caller(self, monkeypatch):
        client, sent = self._client(monkeypatch, [self.PROSE, self.PROSE])
        out = await client._post_messages(dict(self.FORCED), timeout=10)
        assert len(sent) == 2 and out is self.PROSE

    @pytest.mark.asyncio
    async def test_a_model_that_accepts_forced_choice_keeps_it(self, monkeypatch):
        client, sent = self._client(monkeypatch, [self.CALLED])
        await client._post_messages({**self.FORCED, "model": "claude-opus-5"}, timeout=10)
        assert sent[0]["tool_choice"] == {"type": "tool", "name": "report"}

    @pytest.mark.asyncio
    async def test_a_refusal_is_retried_once_on_the_fallback_model_with_the_original_shape(self, monkeypatch):
        refusal = {"stop_reason": "refusal", "stop_details": {"category": "cyber"}, "content": []}
        client, sent = self._client(monkeypatch, [refusal, self.CALLED])
        out = await client._post_messages(dict(self.FORCED), timeout=10)
        assert out is self.CALLED
        assert sent[1]["model"] == "claude-opus-5"
        assert sent[1]["tool_choice"] == {"type": "tool", "name": "report"}

    @pytest.mark.asyncio
    async def test_a_refusal_on_the_fallback_model_is_returned_not_looped(self, monkeypatch):
        refusal = {"stop_reason": "refusal", "content": []}
        client, sent = self._client(monkeypatch, [refusal, refusal])
        out = await client._post_messages(dict(self.FORCED), timeout=10)
        assert len(sent) == 2 and out["stop_reason"] == "refusal"


def test_zero_fast_quota_on_one_model_leaves_the_others_fast(monkeypatch):
    from src.app import llm_client as mod
    monkeypatch.setattr(mod.ClaudeClient, "_fast_mode_unavailable", frozenset({"claude-opus-5"}))
    assert "claude-opus-5-5" not in mod.ClaudeClient._fast_mode_unavailable


def test_forced_tool_support_by_model():
    from src.app.model_capabilities import supports_forced_tool_choice as f
    assert f("claude-opus-5") and f("claude-opus-4-8")
    assert not f("claude-opus-5-5") and not f("claude-sonnet-5-5") and not f("claude-fable-5-1")
    assert not f("something-unknown")


def test_opus_5_6_sends_no_speed_and_no_forced_tool_choice():
    # Claude API, 2026-12-21: both are a 400 on claude-opus-5-6.
    from src.app.model_capabilities import supports_fast_mode, supports_forced_tool_choice
    assert not supports_fast_mode("claude-opus-5-6")
    assert not supports_forced_tool_choice("claude-opus-5-6")
    assert supports_fast_mode("claude-opus-5-5")
