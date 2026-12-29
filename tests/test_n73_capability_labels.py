"""n73: runner-capability labels on open gap cases, group members, and pre-flight.

Why this file exists
--------------------
A gap worker is read-only with no simulator, yet every open case looked the
same to it: a lead started workers on SK-3036 (iPad sheets) and SK-3372 (an
address picker inside an MCP Apps card) that could do nothing. Each open case
now carries what a runner needs (needs-sim, needs-card-host,
needs-vault-caps, needs-sentry), derived only from the stored plan. The
labels below are checked against cases taken from those tickets' stored
plans (``fixtures/n73_capability_cases.json``, emails and long ids scrubbed).

``uat-gap SK-3478`` showed run 267, recorded on SK-3480, with no word that
SK-3478 was a member of SK-3480's group plan 940. Now it says so.

``--preflight`` checks the Vault npe token through the wrapper script, never
logging in and never printing its raw output, and an unknown answer is never
reported as a failure.
"""

from __future__ import annotations

import json
import stat
from pathlib import Path

import pytest
from typer.testing import CliRunner

from src.app import preflight, runner_capabilities as rc
from src.app.config import settings
from src.app.services import uat_gap

FIXTURE = Path(__file__).parent / "fixtures" / "n73_capability_cases.json"
CASES = json.loads(FIXTURE.read_text())


def _fixture(ticket: str, case_id: str) -> dict:
    return next(c for c in CASES if c["ticket"] == ticket and c["case"]["id"] == case_id)


# --- labels from the stored plans ---------------------------------------------

EXPECTED = [
    ("SK-3036", "happy_path:2", ["needs-sim"]),             # iPad sheet, surface mobile
    ("SK-3036", "regression_checklist:0", ["needs-sim"]),   # bare item, ios-client ships via the App Store
    ("SK-3034", "happy_path:0", ["needs-sim"]),
    ("SK-3372", "happy_path:0", ["needs-card-host"]),       # picker inside the email card in an AI client
    ("SK-3372", "happy_path:1", []),                         # raw MCP client call: backend_http
    ("SK-3372", "regression_checklist:0", ["needs-card-host"]),  # bare item citing card.ts on the MCP server
    ("SK-3023", "happy_path:0", ["needs-sim"]),
    ("SK-3023", "integration_tests:0", ["needs-vault-caps"]),   # backend_http on a mobile repo: no sim
    ("SK-3023", "regression_checklist:1", ["needs-sim"]),    # old run: platform unknown, cites .swift
    ("SK-3033", "happy_path:0", ["needs-sim", "needs-sentry"]),
    ("SK-3033", "edge_cases:0", ["needs-sim"]),
    ("SK-3480", "happy_path:0", ["needs-card-host"]),        # SK-3478's group plan 940: the upload card
    ("SK-3480", "edge_cases:4", []),
]


@pytest.mark.parametrize("ticket,case_id,labels", EXPECTED)
def test_labels_on_cases_from_the_stored_plans(ticket, case_id, labels):
    fx = _fixture(ticket, case_id)
    got = rc.labels_for(fx["case"], shared=fx.get("shared_preconditions") or {})
    assert [g["label"] for g in got] == labels
    assert all(g["why"] for g in got)


def test_the_fixture_holds_no_email_or_long_id():
    text = FIXTURE.read_text()
    import re
    assert not re.search(r"[\w.+-]+@[\w-]+\.[a-z]{2,}\b", text)
    assert not re.search(r"\b[A-Za-z0-9_\-]{32,}\b", text)


def _case(surface, content, *, title="t", repos=(), builds=()):
    return {"id": "x:0", "title": title, "surface": surface, "repos": list(repos),
            "builds": list(builds), "case": content}


def test_a_web_apps_card_component_is_not_a_card_host():
    case = _case("web_ui", {"steps": ["Open the dashboard and click the deal card."],
                            "surface_inputs": [{"source": "acme/web:src/TransactionCard.tsx:10"}]},
                 repos=["acme/web"])
    assert rc.labels_for(case) == []


def test_a_card_source_on_an_mcp_server_is_a_card_host():
    case = _case("web_ui", {"steps": ["Press To on the buyer row of the card."],
                            "surface_inputs": [{"source": "acme/acme-mcp:server/src/confirm/card/card.ts"}]},
                 repos=["acme/acme-mcp"])
    assert [x["label"] for x in rc.labels_for(case)] == ["needs-card-host"]


def test_code_citations_never_label_a_case():
    case = _case("backend_http", {"steps": ["GET /health"], "grounded_in": ["SentryLogger.swift:1"],
                                  "traced_path": "Vault fnf/app/integ-west read at boot",
                                  "signal_sources": [{"claim": "Sentry", "line": "a.swift:1"}]})
    assert rc.labels_for(case) == []


def test_sentry_and_vault_through_a_cited_shared_precondition():
    shared = {"S4": "Access to the Sentry project that receives this build's warnings.",
              "S5": "The key from NPE Vault github-ci/ios-client/places."}
    case = _case("web_ui", {"steps": ["In Sentry (S4), search for the event."],
                            "preconditions": "S5 passed."})
    got = {x["label"]: x for x in rc.labels_for(case, shared=shared)}
    assert set(got) == {"needs-sentry", "needs-vault-caps"}
    assert got["needs-vault-caps"]["why"] == "shared precondition S5 needs a Vault secret"
    assert got["needs-vault-caps"]["vault_paths"] == [{"path": "github-ci/ios-client/places", "env": "npe"}]
    # Not cited, not counted.
    assert rc.labels_for(_case("web_ui", {"steps": ["Open the page."]}), shared=shared) == []


@pytest.mark.parametrize("text,paths", [
    ("Platform owner checks the pod env (Vault fnf/agent-calculator/integ-west).",
     [{"path": "fnf/agent-calculator/integ-west", "env": "npe"}]),
    ("put the key from Vault mobile/pipelines/forms-android in local.properties",
     [{"path": "mobile/pipelines/forms-android", "env": "npe"}]),
    ("the prod Vault (fnf/pulse/prod) wiring is not shown", [{"path": "fnf/pulse/prod", "env": "prod"}]),
    ("MCP_CONFIRM_KEY may be missing from the staging Vault: record this", []),
    ("stored in Vault and/or the CI secrets", []),
])
def test_vault_paths(text, paths):
    assert rc.vault_paths(text) == paths


def test_buckets_and_what_a_read_only_worker_can_run():
    gaps = [{"id": "a", "capabilities": ["needs-sim", "needs-sentry"]},
            {"id": "b", "capabilities": ["needs-card-host"]},
            {"id": "c", "capabilities": ["needs-vault-caps"]},
            {"id": "d", "capabilities": []}]
    assert rc.buckets(gaps, ["a", "b", "c", "d"]) == {
        "needs-sim": ["a"], "needs-card-host": ["b"], "needs-vault-caps": ["c"], "needs-sentry": ["a"],
        "no-special-capability": ["d"]}
    assert rc.read_only_runnable(gaps, ["a", "b", "c", "d"]) == ["c", "d"]


# --- uat-gap on a real run: labels and the group member -------------------------

from tests.test_uat_group_runs import _posted_plan  # noqa: E402
from tests.test_uat_runs import api, db  # noqa: E402,F401


@pytest.mark.asyncio
async def test_gap_labels_each_open_case_and_buckets_the_worker_cases(db, monkeypatch):
    from tests.test_uat_gap import _run_with_ci_case

    run = await _run_with_ci_case(db, monkeypatch)
    out = await uat_gap.gap(db, run)
    by_id = {g["id"]: g for g in out["gap"]}
    # The test plan's edge_cases:0 is a mobile case: a read-only worker cannot run it.
    assert "needs-sim" in by_id["edge_cases:0"]["capabilities"]
    assert by_id["edge_cases:0"]["capability_why"]["needs-sim"]
    assert set(out["capability_buckets"]) <= {*rc.LABELS, rc.NO_LABEL}
    assert sum(len(v) for v in out["capability_buckets"].values()) >= len(out["worker_case_ids"])
    assert "edge_cases:0" not in out["read_only_case_ids"]
    assert set(out["read_only_case_ids"]) <= set(out["worker_case_ids"])
    assert out["group_member"] is None and out["message"] is None


@pytest.mark.asyncio
async def test_a_group_member_is_told_whose_run_it_is(db, api):
    plan = await _posted_plan(db, keys=["SK-1", "SK-2"], host="SK-1")
    from src.app.services import uat_runs

    run = await uat_runs.queue_run(db, ticket_key="SK-1", ticket_status="In Testing")
    want = f"SK-2 is a group member of plan {plan.id} hosted by SK-1"

    out = await uat_gap.gap(db, run, ticket_key="sk-2")
    assert out["message"] == want
    assert out["group_member"] == {"ticket_key": "SK-2", "plan_id": plan.id, "host_key": "SK-1",
                                   "run_ticket_key": "SK-1", "message": want}
    assert (await uat_gap.gap(db, run, ticket_key="SK-1"))["group_member"] is None

    async with api as c:
        r = await c.get("/tickets/SK-2/uat-gap")
        assert r.status_code == 200, r.text
        assert r.json()["message"] == want and r.json()["group_member"]["host_key"] == "SK-1"
        r = await c.get("/tickets/SK-1/uat-gap")
        assert r.json()["group_member"] is None and r.json()["message"] is None


@pytest.mark.asyncio
async def test_a_group_member_whose_plan_is_no_longer_live_still_gets_the_host(db):
    plan = await _posted_plan(db, keys=["SK-1", "SK-2"], host="SK-1")
    from src.app.services import uat_runs

    run = await uat_runs.queue_run(db, ticket_key="SK-1", ticket_status="In Testing")
    await db["generated_plans"].update_one({"_id": plan.id}, {"$set": {"jira_comment_id": None}})
    out = await uat_gap.gap(db, run, ticket_key="SK-2")
    assert out["message"] == f"SK-2 is a group member of plan {plan.id} hosted by SK-1"


# --- the CLI ----------------------------------------------------------------------


def _payload(**over):
    base = {
        "requested_key": "SK-3478", "run_id": 267, "ticket_key": "SK-3480",
        "covered_keys": ["SK-3478", "SK-3480"], "status": "awaiting_review", "open": True,
        "plan_id": 940, "plan_version": 1, "counts": {"passed": 6, "not_run": 2},
        "total_cases": 8, "covered": 6,
        "group_member": {"ticket_key": "SK-3478", "plan_id": 940, "host_key": "SK-3480",
                         "message": "SK-3478 is a group member of plan 940 hosted by SK-3480"},
        "message": "SK-3478 is a group member of plan 940 hosted by SK-3480",
        "gap": [
            {"id": "happy_path:0", "title": "Upload card", "code": "not_automatable", "detail": "card",
             "worker_can_try": True, "why_not": None, "needs_build": None,
             "capabilities": ["needs-card-host"], "vault_paths": None},
            {"id": "edge_cases:4", "title": "Envelope notice", "code": "missing_fixture",
             "detail": "fixture", "worker_can_try": True, "why_not": None, "needs_build": None,
             "capabilities": ["needs-vault-caps"],
             "vault_paths": [{"path": "fnf/app/integ-west", "env": "npe"}]},
        ],
        "worker_case_ids": ["happy_path:0", "edge_cases:4"], "blocked_case_ids": [],
        "capability_buckets": {"needs-card-host": ["happy_path:0"], "needs-vault-caps": ["edge_cases:4"]},
        "read_only_case_ids": ["edge_cases:4"],
    }
    return {**base, **over}


def _stub_vault(tmp_path, *, check_rc=0, check_out="vault npe: ok, ttl 5h12m (18720s)",
                caps_out="read, list"):
    log = tmp_path / "calls.log"
    script = tmp_path / "vault-safe.sh"
    script.write_text(f"""#!/bin/bash
echo "$* tty=$([ -t 0 ] && echo yes || echo no)" >> {log}
case "$2" in
  check) echo "{check_out}"; echo "s.SECRETTOKENVALUE" >&2; exit {check_rc} ;;
  caps) echo "{caps_out}"; exit 0 ;;
  *) echo "unexpected $2"; exit 9 ;;
esac
""")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script, log


def _cli(monkeypatch, payload, args):
    import importlib

    from src.cli.main import app

    uat_gap_cmd = importlib.import_module("src.cli.commands.uat_gap_cmd")

    monkeypatch.setattr(uat_gap_cmd, "_setup", lambda: None)

    async def run_for_gap(db, key):
        return object()

    async def gap(db, run, *, ticket_key=None):
        return payload

    monkeypatch.setattr(uat_gap, "run_for_gap", run_for_gap)
    monkeypatch.setattr(uat_gap, "gap", gap)
    monkeypatch.setattr("src.app.db.mongo.get_db", lambda: None)
    return CliRunner().invoke(app, ["uat-gap", *args])


def test_cli_says_whose_run_it_is_and_labels_each_case(monkeypatch):
    r = _cli(monkeypatch, _payload(), ["SK-3478"])
    assert r.exit_code == 0, r.output
    lines = r.output.splitlines()
    assert lines[0] == "SK-3478 is a group member of plan 940 hosted by SK-3480"
    assert "by capability: needs-card-host 1 · needs-vault-caps 1; a read-only worker can run 1" in r.output
    assert "TEST [happy_path:0] [needs-card-host] Upload card" in r.output
    assert "preflight:" not in r.output


def test_cli_preflight_one_line_with_the_stub_wrapper(monkeypatch, tmp_path):
    script, log = _stub_vault(tmp_path)
    monkeypatch.setattr(settings, "uat_preflight_vault_script", str(script))
    r = _cli(monkeypatch, _payload(), ["SK-3478", "--preflight"])
    assert r.exit_code == 0, r.output
    line = r.output.strip().splitlines()[-1]
    assert line == ("preflight: vault npe token ok (TTL 5h12m) · caps on fnf/app/integ-west: read, list "
                    "· sim: not needed · card host: needed (1)")
    calls = log.read_text().splitlines()
    assert calls == ["npe check tty=no", "npe caps fnf app/integ-west tty=no"]
    assert "SECRETTOKENVALUE" not in r.output and "login" not in " ".join(calls)


def test_cli_refuses_a_bad_vault_path(monkeypatch):
    r = _cli(monkeypatch, _payload(), ["SK-3478", "--preflight", "--vault-path", "../etc;rm"])
    assert r.exit_code == 2


# --- pre-flight answers -------------------------------------------------------------


def _runner(answers):
    calls = []

    def run(argv, timeout):
        calls.append(argv[1:])
        return answers[argv[2]]

    run.calls = calls
    return run


@pytest.fixture
def wrapper(monkeypatch, tmp_path):
    script = tmp_path / "vault-safe.sh"
    script.write_text("#!/bin/sh\n")
    monkeypatch.setattr(settings, "uat_preflight_vault_script", str(script))
    return script


GAP = {"worker_case_ids": ["a"], "gap": [{"id": "a", "vault_paths": [{"path": "kv/app/integ", "env": "npe"}]}],
       "capability_buckets": {"needs-sim": ["a"], "needs-vault-caps": ["a"]}}


def test_missing_token_says_so_and_never_calls_caps(wrapper):
    run = _runner({"check": (3, "vault npe: no valid token (expired or not logged in)", "")})
    out = preflight.run(GAP, runner=run)
    assert out["line"] == ("preflight: vault npe: no valid token (missing or expired; a person signs in, "
                           "preflight never does) · caps on kv/app/integ: not checked (no valid token) "
                           "· sim: needed (1)")
    assert run.calls == [["npe", "check"]]


@pytest.mark.parametrize("answer,words", [
    ((4, "vault npe: Vault unreachable (VPN down?)", ""), "unknown (Vault unreachable (VPN?))"),
    ((None, "", "timed out after 25s"), "unknown (timed out after 25s)"),
    ((7, "", ""), "unknown (check exited 7)"),
])
def test_an_unknown_token_state_is_never_a_failure(wrapper, answer, words):
    out = preflight.run(GAP, runner=_runner({"check": answer}))
    assert out["vault_token"]["state"] == "unknown"
    assert f"vault npe token: {words}; not a failure" in out["line"]
    assert "caps on kv/app/integ: not checked (token state unknown)" in out["line"]
    assert "denied" not in out["line"] and "fail ·" not in out["line"]


def test_caps_answers(wrapper):
    ok = (0, "vault npe: ok, ttl 0h40m (2400s)", "")
    out = preflight.run(GAP, runner=_runner({"check": ok, "caps": (0, "deny\n", "")}))
    assert "vault npe token ok (TTL 0h40m)" in out["line"]
    assert "caps on kv/app/integ: deny (no access)" in out["line"]
    out = preflight.run(GAP, runner=_runner({"check": ok, "caps": (0, "s.abc123 something odd", "")}))
    assert "caps on kv/app/integ: unknown (unparsed answer)" in out["line"]
    assert "s.abc123" not in out["line"]


def test_no_wrapper_configured_and_prod_paths(monkeypatch):
    monkeypatch.setattr(settings, "uat_preflight_vault_script", "")
    gap = {**GAP, "gap": [{"id": "a", "vault_paths": [{"path": "fnf/pulse/prod", "env": "prod"}]}]}
    out = preflight.run(gap, runner=_runner({}))
    assert out["line"].startswith("preflight: vault: not checked (UAT_PREFLIGHT_VAULT_SCRIPT unset)")
    assert "caps on fnf/pulse/prod: not checked (prod Vault; preflight reads npe only)" in out["line"]


def test_a_vault_case_with_no_path_asks_for_one(wrapper):
    gap = {**GAP, "gap": [{"id": "a"}], "capability_buckets": {"needs-vault-caps": ["a"]}}
    out = preflight.run(gap, runner=_runner({"check": (0, "vault npe: ok, ttl 5h12m (18720s)", "")}))
    assert ("vault path: none named in 1 case(s) that need Vault (pass --vault-path <mount>/<path>)"
            in out["line"])
    assert "sim: not needed" in out["line"]


def test_the_real_runner_has_no_terminal_and_bounds_the_wait(tmp_path):
    script, log = _stub_vault(tmp_path)
    rc_, out, why = preflight._run([str(script), "npe", "check"], 10)
    assert rc_ == 0 and "ttl 5h12m" in out and why == ""
    assert log.read_text().strip() == "npe check tty=no"
    slow = tmp_path / "slow.sh"
    slow.write_text("#!/bin/sh\nsleep 5\n")
    slow.chmod(slow.stat().st_mode | stat.S_IXUSR)
    assert preflight._run([str(slow)], 1) == (None, "", "timed out after 1s")


def test_valid_vault_path():
    assert preflight.valid_vault_path("fnf/agent-calculator/integ-west")
    assert not preflight.valid_vault_path("single")
    assert not preflight.valid_vault_path("a/../b")
    assert not preflight.valid_vault_path("a/b;rm")
