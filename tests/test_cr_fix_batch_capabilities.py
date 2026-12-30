"""CodeRabbit trial fix batch (2026-12-30): card sources, manual-only cases,
the uat-gap exit code and gap-ready's not_runnable record.

* F2: a cited card source on an MCP server is a card host on its own; the
  docstring always said so, the code also wanted the word "card".
* SK-3371 run 292 had 5 open cases a person must run (4 ``manual_only``, 1
  that the gap worker already reported ``permission_denied``), yet uat-gap
  said "worker can test 5 ... a read-only worker can run 5" and exited 0. The
  run's real open cases are the fixture (``fixtures/sk3371_run292_gap.json``,
  hosts scrubbed, no emails or secrets).
* uat-gap's exit code now follows the set gap-ready announces
  (``read_only_case_ids``): exit 4 when every open case needs a simulator, a
  card host or a person.
* gap-ready said "recorded not_runnable" even when the insert failed.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from src.app import runner_capabilities as rc
from src.app.services import gap_ready, uat_gap
from tests.test_gap_ready import Sender, _flags, _moved, _run, db  # noqa: F401
from tests.test_n73_capability_labels import _case, _cli

FIXTURE = Path(__file__).parent / "fixtures" / "sk3371_run292_gap.json"
SK3371 = json.loads(FIXTURE.read_text())


def _sk3371_payload() -> dict:
    gaps = [uat_gap._gap_entry(c) for c in SK3371["cases"]]
    return {"requested_key": "SK-3371", "group_member": None, "message": None,
            "run_id": SK3371["run_id"], "ticket_key": "SK-3371", "covered_keys": [],
            "status": SK3371["status"], "open": True, "plan_id": 1, "plan_version": SK3371["plan_version"],
            "progress_key": "pk", "evidence_dir": None, "counts": SK3371["counts"],
            "total_cases": SK3371["total_cases"], "covered": SK3371["total_cases"] - len(gaps),
            "gap": gaps, **uat_gap.case_sets(gaps)}


# --- F2: a card source file is enough on an MCP server ---------------------------

def test_a_cited_card_source_on_an_mcp_server_needs_no_card_word():
    case = _case("web_ui", {"steps": ["Pick the buyer from the list and press Confirm."],
                            "surface_inputs": [{"source": "acme/acme-mcp:server/src/confirm/ConfirmCard.tsx:12"}]},
                 repos=["acme/acme-mcp"])
    assert not re.search(r"\bcards?\b", rc.case_text(case["case"], title="t"), re.I)
    got = rc.labels_for(case)
    assert [g["label"] for g in got] == ["needs-card-host"] and "ConfirmCard.tsx" in got[0]["why"]


def test_a_card_source_off_an_mcp_server_is_still_not_a_card_host():
    case = _case("web_ui", {"steps": ["Pick the buyer and press Confirm."],
                            "surface_inputs": [{"source": "acme/web:src/ConfirmCard.tsx:12"}]},
                 repos=["acme/web"])
    assert rc.labels_for(case) == []


# --- manual-only ---------------------------------------------------------------

def test_the_sk3371_fixture_holds_no_email_secret_or_real_host():
    text = FIXTURE.read_text()
    assert not re.search(r"[\w.+-]+@[\w-]+\.[a-z]{2,}\b", text)
    assert not re.search(r"\b(?=[A-Za-z0-9_\-]*\d)[A-Za-z0-9_\-]{32,}\b", text)
    assert not re.search(r"https?://(?!pulse-uat\.example\.com)", text)
    assert "skyslope.com" not in text and "fnf.com" not in text


@pytest.mark.parametrize("case_id,why", [
    ("happy_path:0", "manual only"),
    ("happy_path:1", "manual only"),
    ("happy_path:2", "manual only"),
    ("integration_tests:2", "manual only"),
    ("regression_checklist:0", "gap worker already reported it Not Run (permission_denied)"),
])
def test_sk3371_open_cases_are_manual_only(case_id, why):
    case = next(c for c in SK3371["cases"] if c["id"] == case_id)
    got = {g["label"]: g["why"] for g in rc.labels_for(case)}
    assert rc.MANUAL_ONLY in got and why in got[rc.MANUAL_ONLY]


def test_sk3371_a_read_only_worker_can_run_none_and_a_person_still_can_record():
    out = _sk3371_payload()
    assert out["worker_case_ids"] == [] and out["read_only_case_ids"] == []
    assert len(out["manual_case_ids"]) == 5
    assert out["capability_buckets"][rc.MANUAL_ONLY] == out["manual_case_ids"]
    # Still recordable by a person through the gap results (record_gap_result checks worker_can_try).
    assert all(g["worker_can_try"] for g in out["gap"])


def test_sk3371_cli_says_worker_0_read_only_0_and_exits_4(monkeypatch):
    r = _cli(monkeypatch, _sk3371_payload(), ["SK-3371"])
    assert r.exit_code == 4, r.output
    assert "covered 9/14; worker can test 0; manual 5; blocked 0" in r.output
    assert "a read-only worker can run 0" in r.output
    assert r.output.count("MANUAL [") == 5 and "TEST [" not in r.output
    assert "NOTHING FOR A READ-ONLY WORKER" in r.output and "manual-only 5" in r.output


def test_manual_only_on_an_app_store_repo_stays_needs_sim():
    case = _case("manual_only", {"steps": ["Rotate the iPad"]}, repos=["acme/ios-client"],
                 builds=[{"repo": "acme/ios-client", "platform": "ios"}])
    assert [g["label"] for g in rc.labels_for(case)] == ["needs-sim"]


@pytest.mark.parametrize("source,code,manual", [
    ("gap_runner", "permission_denied", True),
    ("gap_runner", "not_automatable", True),
    ("gap_runner", "missing_fixture", False),
    ("dispatcher", "permission_denied", False),  # a headless leg's denial: a worker with access can try
])
def test_only_a_gap_workers_own_access_verdict_makes_a_case_manual(source, code, manual):
    case = {**_case("web_ui", {"steps": ["Open the page"]}),
            "result": {"status": "not_run", "source": source, "not_run": {"code": code, "detail": "d"}}}
    assert (rc.MANUAL_ONLY in [g["label"] for g in rc.labels_for(case)]) is manual


# --- uat-gap exit codes follow the read-only set ----------------------------------

def _gap_payload(labels: dict[str, list[str]]) -> dict:
    gaps = [{"id": i, "title": f"Case {i}", "code": "missing_fixture", "detail": "d", "worker_can_try": True,
             "why_not": None, "needs_build": None, "capabilities": ls, "vault_paths": None}
            for i, ls in labels.items()]
    return {"requested_key": "SK-1", "group_member": None, "message": None, "run_id": 1, "ticket_key": "SK-1",
            "covered_keys": [], "status": "awaiting_review", "open": True, "plan_id": 1, "plan_version": 1,
            "counts": {}, "total_cases": len(gaps), "covered": 0, "gap": gaps, **uat_gap.case_sets(gaps)}


@pytest.mark.parametrize("labels,code,said", [
    ({"a": [], "b": ["needs-sim"]}, 0, None),
    ({"a": ["needs-vault-caps"]}, 0, None),
    ({"a": ["needs-sim"], "b": ["needs-card-host", "needs-sentry"]}, 4,
     "every open case needs needs-sim 1 · needs-card-host 1"),
    ({"a": ["needs-sim"], "b": ["manual-only"]}, 4, "needs-sim 1 · manual-only 1"),
    ({}, 3, "NOTHING FOR A WORKER"),
])
def test_uat_gap_exit_code_is_the_read_only_set(monkeypatch, labels, code, said):
    r = _cli(monkeypatch, _gap_payload(labels), ["SK-1"])
    assert r.exit_code == code, r.output
    if said:
        assert said in r.output


# --- gap-ready: manual-only runs are not_runnable; a failed record says so ---------

def _gap_fn_from_fixture():
    async def fn(db, run):
        return _sk3371_payload()
    return fn


@pytest.mark.asyncio
async def test_gap_ready_records_an_all_manual_run_not_runnable_and_sends_nothing(db):
    await _moved(db, "SK-3371")
    await _run(db, 292, "SK-3371", cases=14, counts={"passed": 9, "failed": 0, "not_run": 5, "skipped": 0})
    send = Sender()
    result = await gap_ready.sweep(db, gap_fn=_gap_fn_from_fixture(), send=send)
    assert send.calls == [] and result.sent == []
    assert result.not_runnable == [(292, "all 5 open case(s) need manual-only; a read-only worker cannot run any")]
    row = await db[gap_ready.DISPATCHES].find_one({"_id": 292})
    assert row["state"] == gap_ready.STATE_NOT_RUNNABLE and len(row["manual_case_ids"]) == 5
    assert any("recorded not_runnable" in ln for ln in result.log_lines())


class _FailingDispatches:
    """``db[DISPATCHES]`` whose inserts fail; everything else is the real mock db."""

    def __init__(self, real):
        self._real = real

    def __getitem__(self, name):
        coll = self._real[name]
        if name != gap_ready.DISPATCHES:
            return coll

        class C:
            def __getattr__(self, attr):
                return getattr(coll, attr)

            async def insert_one(self, doc):
                raise RuntimeError("not primary")
        return C()

    def __getattr__(self, attr):
        return getattr(self._real, attr)


@pytest.mark.asyncio
async def test_a_failed_not_runnable_record_is_reported_and_retried(db):
    await _moved(db, "SK-3371")
    await _run(db, 292, "SK-3371", cases=14, counts={"passed": 9, "failed": 0, "not_run": 5, "skipped": 0})
    first = await gap_ready.sweep(_FailingDispatches(db), gap_fn=_gap_fn_from_fixture(), send=Sender())
    lines = first.log_lines()
    assert first.not_runnable_failed == {292: "RuntimeError: not primary"}
    assert any("not_runnable (record failed: RuntimeError: not primary; will retry next sweep)" in ln
               for ln in lines)
    assert not any("recorded not_runnable" in ln for ln in lines)
    assert await db[gap_ready.DISPATCHES].count_documents({}) == 0
    # The next sweep finds the run again and records it.
    second = await gap_ready.sweep(db, gap_fn=_gap_fn_from_fixture(), send=Sender())
    assert second.not_runnable_failed == {} and [r for r, _ in second.not_runnable] == [292]
    assert (await db[gap_ready.DISPATCHES].find_one({"_id": 292}))["state"] == gap_ready.STATE_NOT_RUNNABLE


@pytest.mark.asyncio
async def test_a_run_with_a_worker_case_and_manual_cases_is_announced_with_both_counts(db):
    await _moved(db, "SK-1")
    await _run(db, 1, "SK-1", cases=2)

    async def fn(db, run):
        return _gap_payload({"c0": [], "c1": ["manual-only"]})
    send = Sender()
    result = await gap_ready.sweep(db, gap_fn=fn, send=send)
    assert result.sent == [1]
    msg = send.calls[0][1]
    assert "1 a worker can try, 1 manual-only for a person" in msg
    assert "manual-only 1 (`c1`)" in msg and "A read-only worker can run 1." in msg
