"""Smoke-flake tracker (n35): a repeat of a known smoke failure gets one line,
not a fresh triage.

Alert shapes are the smoke alerts channel's own (Sauce mobile smoke with
test/device/reason bullets, a web smoke that only links its run, a run that did
not start, a pass). Signatures must survive what changes between runs (commit,
run id, the exact wait in ms) and must not merge different tests, devices or
reasons.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from mongomock_motor import AsyncMongoMockClient

from src.app.services import smoke_flakes as svc

CALC_IPHONE = """> :warning: *agent-calculator mobile smoke* — calc broke _(non-gating)_ `{sha}` on `main`
>   • *buyer-net-sheet* on _iPhone · iOS 17_
>         • buyer net-sheet smoke › calculates and saves a buyer estimate
>             ↳ Expected ~calculate-button to become enabled within {ms}ms (a required field likely stayed empty/invalid)
>   • *seller-net-sheet* on _iPad · iOS 17_
>         • seller net-sheet smoke › calculates and saves a seller estimate
>             ↳ Expected ~save-folder-search-input to be visible within 30000ms
> <https://app.saucelabs.com/dashboard/tests|Sauce results>"""

STALL = """> :warning: *agent-calculator mobile smoke* — calc broke _(non-gating)_ `45cd6eb` on `main`
>   • *buyer-net-sheet* on _iPhone · iOS 17_
>         • buyer net-sheet smoke › calculates and saves a buyer estimate
>             ↳ Calculator defaults never settled within 30000ms: neither calc-form-defaults-ready nor the defaults-error screen appeared, so getEffectiveFieldDefaults / getCal…"""

WEB = """> :rotating_light: *Pilot web smoke failed* (<https://integ-pilot.skyslope.com>)
> <https://github.com/acme/app/actions/runs/{run}|View run>"""

NOT_STARTED = """> :x: *agent-calculator mobile smoke did not start* — `{sha}` on `main`. The trigger job failed before the EAS run (deploy gate timeout, install or kickoff).
> <https://github.com/acme/app/actions/runs/1|View run>"""

PASSED = (":white_check_mark: *agent-calculator mobile smoke passed* — 6/6 green `d1574ff` on `main`  ·  "
          "<https://app.saucelabs.com/dashboard/tests|Sauce>")

NOW = datetime(2026, 12, 16, 20, 0, tzinfo=timezone.utc)


def sigs(text):
    return [f.signature for f in svc.parse_alert(text).failures]


# ----------------------------------------------------------------- parsing


def test_each_bullet_is_its_own_failure_with_test_device_and_reason():
    a = svc.parse_alert(CALC_IPHONE.format(sha="4c94bce", ms=60000))
    assert a.commit == "4c94bce" and not a.passed
    assert [(f.test, f.device_label) for f in a.failures] == [
        ("buyer-net-sheet", "iPhone · iOS 17"), ("seller-net-sheet", "iPad · iOS 17")]
    assert a.failures[0].reason.startswith("expected ~calculate-button to become enabled within #ms")


def test_commit_run_id_and_exact_wait_do_not_split_a_signature():
    assert sigs(CALC_IPHONE.format(sha="4c94bce", ms=60000)) == sigs(CALC_IPHONE.format(sha="0e892f0", ms=60012))
    assert sigs(WEB.format(run=49619135107)) == sigs(WEB.format(run=48151499309))
    assert sigs(NOT_STARTED.format(sha="ecf5e85")) == sigs(NOT_STARTED.format(sha="b3760bf"))


def test_device_test_and_reason_each_split_a_signature():
    one = sigs(CALC_IPHONE.format(sha="a", ms=1))
    assert len(set(one)) == 2
    ipad = CALC_IPHONE.format(sha="a", ms=1).replace("_iPhone · iOS 17_", "_iPad · iOS 17_", 1)
    assert sigs(ipad)[0] != one[0]
    assert sigs(STALL)[0] != one[0]  # same test and device, other reason


def test_a_truncated_reason_is_cut_at_the_ellipsis():
    f = svc.parse_alert(STALL).failures[0]
    assert f.reason.endswith("so geteffectivefielddefaults / getcal")
    assert "…" not in f.reason


def test_an_alert_with_no_test_lines_is_one_failure_from_its_headline():
    web = svc.parse_alert(WEB.format(run=1)).failures
    assert len(web) == 1 and web[0].suite == "pilot web smoke"
    assert "integ-pilot.skyslope.com" in web[0].reason  # the host stays, the run link goes
    late = svc.parse_alert(NOT_STARTED.format(sha="ecf5e85")).failures
    assert late[0].reason.startswith("did not start:") and "ecf5e85" not in late[0].reason


def test_a_passing_alert_has_no_failures():
    a = svc.parse_alert(PASSED)
    assert a.passed and a.failures == []


def test_channel_dump_reads_both_message_shapes_with_their_times():
    dump = "\n".join([
        "Channel: #alerts (C1)", "",
        f": {PASSED} [2026-12-16 07:11:17 PST]", "",
        ": [2026-12-15 11:20:09 PST]", CALC_IPHONE.format(sha="4c94bce", ms=60000), "",
        ": [2026-12-15 10:57:47 PST]", WEB.format(run=1),
    ])
    alerts = svc.parse_channel_dump(dump)
    assert [a.at.isoformat() for a in alerts] == [
        "2026-12-15T18:57:47+00:00", "2026-12-15T19:20:09+00:00", "2026-12-16T15:11:17+00:00"]
    assert [len(a.failures) for a in alerts] == [1, 2, 0]
    assert alerts[0].source_ref != alerts[1].source_ref


# ----------------------------------------------------------------- store + lines


@pytest.fixture
def db():
    return AsyncMongoMockClient()["flakes"]


def feed(db, text, at, ref=None, save=True):
    return asyncio.run(svc.ingest(db, [svc.parse_alert(text, at=at, source_ref=ref)], source="test",
                                  save=save, now=NOW))


def test_first_sighting_is_new_then_repeats_count_then_it_becomes_known(db):
    text = CALC_IPHONE.format(sha="4c94bce", ms=60000)
    first = feed(db, text, NOW - timedelta(days=5), "s1")[0]
    assert first["line"].startswith("new failure signature, first seen 2026-12-11")
    second = feed(db, text, NOW - timedelta(days=5, hours=-1), "s2")[0]
    assert second["line"].startswith("repeat, not yet a known flake: 2nd time this week (2 in all)")
    third = feed(db, text, NOW - timedelta(days=1), "s3")[0]
    assert third["known"] and third["known_why"].startswith("seen 3 times on 2 days")
    assert third["line"] == "known flake, 3rd time this week (3 in all), first seen 2026-12-11"


def test_three_in_one_morning_is_not_yet_a_flake(db):
    for i in range(3):
        row = feed(db, STALL, NOW - timedelta(hours=i), f"m{i}")[0]
    assert not row["known"]


def test_the_same_message_fed_twice_counts_once(db):
    feed(db, STALL, NOW, "slack:C1:1.1")
    again = feed(db, STALL, NOW, "slack:C1:1.1")[0]
    assert again["duplicate"] and again["total"] == 1


def test_dry_run_writes_nothing(db):
    row = feed(db, STALL, NOW, "x", save=False)[0]
    assert row["line"].startswith("new failure signature")
    assert asyncio.run(db[svc.repo.EVENTS].count_documents({})) == 0
    assert asyncio.run(db[svc.repo.SIGNATURES].count_documents({})) == 0


def test_a_persons_mark_wins_and_carries_ticket_and_note(db):
    sig = feed(db, STALL, NOW - timedelta(days=2), "a")[0]["signature"]
    row = asyncio.run(svc.mark(db, sig[:6], known=True, ticket="sk-3301", note="Sauce iPhone keyboard"))
    assert row["known"] and row["ticket"] == "SK-3301"
    later = feed(db, STALL, NOW, "b")[0]
    assert later["line"] == ("known flake, 2nd time this week (2 in all), first seen 2026-12-14, ticket SK-3301"
                             " — Sauce iPhone keyboard")
    for i in range(4):
        feed(db, WEB.format(run=i), NOW - timedelta(days=i), f"w{i}")
    web = feed(db, WEB.format(run=9), NOW, "w9")[0]
    asyncio.run(svc.mark(db, web["signature"], known=False))
    assert not feed(db, WEB.format(run=10), NOW, "w10")[0]["known"]


def test_top_orders_by_sightings_in_the_window(db):
    for i in range(4):
        feed(db, WEB.format(run=i), NOW - timedelta(days=i), f"w{i}")
    feed(db, STALL, NOW - timedelta(days=1), "s")
    feed(db, NOT_STARTED.format(sha="ecf5e85"), NOW - timedelta(days=30), "old")
    rows = asyncio.run(svc.top(db, days=14, now=NOW))
    assert [r["in_window"] for r in rows] == [4, 1]
    assert rows[0]["known"] and "pilot web smoke" in rows[0]["title"]
    assert [r["in_window"] for r in asyncio.run(svc.top(db, days=14, now=NOW, known_only=True))] == [4]


def test_mark_needs_a_unique_prefix(db):
    feed(db, STALL, NOW, "a")
    assert asyncio.run(svc.mark(db, "zz", known=True)) is None


def test_a_history_fed_in_bulk_reads_as_of_each_alert(db):
    old = NOW - timedelta(days=20)
    alerts = [svc.parse_alert(STALL, at=old + timedelta(days=d), source_ref=f"h{d}") for d in (0, 1, 2)]
    rows = asyncio.run(svc.ingest(db, alerts, source="test", now=NOW))
    assert [r["line"].split(",")[0] for r in rows] == ["new failure signature", "repeat", "known flake"]
    assert rows[2]["this_week"] == 3  # the week before that alert, not before today
