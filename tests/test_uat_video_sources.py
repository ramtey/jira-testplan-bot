"""uat_video.sources() with web-record.sh's evidence rules (n26).

web-record.sh never overwrites: a rerun of X.mp4 lands as X-<stamp>.mp4, and a
take whose build changed mid-recording (exit 6) is kept with an image.json
verdict of "changed". Neither the superseded take nor the wrong-build take may
reach the published walkthrough.
"""

from __future__ import annotations

import json
import os

from src.app.services import uat_video


def _mp4(path, verdict=None, mtime=None):
    path.write_bytes(b"mp4")
    if verdict:
        path.with_name(path.name + ".image.json").write_text(json.dumps({"verdict": verdict}))
    if mtime:
        os.utime(path, (mtime, mtime))
    return path


def test_a_rerun_supersedes_the_earlier_take(tmp_path):
    _mp4(tmp_path / "01-sk1-walkthrough.mp4", "unchanged")
    _mp4(tmp_path / "01-sk1-walkthrough-20261214T101500Z.mp4", "unchanged")
    _mp4(tmp_path / "01-sk1-walkthrough-20261214T101500Z-2.mp4", "unchanged")
    _mp4(tmp_path / "02-sk1-walkthrough-part2.mp4")
    assert [p.name for p in uat_video.sources(str(tmp_path))] == [
        "01-sk1-walkthrough-20261214T101500Z-2.mp4", "02-sk1-walkthrough-part2.mp4"]


def test_a_wrong_build_take_is_left_out(tmp_path):
    _mp4(tmp_path / "01-sk1-walkthrough.mp4", "changed")
    assert uat_video.sources(str(tmp_path)) == []
    _mp4(tmp_path / "01-sk1-walkthrough-20261214T101500Z.mp4", "could not read")
    assert [p.name for p in uat_video.sources(str(tmp_path))] == ["01-sk1-walkthrough-20261214T101500Z.mp4"]


def test_the_newest_good_narration_wins(tmp_path):
    _mp4(tmp_path / "01-sk1-walkthrough.mp4", "changed")
    _mp4(tmp_path / "01-sk1-walkthrough-narrated.mp4", mtime=1_000)  # cut from the wrong-build take
    _mp4(tmp_path / "01-sk1-walkthrough-20261214T101500Z.mp4", "unchanged")
    _mp4(tmp_path / "01-sk1-walkthrough-20261214T101500Z-narrated.mp4", mtime=2_000)
    assert [p.name for p in uat_video.sources(str(tmp_path))] == ["01-sk1-walkthrough-20261214T101500Z-narrated.mp4"]
