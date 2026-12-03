from unittest.mock import patch

import httpx
import pytest

from src.app.github_client import GitHubClient


@pytest.mark.asyncio
async def test_metadata_uses_only_the_pr_endpoint():
    requests = []
    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={"merged": True, "merged_at": "2026-10-15T00:00:00Z"})
    client = GitHubClient()
    client.token = "test-token"
    http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    with patch("src.app.github_client.httpx.AsyncClient", return_value=http):
        result = await client.fetch_pr_metadata("https://github.com/example/repo/pull/59")
    assert result["merged"] is True
    assert [r.url.path for r in requests] == ["/repos/example/repo/pulls/59"]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [403, 404, 429, 500])
async def test_failed_metadata_is_unknown(status):
    client = GitHubClient()
    client.token = "test-token"
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(status)))
    with patch("src.app.github_client.httpx.AsyncClient", return_value=http):
        assert await client.fetch_pr_metadata("https://github.com/example/repo/pull/59") is None
