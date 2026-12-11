"""n13: the build check recognises a fix that is in the build under another
commit, and never says "missing" when it could not tell.

SK-3031's real shape (read from Jira and GitHub on 2026-12-11): files-api
#243 merged as 8b0f288 into dev; #244, a prod backport of the same fix onto
v2.49.x, was declined. Integ ran ``releasev2.55.2-6c30f9a`` (runs 88/95) and
runs ``dev-3e23192`` today, both of which contain 8b0f288, yet the bot said
"integ runs ..., which does not contain 8b0f288": #244's unmerged head was
compared too and its "not included" sank #243's "included". Ram saw the fix
working on integ the whole time.
"""

from __future__ import annotations

import pytest

from src.app import deploy_check
from src.app.build_targets import build_targets
from src.app.cherry_pick import diff_files, find_in_build, names_pr, same_change
from src.app.deploy_state import read_deploy_state
from src.app.services.uat_runs import _build_for

REPO = "skyslope/files-api"
MERGE = "8b0f28869bf7a04c2451938fe997b1c279161124"
TITLE = "SK-3031 fix: shared-file users get a 500 when filtering files by type or document count"
PR243 = {"repository": REPO, "number": 243, "url": "https://github.com/skyslope/files-api/pull/243",
         "status": "MERGED", "merge_commit_sha": MERGE, "head_sha": "d4e3561f6bab999522620604e566a443fea153c3",
         "title": TITLE, "ticket_keys": ["SK-3031"], "merged_at": "2026-11-06T20:03:23Z"}
PR244 = {"repository": REPO, "number": 244, "url": "https://github.com/skyslope/files-api/pull/244",
         "status": "DECLINED", "merge_commit_sha": "10ff8d3a90f30e4a2f33e690b0cb532c63bed42f",
         "head_sha": "d8d5994ccf5898ad8c22b90c48674cceb1a9d2e4",
         "title": "SK-3031 prod hotfix (v2.49.x): stop the 500 when shared-file users filter files by type",
         "ticket_keys": ["SK-3031"]}
SOURCE = "skyslope/skyslope-deployments/files-api/integ/values.yaml"
SOURCES = {REPO: {"integ": SOURCE}}
FIX_DIFF = (
    "diff --git a/src/Files.Api/Controllers/FilesController.cs b/src/Files.Api/Controllers/FilesController.cs\n"
    "index 1111111..2222222 100644\n"
    "--- a/src/Files.Api/Controllers/FilesController.cs\n"
    "+++ b/src/Files.Api/Controllers/FilesController.cs\n"
    "@@ -40,7 +40,8 @@ public class FilesController\n"
    "     var query = BuildQuery(filter);\n"
    "-    var type = filter.RepresentationType.Value;\n"
    "+    var type = filter.RepresentationType ?? RepresentationType.Any;\n"
    "+    if (filter.DocumentCount is null) query = query.WithoutCount();\n"
    "     return Ok(await _files.Search(query, type));\n"
)


def _values(tag):
    return f"files-api:\n  image:\n    tag: {tag}\n"


class FakeGitHub:
    def __init__(self, tag, compares, details=None, diffs=None):
        self.tag, self.compares = tag, compares
        self.details, self.diffs = details or {}, diffs or {}
        self.compared, self.detailed = [], []

    async def fetch_files_at_ref(self, repo, ref, paths):
        return {p: _values(self.tag) for p in paths}

    async def compare_commits(self, repo, base, head):
        self.compared.append(base)
        return self.compares.get((base, head))

    async def compare_detail(self, repo, base, head):
        self.detailed.append((base, head))
        return self.details.get((base, head))

    async def commit_diff(self, repo, sha):
        return self.diffs.get(sha)


async def _check(gh, prs=(PR243, PR244)):
    """What waiting_for_build and the sign-off deploy check both read."""
    prs = list(prs)
    state = await read_deploy_state(gh, prs, SOURCES)
    gate_prs = [p for p in prs if p["status"] != "DECLINED"]  # read_ticket_builds drops declined
    targets = build_targets(gate_prs, None, state, ())
    builds = {"targets": targets, "builds": [_build_for(t, gate_prs) for t in targets]}
    return builds["builds"][0], deploy_check.evaluate(builds, "uat", ["integ"])


def _release(commits, files, ahead=None, complete=True):
    return {"status": "diverged", "ahead_by": ahead if ahead is not None else len(commits), "behind_by": 4,
            "commits": commits, "files": files, "commits_complete": complete, "files_complete": True}


@pytest.mark.asyncio
async def test_sk3031_a_declined_backport_no_longer_hides_the_deployed_fix():
    gh = FakeGitHub("dev-3e23192", {(MERGE, "3e23192"): {"status": "ahead", "ahead_by": 33, "behind_by": 0}})
    build, check = await _check(gh)
    assert gh.compared == [MERGE]  # #244 is never read: it was never merged
    assert build["status"] == "included"
    assert check["status"] == "ok" and check["lines"] == []


@pytest.mark.asyncio
async def test_sk3031_cherry_picked_onto_a_release_branch_reads_as_deployed():
    """A release build cut before the merge, with the fix cherry-picked on."""
    gh = FakeGitHub(
        "releasev2.55.2-6c30f9a", {(MERGE, "6c30f9a"): {"status": "diverged", "ahead_by": 3, "behind_by": 9}},
        details={(MERGE, "6c30f9a"): _release(
            [{"sha": "aa11111", "message": "release v2.55.2"},
             {"sha": "bb22222", "message": f"{TITLE} (#243)\n\n(cherry picked from commit {MERGE})"},
             {"sha": "6c30f9a", "message": "AP-4398: Fetch envelope history only for the returned page (#252)"}],
            [])})
    build, check = await _check(gh)
    assert build["status"] == "included"
    assert "cherry-picked: build commit bb22222 names #243" in build["detail"]
    assert check["status"] == "ok"
    assert any("on integ under another commit" in n for n in check["notes"])


@pytest.mark.asyncio
async def test_a_cherry_pick_note_naming_the_merge_commit_is_enough():
    det = _release([{"sha": "cc33333", "message": f"Fix shared filter\n\n(cherry picked from commit {MERGE[:12]})"}], [])
    gh = FakeGitHub("rel-cc33333", {}, details={(MERGE, "cc33333"): det})
    included, detail = await find_in_build(gh, REPO, PR243, MERGE, "cc33333")
    assert included is True and "cherry-picked from 8b0f288" in detail


@pytest.mark.asyncio
async def test_a_commit_naming_the_ticket_counts_only_when_git_patch_id_matches():
    picked = FIX_DIFF.replace("index 1111111..2222222", "index 3333333..4444444").replace("@@ -40,7 +40,8 @@",
                                                                                            "@@ -52,7 +52,8 @@")
    det = _release([{"sha": "dd44444", "message": "Hotfix SK-3031 for the release"}], [])
    gh = FakeGitHub("x", {}, details={(MERGE, "dd44444"): det}, diffs={MERGE: FIX_DIFF, "dd44444": picked})
    included, detail = await find_in_build(gh, REPO, PR243, MERGE, "dd44444")
    assert included is True and "same patch (git patch-id)" in detail
    # Same ticket, different change: not the fix, and with the fix's file
    # untouched by the build, really missing.
    other = FIX_DIFF.replace("RepresentationType.Any", "RepresentationType.None").replace(
        "src/Files.Api/Controllers/FilesController.cs", "src/Files.Api/Other.cs")
    gh = FakeGitHub("x", {}, details={(MERGE, "dd44444"): {**det, "files": [{"filename": "src/Files.Api/Other.cs",
                                                                              "patch": "+x"}]}},
                    diffs={MERGE: FIX_DIFF, "dd44444": other})
    included, detail = await find_in_build(gh, REPO, PR243, MERGE, "dd44444")
    assert included is False and "no commit names #243" in detail


@pytest.mark.asyncio
async def test_the_same_lines_in_the_build_count_as_the_same_change():
    path = "src/Files.Api/Controllers/FilesController.cs"
    patch = ("@@ -40,7 +40,9 @@\n+    // reworded backport\n"
             "+    var type = filter.RepresentationType ?? RepresentationType.Any;\n"
             "+    if (filter.DocumentCount is null) query = query.WithoutCount();\n")
    det = _release([{"sha": "ee55555", "message": "backport filter fix"}], [{"filename": path, "patch": patch}])
    gh = FakeGitHub("x", {}, details={(MERGE, "ee55555"): det}, diffs={MERGE: FIX_DIFF})
    included, detail = await find_in_build(gh, REPO, PR243, MERGE, "ee55555")
    assert included is True and detail.startswith("same change: every line the fix adds")


@pytest.mark.asyncio
async def test_partial_evidence_is_couldnt_confirm_never_missing():
    path = "src/Files.Api/Controllers/FilesController.cs"
    patch = "@@ -40,7 +40,8 @@\n+    var type = filter.RepresentationType ?? RepresentationType.Any;\n"
    gh = FakeGitHub(
        "releasev9-ff66666", {(MERGE, "ff66666"): {"status": "diverged", "ahead_by": 1, "behind_by": 2}},
        details={(MERGE, "ff66666"): _release([{"sha": "ff66666", "message": "rework filters"}],
                                              [{"filename": path, "patch": patch}])},
        diffs={MERGE: FIX_DIFF})
    build, check = await _check(gh)
    assert build["status"] == "unverifiable"
    assert check["status"] == "unconfirmed"
    assert check["lines"][0].startswith("couldn't confirm deploy of files-api fix 8b0f288 on integ: "
                                        "#243: couldn't confirm a cherry-pick")
    assert not any("is not on integ" in ln for ln in check["lines"])


@pytest.mark.asyncio
async def test_failed_reads_are_couldnt_confirm():
    gh = FakeGitHub("releasev9-ff66666", {(MERGE, "ff66666"): {"status": "diverged", "ahead_by": 1, "behind_by": 2}})
    build, check = await _check(gh)  # compare detail answers None
    assert build["status"] == "unverifiable" and check["status"] == "unconfirmed"
    # Commits listed, but the fix's diff unreadable.
    det = _release([{"sha": "ab12345", "message": "unrelated"}], [])
    gh = FakeGitHub("x", {}, details={(MERGE, "ab12345"): det})
    included, detail = await find_in_build(gh, REPO, PR243, MERGE, "ab12345")
    assert included is None and "diff could not be read" in detail
    # A cut-short commit list cannot prove the fix is absent.
    det = _release([{"sha": "ab12345", "message": "unrelated"}], [], ahead=400, complete=False)
    gh = FakeGitHub("x", {}, details={(MERGE, "ab12345"): det}, diffs={MERGE: FIX_DIFF})
    included, detail = await find_in_build(gh, REPO, PR243, MERGE, "ab12345")
    assert included is None and "only part of the build's commits" in detail


@pytest.mark.asyncio
async def test_a_release_line_without_the_fix_is_still_missing():
    gh = FakeGitHub(
        "releasev2.54.0-0a0a0a0", {(MERGE, "0a0a0a0"): {"status": "diverged", "ahead_by": 2, "behind_by": 30}},
        details={(MERGE, "0a0a0a0"): _release(
            [{"sha": "1b1b1b1", "message": "AP-1 bump"}, {"sha": "0a0a0a0", "message": "AP-2 copy (#250)"}],
            [{"filename": "web/copy.json", "patch": "+x"}])},
        diffs={MERGE: FIX_DIFF})
    build, check = await _check(gh)
    assert build["status"] == "not_included"
    assert check["status"] == "warning"
    assert check["lines"] == ["files-api fix 8b0f288 is not on integ (integ runs releasev2.54.0-0a0a0a0)"]


def test_names_pr_needs_the_number_as_a_reference():
    assert names_pr("Fix (#243)", PR243) == "names #243"
    assert names_pr("Fix (#2431)", PR243) is None
    assert names_pr("see skyslope/other#243", PR243) is None


def test_diff_files_reads_added_lines():
    assert diff_files(FIX_DIFF) == {"src/Files.Api/Controllers/FilesController.cs": [
        "    var type = filter.RepresentationType ?? RepresentationType.Any;",
        "    if (filter.DocumentCount is null) query = query.WithoutCount();"]}
    assert same_change({"a.cs": ["x = 1;"]}, [{"filename": "b.cs", "patch": "+y"}])[0] is False
