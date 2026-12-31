"""n75 `testplan qa-cleanup`: dry-run by default, --apply only with the day's go.

Names come from what runners really left on integ (QA SK-3479 throwaway, a
Prime file "3288 QA SK-3288 outbox 1206", "QA3318 Maple Ave packet 1"). HTTP
goes through httpx.MockTransport; no test can reach a real host.
"""

from __future__ import annotations

import json
import stat
import time

import httpx
import pytest
from typer.testing import CliRunner

from src.app import qa_cleanup as qc
from src.app.config import settings
from src.cli.main import app

NOW = 1_800_000_000.0
OLD = "2026-12-20T10:00:00Z"   # days before both NOW (2027-01-15) and today
TOKEN = "cleanup-secret-bearer"


@pytest.fixture(autouse=True)
def _settings(monkeypatch, tmp_path):
    for k, v in {"qa_cleanup_name_patterns": [], "qa_cleanup_min_age_hours": 24, "qa_cleanup_mcp_url": "",
                 "qa_cleanup_mcp_token_file": "", "qa_cleanup_mcp_reads": [], "qa_cleanup_delete_routes": {},
                 "qa_cleanup_protected_ids": [], "qa_cleanup_state_file": str(tmp_path / "state.json"),
                 "qa_fixture_digisign_template_id": "", "qa_fixture_digisign_envelope_id": "",
                 "qa_fixture_digisign_mint_template_id": "", "qa_fixture_digisign_mint_envelope_id": ""}.items():
        monkeypatch.setattr(settings, k, v)


def _token(tmp_path, mode=0o600):
    p = tmp_path / "t.token"
    p.write_text(TOKEN)
    p.chmod(mode)
    return str(p)


@pytest.mark.parametrize("name,hit", [
    ("QA SK-3479 throwaway", True),
    ("QA SK-2083 throwaway", True),
    ("3288 QA SK-3288 outbox 1206", True),
    ("QA3318 Maple Ave packet 1", True),
    ("QA SK-3181 – File A", True),
    ("QA Team sync", False),
    ("QA 2024 planning", False),
    ("123 Main St seller file", False),
    ("qa sk-1 lower case", False),
    ("Re: QA SK-1 notes", False),
])
def test_default_patterns_match_runner_names_only(name, hit):
    assert any(p.search(name) for p in qc.patterns()) is hit


def test_normalise_reads_tool_answers_and_wrapped_dumps():
    forms = {"files": [{"fileId": 594795, "name": "QA SK-3181 – File A", "createdAt": OLD},
                       {"fileId": 1, "address": "no name"}]}
    recs = qc.normalise(forms, product="forms", source="x")
    assert [(r.product, r.kind, r.id, r.name) for r in recs] == [("forms", "file", "594795", "QA SK-3181 – File A")]
    wrapped = {"product": "digisign", "kind": "draft", "records": [{"envelopeId": "e1", "name": "QA SK-3479 throwaway"}]}
    assert qc.normalise(wrapped)[0].kind == "draft"


def test_classify_keeps_young_undated_and_protected_records(monkeypatch):
    monkeypatch.setattr(settings, "qa_fixture_digisign_template_id", "fixture-tpl")
    recs = [qc.Record("ds", "draft", "a", "QA SK-1 old", OLD),
            qc.Record("ds", "draft", "b", "QA SK-1 young", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW - 3600))),
            qc.Record("ds", "draft", "c", "QA SK-1 undated", None),
            qc.Record("ds", "template", "fixture-tpl", "QA SK-1 fixture", OLD),
            qc.Record("ds", "draft", "d", "Real envelope", OLD),
            qc.Record("ds", "draft", "a", "QA SK-1 old", OLD)]   # duplicate from a second source
    got = {m.id: m for m in qc.classify(recs, now=NOW)}
    assert set(got) == {"a", "b", "c", "fixture-tpl"}
    assert got["a"].eligible and not got["b"].eligible and not got["c"].eligible
    assert not got["fixture-tpl"].eligible and "protected" in got["fixture-tpl"].why
    assert "never deleted" in got["c"].why
    assert got["a"].delete_via.startswith("manual")


def test_mint_fixture_ids_are_protected_even_with_a_throwaway_name(monkeypatch):
    monkeypatch.setattr(settings, "qa_fixture_digisign_mint_template_id", "mint-tpl")
    monkeypatch.setattr(settings, "qa_fixture_digisign_mint_envelope_id", "mint-env")
    monkeypatch.setattr(settings, "qa_cleanup_delete_routes", {"ds:template": {"url": "https://x.example.com/{id}"},
                                                               "ds:draft": {"url": "https://x.example.com/{id}"}})
    assert {"mint-tpl", "mint-env"} <= qc.protected_ids()
    recs = [qc.Record("ds", "template", "mint-tpl", "QA SK-3479 throwaway", OLD),
            qc.Record("ds", "draft", "mint-env", "QA SK-3479 throwaway", OLD)]
    got = {m.id: m for m in qc.classify(recs, now=NOW)}
    assert not got["mint-tpl"].eligible and "protected" in got["mint-tpl"].why
    assert not got["mint-env"].eligible and "protected" in got["mint-env"].why


def test_go_token_covers_only_routed_eligible_records_and_the_day(monkeypatch):
    monkeypatch.setattr(settings, "qa_cleanup_delete_routes", {"ds:draft": {"url": "https://x.example.com/{id}"}})
    ms = qc.classify([qc.Record("ds", "draft", "a", "QA SK-1 a", OLD), qc.Record("forms", "file", "f", "QA SK-1 f", OLD)],
                     now=NOW)
    t1 = qc.go_token(ms, today="20261229")
    assert t1.startswith("go-cleanup-") and t1.endswith("-1r-20261229")
    assert qc.go_token(ms, today="20261230") != t1
    assert qc.go_token([m for m in ms if m.id == "f"], today="20261229") is None


# ----------------------------------------------------------------- apply -----

def _report(tmp_path, monkeypatch, *, sources_ok=True):
    monkeypatch.setattr(settings, "qa_cleanup_delete_routes", {
        "ds:draft": {"url": "https://ds-integ.example.com/api/envelopes/{id}", "token_file": _token(tmp_path)}})
    dump = tmp_path / "d.json"
    dump.write_text(json.dumps({"product": "ds", "kind": "draft", "records": [
        {"id": "e1", "name": "QA SK-3479 throwaway", "createdAt": OLD},
        {"id": "e2", "name": "QA SK-9 young", "createdAt": time.strftime("%Y-%m-%dT%H:%M:%SZ")},
        {"id": "e3", "name": "Keep me", "createdAt": OLD}]}))
    rep = qc.inventory([str(dump)] + ([] if sources_ok else [str(tmp_path / "absent.json")]))
    return rep


def test_apply_refuses_a_wrong_go_and_an_incomplete_listing(tmp_path, monkeypatch):
    calls = []
    t = httpx.MockTransport(lambda r: calls.append(r) or httpx.Response(204))
    rep = _report(tmp_path, monkeypatch)
    assert qc.apply(rep, "go-cleanup-wrong", transport=t)["refused"]
    rep2 = _report(tmp_path, monkeypatch, sources_ok=False)
    assert "not read" in qc.apply(rep2, rep2["go"], transport=t)["refused"]
    assert calls == []


def test_apply_deletes_exactly_the_approved_set_with_delete_only(tmp_path, monkeypatch):
    calls = []

    def handler(r: httpx.Request):
        calls.append((r.method, r.url.path, r.headers["authorization"]))
        return httpx.Response(204)
    rep = _report(tmp_path, monkeypatch)
    out = qc.apply(rep, rep["go"], transport=httpx.MockTransport(handler))
    assert out["refused"] is None and [d["id"] for d in out["deleted"]] == ["e1"]
    assert calls == [("DELETE", "/api/envelopes/e1", f"Bearer {TOKEN}")]


def test_apply_reports_a_failed_delete_and_never_retries(tmp_path, monkeypatch):
    calls = []
    rep = _report(tmp_path, monkeypatch)
    out = qc.apply(rep, rep["go"], transport=httpx.MockTransport(lambda r: calls.append(r) or httpx.Response(500)))
    assert out["failed"][0]["why"] == "HTTP 500" and len(calls) == 1


def test_apply_refuses_a_production_route(tmp_path, monkeypatch):
    rep = _report(tmp_path, monkeypatch)
    monkeypatch.setattr(settings, "qa_cleanup_delete_routes", {
        "ds:draft": {"url": "https://ds-prod.example.com/api/envelopes/{id}", "token_file": _token(tmp_path)}})
    calls = []
    out = qc.apply(rep, rep["go"], transport=httpx.MockTransport(lambda r: calls.append(r) or httpx.Response(204)))
    assert out["failed"] and "production" in out["failed"][0]["why"] and calls == []


# ------------------------------------------------------------------- MCP -----

def _mcp(monkeypatch, tmp_path, reads, mode=0o600):
    monkeypatch.setattr(settings, "qa_cleanup_mcp_url", "https://mcp-integ.example.com/mcp")
    monkeypatch.setattr(settings, "qa_cleanup_mcp_token_file", _token(tmp_path, mode))
    monkeypatch.setattr(settings, "qa_cleanup_mcp_reads", reads)


def test_mcp_reads_use_a_session_and_parse_sse_answers(monkeypatch, tmp_path):
    _mcp(monkeypatch, tmp_path, [{"product": "ds", "kind": "envelope", "tool": "digisign_list_envelopes",
                                  "arguments": {"limit": 50}}])
    seen = []

    def handler(r: httpx.Request):
        body = json.loads(r.content)
        seen.append((body.get("method"), r.headers.get("mcp-session-id"), (body.get("params") or {}).get("name")))
        if body["method"] == "initialize":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {}}, headers={"mcp-session-id": "s1"})
        if body["method"] == "notifications/initialized":
            return httpx.Response(202)
        payload = {"envelopes": [{"envelopeId": "e1", "name": "QA SK-3479 throwaway", "createdAt": OLD}]}
        sse = "event: message\ndata: " + json.dumps({"jsonrpc": "2.0", "id": 2, "result": {
            "content": [{"type": "text", "text": json.dumps(payload)}]}}) + "\n\n"
        return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})
    recs, sources = qc.read_mcp(transport=httpx.MockTransport(handler))
    assert [r.id for r in recs] == ["e1"] and sources[0]["ok"]
    assert seen[-1] == ("tools/call", "s1", "digisign_list_envelopes")


def test_mcp_write_tools_are_refused_before_any_call(monkeypatch, tmp_path):
    _mcp(monkeypatch, tmp_path, [{"tool": "digisign_cancel_envelope"}, {"tool": "forms_create_file"}])
    names = []

    def handler(r: httpx.Request):
        body = json.loads(r.content)
        names.append((body.get("params") or {}).get("name"))
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {}})
    recs, sources = qc.read_mcp(transport=httpx.MockTransport(handler))
    assert recs == [] and all("refused" in s["reason"] for s in sources)
    assert "digisign_cancel_envelope" not in names and "forms_create_file" not in names


def test_mcp_401_is_not_read_never_empty(monkeypatch, tmp_path):
    _mcp(monkeypatch, tmp_path, [{"tool": "forms_search_files"}])
    recs, sources = qc.read_mcp(transport=httpx.MockTransport(lambda r: httpx.Response(401)))
    assert recs == [] and not sources[0]["ok"] and "not proof of absence" in sources[0]["reason"]


def test_mcp_token_file_must_be_600(monkeypatch, tmp_path):
    _mcp(monkeypatch, tmp_path, [{"tool": "forms_search_files"}], mode=0o644)
    calls = []
    recs, sources = qc.read_mcp(transport=httpx.MockTransport(lambda r: calls.append(r) or httpx.Response(200)))
    assert calls == [] and "not mode 600" in sources[0]["reason"]


# ------------------------------------------------------------------- CLI -----

def test_cli_dry_run_lists_saves_a_600_state_and_deletes_nothing(tmp_path, monkeypatch):
    called = []
    monkeypatch.setattr(qc, "apply", lambda *a, **k: called.append(a))
    dump = tmp_path / "d.json"
    dump.write_text(json.dumps({"product": "forms", "kind": "file",
                                "records": [{"fileId": 7, "name": "QA SK-3254 throwaway", "createdAt": OLD}]}))
    r = CliRunner().invoke(app, ["qa-cleanup", "--from", str(dump)])
    assert r.exit_code == qc.EXIT_OK, r.output
    assert "would delete" in r.output and "Dry-run" in r.output and called == []
    state = tmp_path / "state.json"
    assert stat.S_IMODE(state.stat().st_mode) == 0o600
    assert json.loads(state.read_text())["matches"][0]["eligible"] is True


def test_cli_without_sources_says_so_and_exits_partial():
    r = CliRunner().invoke(app, ["qa-cleanup"])
    assert r.exit_code == qc.EXIT_PARTIAL and "no source configured" in r.output


def test_cli_apply_needs_go():
    r = CliRunner().invoke(app, ["qa-cleanup", "--apply"])
    assert r.exit_code == qc.EXIT_USAGE and "--go" in r.output


# ------------------------------------------- F1: an unknown shape is not read -----
# The repo's transient-failure-stated-as-fact class: an error object or an
# answer without a known list key used to normalise to 0 records, be saved as
# read, and make throwaway-cleanup say "read every source and found nothing".

@pytest.mark.parametrize("body,needle", [
    ({"error": "permission denied"}, "answer is an error, not a list: permission denied"),
    ({"message": "Unauthorized"}, "answer is an error"),
    ({"ok": True, "total": 3}, "unrecognised answer shape: no list under"),
    ({"files": {"page": 1}}, "unrecognised answer shape"),
    ("permission denied", "unrecognised answer shape: str"),
    (["a", "b"], "2 entries, none with an id and a name"),
    ({"envelopes": [{"status": "draft"}]}, "1 entry, none with an id and a name"),
])
def test_shape_problem_names_an_unrecognised_answer(body, needle):
    assert needle in (qc.shape_problem(body) or "")


@pytest.mark.parametrize("body", [{"files": []}, {"envelopes": []}, [], {"product": "ds", "kind": "draft", "records": []},
                                  {"files": [{"fileId": 1, "name": "x"}], "error": None}])
def test_only_a_known_list_key_or_a_list_is_an_inventory(body):
    assert qc.shape_problem(body) is None


def test_dump_with_an_error_object_is_not_read_and_blocks_apply(tmp_path, monkeypatch):
    rep = _report(tmp_path, monkeypatch)
    bad = tmp_path / "err.json"
    bad.write_text(json.dumps({"error": "permission denied"}))
    rep2 = qc.inventory([str(bad)] + [s["name"][5:] for s in rep["sources"]])
    src = next(s for s in rep2["sources"] if s["name"].endswith("err.json"))
    assert src["ok"] is False and "permission denied" in src["reason"] and src["count"] == 0
    assert "not read" in qc.apply(rep2, rep2["go"] or "x")["refused"]


def test_mcp_error_payload_is_not_read_never_empty(monkeypatch, tmp_path):
    _mcp(monkeypatch, tmp_path, [{"product": "forms", "kind": "file", "tool": "forms_search_files"}])

    def handler(r: httpx.Request):
        body = json.loads(r.content)
        if body["method"] == "initialize":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {}})
        if body["method"] == "notifications/initialized":
            return httpx.Response(202)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 2, "result": {
            "structuredContent": {"error": "permission denied"}}})
    recs, sources = qc.read_mcp(transport=httpx.MockTransport(handler))
    assert recs == [] and sources[0]["ok"] is False and "permission denied" in sources[0]["reason"]


def test_mcp_empty_known_list_is_an_empty_inventory(monkeypatch, tmp_path):
    _mcp(monkeypatch, tmp_path, [{"product": "forms", "kind": "file", "tool": "forms_search_files"}])

    def handler(r: httpx.Request):
        body = json.loads(r.content)
        if body["method"] == "initialize":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {}})
        if body["method"] == "notifications/initialized":
            return httpx.Response(202)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 2, "result": {"structuredContent": {"files": []}}})
    recs, sources = qc.read_mcp(transport=httpx.MockTransport(handler))
    assert recs == [] and sources[0]["ok"] is True and sources[0]["count"] == 0


def test_cli_error_dump_makes_throwaway_cleanup_unknown_not_present(tmp_path, monkeypatch):
    from src.app import qa_fixtures

    bad = tmp_path / "err.json"
    bad.write_text(json.dumps({"error": "permission denied"}))
    r = CliRunner().invoke(app, ["qa-cleanup", "--from", str(bad)])
    assert r.exit_code == qc.EXIT_PARTIAL, r.output
    fx = qa_fixtures.check_cleanup()
    assert fx.state == qa_fixtures.UNKNOWN and "not read" in fx.reason
    assert "found nothing waiting" not in fx.reason
