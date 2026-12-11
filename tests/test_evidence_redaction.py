"""Evidence files never hold a credential.

The same vectors drive the Python redactor (the testplan-uat MCP's http and
results evidence) and its JavaScript twin (the qa-runner web recorder), so the
two cannot drift apart.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import httpx
import pytest

from src.uat_mcp import server as uat_mcp
from src.uat_mcp.redact import redact

ROOT = Path(__file__).resolve().parents[1]
CASES = json.loads((ROOT / "tests/fixtures/evidence_redaction_cases.json").read_text())
REDACT_CJS = ROOT / "agents/qa-runner/scripts/redact.cjs"


@pytest.mark.parametrize("case", CASES["text"], ids=lambda c: c["name"])
def test_python_redacts_text(case):
    assert redact(case["in"]) == case["out"]


@pytest.mark.parametrize("case", CASES["objects"], ids=lambda c: c["name"])
def test_python_redacts_objects(case):
    assert redact(case["in"]) == case["out"]


def test_redaction_is_idempotent():
    for case in CASES["text"] + CASES["objects"]:
        assert redact(case["out"]) == case["out"], case["name"]


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_javascript_twin_matches_every_vector():
    script = (
        "const { redact } = require(process.argv[1]);"
        "const cases = JSON.parse(require('fs').readFileSync(0, 'utf8'));"
        "const all = [...cases.text, ...cases.objects];"
        "const bad = all.filter((c) => JSON.stringify(redact(c.in)) !== JSON.stringify(c.out)"
        "  || JSON.stringify(redact(c.out)) !== JSON.stringify(c.out))"
        "  .map((c) => ({ name: c.name, got: redact(c.in) }));"
        "process.stdout.write(JSON.stringify(bad));"
    )
    r = subprocess.run(["node", "-e", script, str(REDACT_CJS)], input=json.dumps(CASES),
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout) == []


@pytest.mark.asyncio
async def test_http_request_writes_redacted_evidence(tmp_path, monkeypatch):
    signed = "https://s3.example.test/f.pdf?X-Amz-Credential=AKIAEX%2Fx&X-Amz-Signature=feedface99"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": signed, "x-amz-request-id": "REQ1"},
                              text='{"token": "Bearer abcdefghijklmnop0123456789"}')

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    env = {"hosts": {"api.example.test"}, "methods": set(), "evidence": str(tmp_path)}
    out = await uat_mcp._http(env, {"url": "https://api.example.test/doc?_sspToken=abc123secret",
                                    "headers": {"Authorization": "Bearer abcdefghijklmnop0123456789"},
                                    "label": "download"})
    written = Path(out["ref"]).read_text()
    for secret in ("feedface99", "AKIAEX", "abc123secret", "abcdefghijklmnop0123456789"):  # gitleaks:allow (synthetic)
        assert secret not in written
    record = json.loads(written)
    assert record["request"]["url"] == "https://api.example.test/doc?_sspToken=REDACTED"
    assert record["response"]["headers"]["x-amz-request-id"] == "REQ1"  # evidence stays


def test_results_spool_is_redacted(tmp_path):
    uat_mcp._append(str(tmp_path), {"type": "result", "payload": {
        "evidence": [{"kind": "http", "text": "GET ?X-Amz-Signature=cafebabe77 with KEY20261211SECRETSECRET"}]}})
    spooled = uat_mcp.spool_path(str(tmp_path)).read_text()
    assert "cafebabe77" not in spooled and "KEY20261211SECRETSECRET" not in spooled
    assert "X-Amz-Signature=REDACTED" in spooled
