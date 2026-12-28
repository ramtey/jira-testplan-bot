"""c5 handoff gaps (contract §1, ~/uat-walkthroughs/c5-swarm-fix-handoff-contract.md).

1. The packet: ``run_id``, ``target.base_sha``, one deterministic
   ``repro_cmd``, ``constraints`` and a hard ask (draft PR only, <=5 files /
   <=150 lines, forbidden paths, local tests) from ONE shared contract that
   the PR guard checks too.
2. The zero-secret scan: private keys, Vault paths, Keychain refs, cookies,
   RFC1918 IPs, home paths; clean prose stays clean.
3. Slot parity: an in-flight fix brief holds Swarm's slot for handoffs and
   other briefs; expired brief leases are settled from a DM read; ``prepare``
   needs a clear ⏳ read; one fix attempt per failing run, enforced at claim.
4. The PR guard: on ``pr_opened`` a read-only check (draft, budget, paths);
   anything but a pass (an unread PR is "unverified") raises Ram's card.

Slack, GitHub and the notifier are never reached: every runner, reader and
notifier is a fake (and tests/conftest.py fails any test that reaches the
real PR read or notifier).
"""

from __future__ import annotations

import os
import stat
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest

from src.app.config import settings
from src.app.db.base import utcnow
from src.app.services import qa_router, swarm_fix_brief, swarm_fix_followup, swarm_fix_send, swarm_handoff
from tests.test_swarm_fix_brief import FakeGitHub, _failed
from tests.test_swarm_fix_send import CLEAR, FIX_PR, LeakyGitHub, Runner, _read, _ready, _sent_row, boom, env  # noqa: F401
from tests.test_uat_runs import db  # noqa: F401

# The real functions, kept before conftest's autouse stub replaces them.
REAL_READ_FIX_PR = swarm_fix_followup.read_fix_pr
REAL_NOTIFY = swarm_fix_followup.notify_decision
COLL = swarm_fix_brief.COLLECTION


def _gates(prep):
    return {g["gate"]: g["ok"] for g in prep["gates"]}


# ---------------------------------------------------------------------------
# 1. The packet and the ask
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_packet_carries_run_id_target_base_sha_repro_cmd_and_constraints(db, monkeypatch):  # noqa: F811
    run = await _failed(db, monkeypatch)
    [b] = await swarm_fix_brief.briefs(db, "SK-1", github=FakeGitHub())
    j = b["json"]
    assert j["schema_version"] == 2 and j["run_id"] == run.id
    assert j["target"] == {"repo": "acme/mobile-app", "base_branch": None, "base_sha": "abc1234def",
                           "base_sha_source": "merge commit of own PR #7", "own_prs": [7]}
    # The nearest test file in the own PR, one line, same answer every build.
    assert j["repro_cmd"] == "swift test --filter OrderScreenTests"
    assert "Tests/OrderScreenTests.swift" in j["repro_cmd_source"] and "\n" not in j["repro_cmd"]
    [again] = await swarm_fix_brief.briefs(db, "SK-1", github=FakeGitHub())
    assert again["json"]["repro_cmd"] == j["repro_cmd"]
    assert j["constraints"] == {"pr_mode": "draft_only", "max_files": 5, "max_loc": 150, "max_attempts_per_run": 1,
                                "require_local_tests": True, "no_jira_writes": True, "no_merge": True,
                                "forbidden_paths": list(swarm_fix_brief.FORBIDDEN_PATHS)}
    assert j["redaction"] == {"account_labels_only": True, "pii_hits": 0, "secret_hits": 0, "internal_notes": 0}
    ask = j["ask"]
    for must in ("DRAFT fix PR only", "swarm-fix/SK-1-happy_path-0", "target.base_sha", "Never merge",
                 "never touch Jira", "at most 5 changed files and 150 changed lines", "repro_cmd",
                 "local unit tests and lint", "pass/fail result", "One attempt for this failing run"):
        assert must in ask, must
    # One shared list: every forbidden pattern is in the ask Swarm reads.
    assert all(p in ask for p in swarm_fix_brief.FORBIDDEN_PATHS)
    assert "*Repro command:* `swift test --filter OrderScreenTests`" in b["dm_text"]
    assert "abc1234def" in b["dm_text"] and "## Constraints" in b["markdown"]
    saved = await swarm_fix_brief.save(db, b, evidence_dir=b["evidence_dir"])
    row = await db[COLL].find_one({"_id": saved["id"]})
    assert row["run_id"] == run.id


def test_base_sha_prefers_the_tested_build_then_the_own_merge_commit():
    prs = [{"repository": "acme/mobile-app", "number": 7, "merge_commit_sha": "AAA1111", "merged_at": "2026-12-01"},
           {"repository": "acme/mobile-app", "number": 9, "merge_commit_sha": "bbb2222", "merged_at": "2026-12-09"}]
    deployed = "c" * 40
    run = SimpleNamespace(builds=[{"repo": "acme/mobile-app", "env": "integ", "deployed_commit": deployed}])
    t = swarm_fix_brief._target(run, prs, prs)
    assert t["base_sha"] == deployed and "integ" in t["base_sha_source"] and t["own_prs"] == [7, 9]
    t = swarm_fix_brief._target(SimpleNamespace(builds=[{"repo": "acme/mobile-app", "deployed_commit": "v1.2"}]),
                                prs, prs)
    assert t["base_sha"] == "bbb2222" and t["base_sha_source"] == "merge commit of own PR #9"
    t = swarm_fix_brief._target(None, [], [])
    assert t["repo"] is None and t["base_sha"] is None and "not recorded" in t["base_sha_source"]


@pytest.mark.parametrize("key, case", [("SK-3488", "happy_path:1"), ("SK-12345", "edge_cases:12"),
                                       ("AP-77", "regression_checklist:3")])
def test_the_ask_itself_never_trips_the_pii_scan(key, case):
    # SK-3488 dry run 2026-12-28: "swarm-fix/sk-3488-happy-path-1" read as an sk- token (3 hits, send held).
    ask = swarm_fix_brief.ask_text(key, case)
    assert swarm_handoff.pii_scan({"ask": ask}, ask) == []
    assert f"swarm-fix/{key}-" in ask


@pytest.mark.parametrize("path, cmd", [
    ("web/src/order/Order.test.tsx", "npm test -- web/src/order/Order.test.tsx"),
    ("src/save.spec.ts", "npm test -- src/save.spec.ts"),
    ("tests/test_orders.py", "python -m pytest tests/test_orders.py -q"),
    ("pkg/orders/save_test.go", "go test ./pkg/orders/..."),
    ("Orders.Tests/OrderServiceTests.cs", "dotnet test --filter FullyQualifiedName~OrderServiceTests"),
    ("Tests/OrderScreenTests.swift", "swift test --filter OrderScreenTests"),
    ("App/OrderScreen.swift", None),
    ("package-lock.json", None),
])
def test_repro_cmd_is_one_deterministic_line_per_test_file_kind(path, cmd):
    assert swarm_fix_brief._test_cmd(path) == cmd


def test_no_runnable_test_file_means_no_repro_cmd_said_as_such():
    cmd, why = swarm_fix_brief.repro_cmd([{"pr": 7, "files": [{"file": "App/OrderScreen.swift"}]},
                                          {"pr": 8, "files_note": "diff not read for this brief"}])
    assert cmd is None and "follow the repro steps" in why


@pytest.mark.parametrize("path, hit", [
    ("db/migrations/0042_add_order.sql", "migrations/"),
    ("infra/main.tf", "infra/"),
    ("deploy/terraform/vars.tf", "terraform/"),
    ("modules/vpc.tf", "*.tf"),
    ("helm/orders/values.yaml", "helm/"),
    ("deploy/values-integ.yaml", "values*.yaml"),
    ("argo/app.yaml", "argo/"),
    ("k8s/deployment.yaml", "k8s/"),
    (".env.integ", ".env*"),
    ("config/secrets.json", "*secret*"),
    ("config/credentials.yml", "*credential*"),
    (".github/workflows/ci.yml", ".github/workflows/"),
    (".gitlab-ci.yml", ".gitlab-ci.yml"),
    ("Jenkinsfile", "jenkinsfile"),
    ("./.env", ".env*"),
    (".github/CODEOWNERS", "codeowners"),
    ("certs/server.pem", "*.pem"),
])
def test_forbidden_paths_are_caught(path, hit):
    assert swarm_fix_brief.forbidden_path(path) == hit


@pytest.mark.parametrize("path", [
    "App/OrderScreen.swift", "src/components/charts/Bar.tsx", "src/orders/save.ts", ".github/pull_request_template.md",
    "docs/infrastructure.md", "src/migrationHelpers.ts", "README.md", "src/kv/store.ts",
])
def test_app_paths_are_not_forbidden(path):
    assert swarm_fix_brief.forbidden_path(path) is None


@pytest.mark.asyncio
async def test_dry_run_send_shows_the_packet_fields_and_still_refuses_without_d3(db, monkeypatch, env):  # noqa: F811
    monkeypatch.setattr(settings, "swarm_fix_repos", "")
    b, saved = await _ready(db, monkeypatch)
    prep = await swarm_fix_send.prepare(db, b, row_id=saved["id"], slack_read=CLEAR)
    text = swarm_fix_send.render(prep)
    run_id = b["json"]["run_id"]
    assert f"Packet v2: run_id {run_id} · target acme/mobile-app base_sha abc1234def" in text
    assert "repro_cmd: swift test --filter OrderScreenTests" in text
    assert "draft_only, <= 5 files / <= 150 changed lines, 1 attempt per run, local tests required" in text
    assert "redaction: pii_hits 0, secret_hits 0, internal_notes 0" in text
    assert "REFUSE (repo_allowlist)" in text
    head = next(m for m in prep["messages"] if '"run_id"' in m["text"])
    assert '"base_sha": "abc1234def"' in head["text"] and '"max_loc": 150' in head["text"]


# ---------------------------------------------------------------------------
# 2. The zero-secret scan
# ---------------------------------------------------------------------------

SECRETS = [
    ("-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA", "private_key", "MIIEow"),
    ("-----BEGIN OPENSSH PRIVATE KEY-----", "private_key", "OPENSSH"),
    ("-----BEGIN ENCRYPTED PRIVATE KEY-----", "private_key", "ENCRYPTED"),
    ("creds live at fnf/handoff/agent2-login", "vault_path", "handoff"),
    ("read secret/data/qa/agent2 first", "vault_path", "agent2"),
    ("kv/integ/forms-api has it", "vault_path", "forms-api"),
    ("run vault kv get -field=password integ/agent2", "vault_path", "agent2"),
    ("security find-generic-password -s integ-agent2 -a qa", "keychain", "integ-agent2"),
    ("keychain item: integ-agent2-login", "keychain", "integ-agent2"),
    ("copied from login.keychain-db", "keychain", "login.keychain"),
    ("Cookie: session=9f8e7d6c5b; csrftoken=abc", "cookie", "9f8e7d6c5b"),
    ("Set-Cookie: sid=s%3Axyz123; Path=/; HttpOnly", "cookie", "xyz123"),
    ('{"cookie": "auth=eyJhbGci"}', "cookie", "auth="),
    ("api at 10.0.4.12:8080", "private_ip", "4.12"),
    ("db 172.20.1.5", "private_ip", "20.1.5"),
    ("router 192.168.1.10.", "private_ip", "1.10"),
    ("see /Users/someone/Desktop/fail.png", "home_path", "someone"),
]


@pytest.mark.parametrize("text, kind, secret_part", SECRETS)
def test_each_secret_kind_is_caught_and_its_sample_redacted(text, kind, secret_part):
    hits = swarm_handoff.pii_scan({"actual": text}, "")
    assert kind in {h["kind"] for h in hits}, hits
    for h in hits:
        assert secret_part not in h["sample"] and len(h["sample"]) <= 4 and h["where"] == "actual"


@pytest.mark.parametrize("text", [
    "The cookie consent banner covers the Save button.",
    "Set the cookie: banner text is wrong",
    "Cookie: the banner shows twice",
    "Upgraded to version 10.4.1 of the SDK.",
    "Build 1.10.0.12 on integ",
    "v10.0.0.1 shipped",
    "Public host 192.169.1.1 and 172.32.0.1 and 8.8.8.8 answer.",
    "10.1.2.345 is not an address, nor 10.1.2.3.4",
    "The fix lives in src/kv/store.ts and app/secret/data/x.ts",
    "The secret sauce is the retry loop.",
    "Security review passed; the keychain item is missing on the sim.",
    "Private key rotation is out of scope.",
    "Open https://github.com/acme/mobile-app/pull/7 and check the vault door icon.",
])
def test_clean_prose_and_lookalikes_are_not_secrets(text):
    assert swarm_handoff.pii_scan({"actual": text}, "") == []


@pytest.mark.asyncio
@pytest.mark.parametrize("line", ["Cookie: sid=abc123def; Path=/", "host 10.20.30.40", "fnf/handoff/qa-agent"])
async def test_a_secret_in_the_brief_holds_the_send(db, monkeypatch, env, line):  # noqa: F811
    b, saved = await _ready(db, monkeypatch, github=LeakyGitHub(line))
    assert any(why.startswith("PII scan") for why in b["before_send"]), b["before_send"]
    assert b["json"]["redaction"]["secret_hits"] >= 1
    prep = await swarm_fix_send.prepare(db, b, row_id=saved["id"], slack_read=CLEAR)
    assert prep["sendable"] is False and _gates(prep)["hold"] is False


# ---------------------------------------------------------------------------
# 3. Slot, lease and run-cap parity
# ---------------------------------------------------------------------------


async def _brief_row(db, _id, *, ticket="SK-9", state="sent", at=None, run_id=77, lease=None, case="happy_path:0"):
    row = {"_id": _id, "ticket_key": ticket, "case_id": case, "state": state, "state_at": at or utcnow(),
           "run_id": run_id, "json": {"run_id": run_id}}
    if lease is not None:
        row["send_lease"] = lease
    await db[COLL].insert_one(row)
    return row


@pytest.mark.asyncio
async def test_a_fix_brief_in_flight_holds_swarms_slot(db, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "swarm_result_wait_hours", 48)
    monkeypatch.setattr(settings, "swarm_send_lease_minutes", 15)
    await _brief_row(db, "SK-9:draft", state="draft")
    assert await qa_router.swarm_busy(db, except_key="SK-1") is None  # a draft never holds it
    await _brief_row(db, "SK-9:sent", state="sent")
    busy = await qa_router.swarm_busy(db, except_key="SK-1")
    assert busy["kind"] == "fix_brief" and busy["ticket_key"] == "SK-9" and busy["brief_id"] == "SK-9:sent"
    assert "fix brief sent, awaiting Swarm's PR" in busy["state_words"]
    # The brief itself stands aside for its own checks; nothing else does.
    assert await qa_router.swarm_busy(db, except_brief="SK-9:sent") is None
    # A sent brief past the result wait holds nothing.
    await db[COLL].update_one({"_id": "SK-9:sent"}, {"$set": {"state_at": utcnow() - timedelta(hours=49)}})
    assert await qa_router.swarm_busy(db, except_key="SK-1") is None


@pytest.mark.asyncio
async def test_a_sending_brief_holds_the_slot_only_for_its_lease(db, monkeypatch):  # noqa: F811
    now = utcnow()
    await _brief_row(db, "SK-9:sending", state="sending", at=now,
                     lease={"token": "t", "at": now, "expires_at": now + timedelta(minutes=5)})
    assert (await qa_router.swarm_busy(db))["state"] == "sending"
    await db[COLL].update_one({"_id": "SK-9:sending"}, {"$set": {"send_lease.expires_at": now - timedelta(seconds=1)}})
    assert await qa_router.swarm_busy(db) is None


@pytest.mark.asyncio
async def test_a_handoff_claim_waits_while_a_fix_brief_is_sent(db, monkeypatch):  # noqa: F811
    from fastapi import HTTPException

    await _brief_row(db, "SK-9:sent", state="sent")
    doc = {"_id": "route-1", "ticket_key": "SK-1", "handoff": {"state": "pending_approval", "built_at": utcnow()}}
    await db[qa_router.COLLECTION].insert_one(doc)
    with pytest.raises(HTTPException) as e:
        await swarm_handoff.claim_send(db, doc, owner="t", by="test")
    assert e.value.detail["error"] == "swarm_busy" and "fix brief" in e.value.detail["message"]
    assert (await db[qa_router.COLLECTION].find_one({"_id": "route-1"}))["handoff"]["state"] == "pending_approval"


@pytest.mark.asyncio
async def test_expired_fix_brief_leases_are_settled_from_a_dm_read_never_resent(db, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "swarm_slack_channel", "D0FIXTEST")
    old = utcnow() - timedelta(hours=1)
    expired = {"token": "t", "at": old, "expires_at": old + timedelta(minutes=15)}
    for _id in ("SK-9:found", "SK-9:absent", "SK-9:unread"):
        await _brief_row(db, _id, state="sending", at=old, lease=expired, case=_id.split(":")[1])
    live = utcnow()
    await _brief_row(db, "SK-9:live", state="sending", at=live, case="live",
                     lease={"token": "u", "at": live, "expires_at": live + timedelta(minutes=10)})
    asked = []

    async def find_post(ticket_key, since, what="a Swarm handoff"):
        asked.append(what)
        if "found" in what:
            return {"ok": True, "ts": "1797000000.000100", "permalink": "https://x/p1"}
        if "absent" in what:
            return {"ok": True, "ts": None}
        return {"ok": False, "error": "MCP connect timeout"}

    out = await swarm_handoff.settle_expired_sends(db, find_post=find_post)
    assert {o["brief_id"]: o["to"] for o in out} == {"SK-9:found": "sent", "SK-9:absent": "draft",
                                                     "SK-9:unread": "needs_check"}
    assert all(w.startswith("a Swarm fix brief for case ") for w in asked) and len(asked) == 3
    found = await db[COLL].find_one({"_id": "SK-9:found"})
    assert found["sent"]["ts"] == "1797000000.000100" and found["send_lease"] is None
    assert "safe to send again" in (await db[COLL].find_one({"_id": "SK-9:absent"}))["last_send_error"]
    assert (await db[COLL].find_one({"_id": "SK-9:live"}))["state"] == "sending"


@pytest.mark.asyncio
async def test_prepare_needs_a_clear_hourglass_read(db, monkeypatch, env):  # noqa: F811
    b, saved = await _ready(db, monkeypatch)
    prep = await swarm_fix_send.prepare(db, b, row_id=saved["id"])
    assert _gates(prep)["swarm_marker"] is None and prep["sendable"] is False  # no read is not a pass
    busy = {"ok": True, "self_user_id": "URAM", "messages": [{"ts": "1.0", "user_id": "USWARM",
                                                              "reactions": ["hourglass_flowing_sand"]}]}
    prep = await swarm_fix_send.prepare(db, b, row_id=saved["id"], slack_read=busy)
    assert _gates(prep)["swarm_marker"] is False and prep["sendable"] is False
    with pytest.raises(swarm_fix_send.SendRefused) as e:
        await swarm_fix_send.send_live(db, prep, cwd=".", runner=Runner())
    assert "swarm_marker" in e.value.message
    prep = await swarm_fix_send.prepare(db, b, row_id=saved["id"], slack_read=CLEAR)
    assert _gates(prep)["swarm_marker"] is True and prep["sendable"] is True


@pytest.mark.asyncio
async def test_prepare_shows_swarm_busy_with_another_fix_brief(db, monkeypatch, env):  # noqa: F811
    b, saved = await _ready(db, monkeypatch)
    await _brief_row(db, "SK-1:UAT run 999:edge_cases:0", ticket="SK-1", state="sent", run_id=999)
    prep = await swarm_fix_send.prepare(db, b, row_id=saved["id"], slack_read=CLEAR)
    assert _gates(prep)["swarm_slot"] is False and "fix brief sent" in swarm_fix_send.render(prep)


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["sent", "pr_opened", "declined", "needs_human", "needs_check"])
async def test_one_fix_attempt_per_failing_run(db, monkeypatch, env, state):  # noqa: F811
    runner = Runner()
    b, saved = await _ready(db, monkeypatch)
    run_id = b["json"]["run_id"]
    # Another case of the SAME failing run already used the run's attempt.
    await _brief_row(db, f"SK-1:UAT run {run_id}:happy_path:1", ticket="SK-1", state=state, run_id=run_id,
                     at=utcnow() - timedelta(days=5), case="happy_path:1")
    prep = await swarm_fix_send.prepare(db, b, row_id=saved["id"], slack_read=CLEAR)
    gate = next(g for g in prep["gates"] if g["gate"] == "run_attempt")
    assert gate["ok"] is False and f"UAT run {run_id} already had its 1 fix attempt" in gate["detail"]
    # Gates forged to pass: the claim itself refuses under the send mutex.
    forged = {**prep, "gates": [{**g, "ok": True} for g in prep["gates"]]}
    out = await swarm_fix_send.send_live(db, forged, cwd=".", runner=runner)
    assert out["claimed"] is False and "one attempt per failing run" in out["error"] and runner.cmds == []
    assert (await db[COLL].find_one({"_id": saved["id"]}))["state"] == "draft"


@pytest.mark.asyncio
async def test_a_draft_sibling_or_another_run_does_not_use_the_attempt(db, monkeypatch, env):  # noqa: F811
    b, saved = await _ready(db, monkeypatch)
    run_id = b["json"]["run_id"]
    await _brief_row(db, "sibling-draft", ticket="SK-1", state="draft", run_id=run_id, case="happy_path:1")
    await _brief_row(db, "other-run", ticket="SK-1", state="declined", run_id=run_id + 100, case="happy_path:0",
                     at=utcnow() - timedelta(days=5))
    prep = await swarm_fix_send.prepare(db, b, row_id=saved["id"], slack_read=CLEAR)
    assert _gates(prep)["run_attempt"] is True and prep["sendable"] is True


# ---------------------------------------------------------------------------
# 4. The PR guard and Ram's alert
# ---------------------------------------------------------------------------

GOOD = {"ok": True, "draft": True, "state": "open", "merged": False, "changed_files": 2, "additions": 90,
        "deletions": 60, "files": ["App/OrderScreen.swift", "Tests/OrderScreenTests.swift"], "files_complete": True}


@pytest.mark.parametrize("change, verdict, failed", [
    ({}, "pass", []),
    ({"draft": False}, "fail", ["draft"]),
    ({"merged": True}, "fail", ["draft"]),
    ({"changed_files": 6, "files": [f"src/f{i}.ts" for i in range(6)]}, "fail", ["files"]),
    ({"additions": 100, "deletions": 51}, "fail", ["loc"]),
    ({"files": ["App/OrderScreen.swift", "db/migrations/0042.sql"]}, "fail", ["forbidden_paths"]),
    ({"files": [".github/workflows/ci.yml", ".env.integ"]}, "fail", ["forbidden_paths"]),
    ({"draft": False, "changed_files": 9, "additions": 400, "files": ["infra/main.tf"]}, "fail",
     ["draft", "files", "loc", "forbidden_paths"]),
    ({"files": ["App/OrderScreen.swift"], "files_complete": False}, "unverified", []),
])
def test_guard_verdict(change, verdict, failed):
    g = swarm_fix_followup.guard_verdict({**GOOD, **change})
    assert g["verdict"] == verdict and g["failed"] == failed


def test_an_unread_pr_is_unverified_never_a_pass():
    g = swarm_fix_followup.guard_verdict({"ok": False, "error": "GitHub answered 404 for the PR"})
    assert g["verdict"] == "unverified" and all(c["ok"] is None for c in g["checks"])
    assert "404" in g["error"]


class Notifier:
    def __init__(self, answer=None):
        self.calls, self.answer = [], answer or {"ok": True, "output": "sent decision card"}

    def __call__(self, args):
        self.calls.append(args)
        return self.answer


def _reader(answer):
    calls = []

    async def read(url):
        calls.append(url)
        if isinstance(answer, Exception):
            raise answer
        return answer
    read.calls = calls
    return read


@pytest.mark.asyncio
async def test_a_passing_fix_pr_is_recorded_with_no_alert(db, monkeypatch, env):  # noqa: F811
    row_id = await _sent_row(db, monkeypatch)
    notify, read = Notifier(), _reader(GOOD)
    [line] = await swarm_fix_followup.sweep(db, cwd=".", runner=Runner(read=_read(f"PR: {FIX_PR}")),
                                            read_pr=read, notify=notify)
    assert read.calls == [FIX_PR] and notify.calls == []
    row = await db[COLL].find_one({"_id": row_id})
    assert row["state"] == "pr_opened" and row["pr_guard"]["verdict"] == "pass"
    assert row["pr_guard"]["pr"] == {"draft": True, "changed_files": 2, "additions": 90, "deletions": 60}
    assert row["notification"]["pr_guard"] == "pass" and "PR guard pass" in line


@pytest.mark.asyncio
@pytest.mark.parametrize("change, failed", [
    ({"draft": False}, "draft"),
    ({"changed_files": 7}, "files"),
    ({"additions": 200}, "loc"),
    ({"files": ["k8s/deployment.yaml"]}, "forbidden_paths"),
])
async def test_a_failing_fix_pr_alerts_ram_once(db, monkeypatch, env, change, failed):  # noqa: F811
    row_id = await _sent_row(db, monkeypatch)
    notify = Notifier()
    runner = Runner(read=_read(f"PR: {FIX_PR}"))
    [line] = await swarm_fix_followup.sweep(db, cwd=".", runner=runner, read_pr=_reader({**GOOD, **change}),
                                            notify=notify)
    [args] = notify.calls
    assert args[:2] == ["--ticket", "SK-1"] and args.count("--option") == 2
    assert f"FAILED the guard: {failed}" in args[-1] and FIX_PR in args[-1]
    row = await db[COLL].find_one({"_id": row_id})
    assert row["pr_guard"]["verdict"] == "fail" and row["pr_guard"]["failed"] == [failed]
    assert row["pr_guard"]["alert"]["ok"] is True and row["notification"]["pr_guard"] == "fail"
    assert f"PR guard FAIL: {failed}; Ram alerted" in line
    # The row left `sent`: a later sweep neither re-reads nor re-alerts.
    assert await swarm_fix_followup.sweep(db, cwd=".", runner=runner, read_pr=boom, notify=boom) == []
    assert len(notify.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [{"ok": False, "error": "shared GitHub quota is low (12 core calls left, floor 300)"},
                                    httpx.ConnectError("offline")])
async def test_an_unreadable_fix_pr_is_unverified_and_alerts(db, monkeypatch, env, answer):  # noqa: F811
    row_id = await _sent_row(db, monkeypatch)
    notify = Notifier({"ok": True, "output": "skip (ram is here): idle 12s", "skipped": "Ram is at his Mac"})
    [line] = await swarm_fix_followup.sweep(db, cwd=".", runner=Runner(read=_read(f"PR: {FIX_PR}")),
                                            read_pr=_reader(answer), notify=notify)
    [args] = notify.calls
    assert "is unverified" in args[-1]
    row = await db[COLL].find_one({"_id": row_id})
    assert row["pr_guard"]["verdict"] == "unverified" and row["pr_guard"]["pr"] is None
    assert "PR guard UNVERIFIED" in line and "alert skipped: Ram is at his Mac" in line


@pytest.mark.asyncio
async def test_a_failed_alert_is_said_and_the_verdict_still_stored(db, monkeypatch, env):  # noqa: F811
    row_id = await _sent_row(db, monkeypatch)

    def broken(args):
        raise OSError("node: not found")
    [line] = await swarm_fix_followup.sweep(db, cwd=".", runner=Runner(read=_read(f"PR: {FIX_PR}")),
                                            read_pr=_reader({**GOOD, "draft": False}), notify=broken)
    row = await db[COLL].find_one({"_id": row_id})
    assert row["pr_guard"]["verdict"] == "fail" and "node: not found" in row["pr_guard"]["alert"]["error"]
    assert "alert FAILED" in line


@pytest.mark.asyncio
async def test_a_dry_run_sweep_reads_no_pr_and_alerts_nobody(db, monkeypatch, env):  # noqa: F811
    await _sent_row(db, monkeypatch)
    lines = await swarm_fix_followup.sweep(db, cwd=".", runner=Runner(read=_read(f"PR: {FIX_PR}")), dry_run=True,
                                           read_pr=boom, notify=boom)
    assert len(lines) == 1 and "PR guard" not in lines[0]


# --- The real reader and notifier, against fakes only -----------------------


def _mock_github(monkeypatch, routes):
    seen = []

    def handler(request: httpx.Request):
        seen.append(request.url.path)
        status, body = routes[request.url.path]
        return httpx.Response(status, json=body)
    real = httpx.AsyncClient

    def client(*a, **k):
        k.pop("follow_redirects", None)
        return real(*a, transport=httpx.MockTransport(handler), **k)
    monkeypatch.setattr(httpx, "AsyncClient", client)
    monkeypatch.setattr(settings, "github_token", "placeholder-not-a-token")
    return seen


@pytest.mark.asyncio
async def test_read_fix_pr_stops_under_the_github_quota_floor(monkeypatch):
    monkeypatch.setattr(settings, "swarm_fix_pr_guard_min_github_remaining", 300)
    seen = _mock_github(monkeypatch, {"/rate_limit": (200, {"resources": {"core": {"remaining": 12}}})})
    out = await REAL_READ_FIX_PR(FIX_PR)
    assert out["ok"] is False and "quota is low (12 core calls left, floor 300)" in out["error"]
    assert seen == ["/rate_limit"]


@pytest.mark.asyncio
async def test_read_fix_pr_reads_draft_size_and_every_file_name(monkeypatch):
    seen = _mock_github(monkeypatch, {
        "/rate_limit": (200, {"resources": {"core": {"remaining": 4000}}}),
        "/repos/acme/mobile-app/pulls/99": (200, {"draft": True, "state": "open", "merged": False,
                                                  "changed_files": 2, "additions": 12, "deletions": 3}),
        "/repos/acme/mobile-app/pulls/99/files": (200, [{"filename": "App/OrderScreen.swift"},
                                                        {"filename": "db/migrations/1.sql"}]),
    })
    out = await REAL_READ_FIX_PR(FIX_PR)
    assert out == {"ok": True, "draft": True, "state": "open", "merged": False, "changed_files": 2,
                   "additions": 12, "deletions": 3, "files": ["App/OrderScreen.swift", "db/migrations/1.sql"],
                   "files_complete": True}
    assert swarm_fix_followup.guard_verdict(out)["failed"] == ["forbidden_paths"]
    assert all(p.startswith(("/rate_limit", "/repos/")) for p in seen)


@pytest.mark.asyncio
async def test_read_fix_pr_says_an_unreadable_pr(monkeypatch):
    _mock_github(monkeypatch, {"/rate_limit": (200, {"resources": {"core": {"remaining": 4000}}}),
                               "/repos/acme/mobile-app/pulls/99": (404, {"message": "Not Found"})})
    out = await REAL_READ_FIX_PR(FIX_PR)
    assert out == {"ok": False, "error": "GitHub answered 404 for the PR"}
    assert (await REAL_READ_FIX_PR("https://example.com/x"))["ok"] is False


def test_notify_decision_calls_the_script_with_if_away_first(monkeypatch, tmp_path):
    out_file = tmp_path / "args.txt"
    script = tmp_path / "fake-notify.sh"
    script.write_text(f'#!/bin/sh\nfor a in "$@"; do printf "%s\\n" "$a"; done > "{out_file}"\necho card queued\n')
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setattr(settings, "swarm_fix_pr_alert_script", str(script))
    res = REAL_NOTIFY(["--ticket", "SK-1", "Hold it?"])
    assert res == {"ok": True, "output": "card queued"}
    assert out_file.read_text().splitlines() == ["--if-away", "--ticket", "SK-1", "Hold it?"]


def test_notify_decision_off_or_missing_is_said_not_raised(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "swarm_fix_pr_alert_script", "")
    assert "watch-log line only" in REAL_NOTIFY(["x"])["skipped"]
    monkeypatch.setattr(settings, "swarm_fix_pr_alert_script", str(tmp_path / "nope.sh"))
    assert REAL_NOTIFY(["x"]) == {"ok": False, "error": "alert script not found: nope.sh"}
    assert not os.path.exists(tmp_path / "nope.sh")
