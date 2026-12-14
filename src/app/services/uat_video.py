"""A UAT run's walkthrough video: shrink it, then publish it where the team watches.

The runner leaves raw simulator or browser recordings in the run's evidence
directory, often in parts and far over Jira's attachment cap (run 27 left
46 MB + 177 MB). The parts are joined and re-encoded with ffmpeg for review
(~1 MB per 90 s). On approval the result is published to the host named by
``UAT_VIDEO_HOST``:

* ``jira`` (default): attached to the ticket. Works on any machine, no setup.
* ``drive_folder``: copied into a folder that Google Drive for desktop syncs
  (``UAT_VIDEO_DRIVE_DIR``); the comment carries the Drive link, which plays
  in the browser like a Loom. Needs the Drive app signed in on the machine
  that approves.

If the chosen host fails, the video falls back to a Jira attachment and the
comment says why, so a video is never dropped without a word.

MOVING MACHINES (Mac mini, hosted hub): the host is the only thing to change.
A machine without the Drive app either signs one in or sets
``UAT_VIDEO_HOST=jira``. A server needs a host that does not depend on a
desktop app: a Drive API host with a Google service account (ask IT), or the
hub serving the file itself behind SkySlope login. Add it here as one more
``_publish_<host>`` function; the comment and tracker shapes stay the same.
Loom has no upload API (see the Loom note in docs/design/uat-loop.md), so a
Loom host would mean a browser agent; build it only if someone asks.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import tempfile
from pathlib import Path
from weakref import WeakValueDictionary

from ..attachment_types import MAX_ATTACHMENT_BYTES
from ..config import settings

logger = logging.getLogger(__name__)

VIDEO_HOSTS = ("jira", "drive_folder")
FINAL_NAME = "walkthrough-final.mp4"
DRIVE_ID_XATTR = "com.google.drivefs.item-id#S"
_FFMPEG_TIMEOUT_S = 600
_PREPARE_LOCKS: WeakValueDictionary[Path, asyncio.Lock] = WeakValueDictionary()


class VideoError(RuntimeError):
    """The video could not be prepared or published."""


# web-record.sh never overwrites: a rerun of X.mp4 is X-<YYYYmmddTHHMMSSZ>[-N].mp4.
_RERUN_STAMP = re.compile(r"-(\d{8}T\d{6}Z)(?:-(\d+))?$")


def _wrong_build(video: Path) -> bool:
    """True when web-record.sh saw the build change during this take (exit 6).

    The verdict sits in ``<take>.mp4.image.json``; a narrated cut is judged by
    the take it was cut from (its name minus ``-narrated``).
    """
    raw = video.with_name(video.name.replace("-narrated", ""))
    for candidate in {video, raw}:
        try:
            verdict = json.loads(candidate.with_name(candidate.name + ".image.json").read_text()).get("verdict")
        except (OSError, ValueError, AttributeError):
            continue
        if verdict == "changed":
            return True
    return False


def _latest_takes(videos: list[Path]) -> list[Path]:
    """Keep only the newest take of each name: X.mp4 is superseded by X-<stamp>.mp4."""
    newest: dict[str, tuple[tuple[str, int], Path]] = {}
    for video in videos:
        stem = video.stem.replace("-narrated", "")
        m = _RERUN_STAMP.search(stem)
        base = (stem[:m.start()] if m else stem) + ("-narrated" if "-narrated" in video.stem else "")
        rank = (m.group(1), int(m.group(2) or 1)) if m else ("", 0)
        if base not in newest or rank > newest[base][0]:
            newest[base] = (rank, video)
    return sorted(v for _, v in newest.values())


def sources(evidence_dir: str | None) -> list[Path]:
    """The recordings a run's video is made from, in order.

    A narrated cut, when there is one, is already the finished video. Otherwise
    every raw ``*walkthrough*.mp4`` part is used, in file-name order (the
    runner numbers its files). A take superseded by a timestamped rerun, and a
    take whose build changed mid-recording (web-record.sh exit 6), are left out.
    """
    if not evidence_dir:
        return []
    root = Path(evidence_dir).expanduser()
    if not root.is_dir():
        return []
    videos = sorted(p for p in root.glob("*.mp4") if "walkthrough" in p.name and p.name != FINAL_NAME
                    and "-bug-" not in p.name.lower() and "\n" not in p.name and "\r" not in p.name
                    and not p.is_symlink() and p.is_file() and not _wrong_build(p))
    videos = _latest_takes(videos)
    narrated = sorted((p for p in videos if "narrated" in p.name), key=lambda p: (p.stat().st_mtime, p.name))
    return narrated[-1:] if narrated else videos


# A narrated walkthrough older than this is from an earlier pass, not this one.
LOCAL_MAX_AGE_DAYS = 14


def find_local_walkthrough(ticket_key: str, *, max_age_days: int = LOCAL_MAX_AGE_DAYS) -> Path | None:
    """The folder holding the ticket's newest narrated walkthrough, or None.

    Looks in the ticket's evidence folder (``~/uat-walkthroughs/sk<number>``)
    and its ``run-*`` folders for a ``*walkthrough*narrated*.mp4`` (never a
    bug video) changed in the last `max_age_days`. Used by pass-to-UAT so a
    walkthrough recorded by hand or by an unapproved run still reaches the
    ticket (audit 2026-11-30: no headless run was ever approved, so no video
    ever did).
    """
    import time

    root = Path(settings.uat_evidence_root).expanduser() / ticket_key.strip().lower().replace("-", "")
    if not root.is_dir():
        return None
    cutoff = time.time() - max_age_days * 86400
    best: tuple[float, Path] | None = None
    for folder in [root, *sorted(p for p in root.glob("run-*") if p.is_dir())]:
        for video in folder.glob("*.mp4"):
            name = video.name.lower()
            if "walkthrough" not in name or "narrated" not in name or "bug" in name or _wrong_build(video):
                continue
            mtime = video.stat().st_mtime
            if mtime >= cutoff and (best is None or mtime > best[0]):
                best = (mtime, folder)
    return best[1] if best else None


def plan(evidence_dir: str | None) -> dict | None:
    """What the review panel shows before approval: the parts and the host."""
    parts = sources(evidence_dir)
    if not parts:
        return None
    return {"name": FINAL_NAME, "parts": [p.name for p in parts],
            "raw_bytes": sum(p.stat().st_size for p in parts), "host": host()}


def host() -> str:
    h = (settings.uat_video_host or "jira").strip().lower()
    return h if h in VIDEO_HOSTS else "jira"


async def _run(*cmd: str, timeout: float) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return -1, f"timed out after {timeout:.0f}s"
    except asyncio.CancelledError:
        if proc.returncode is None:
            proc.kill()
        await proc.wait()
        raise
    return proc.returncode, (out + err).decode(errors="replace")


async def prepare(evidence_dir: str) -> Path:
    """Join and shrink the run's recordings into ``walkthrough-final.mp4``.

    Reuses an existing output newer than every part, so a retried approval
    does not re-encode. Raises VideoError with ffmpeg's last lines on failure.
    """
    root = Path(evidence_dir).expanduser().resolve()
    lock = _PREPARE_LOCKS.setdefault(root, asyncio.Lock())
    async with lock:
        return await _prepare(root)


async def prepare_for_review(run_id: int, evidence_dir: str) -> None:
    try:
        await prepare(evidence_dir)
    except (VideoError, OSError) as exc:
        logger.warning("UAT run %s: walkthrough unavailable: %s", run_id, exc)


async def _prepare(root: Path) -> Path:
    parts = sources(str(root))
    if not parts:
        raise VideoError("no walkthrough recording in the evidence folder")
    out = root / FINAL_NAME
    if not out.is_symlink() and out.is_file() and out.stat().st_mtime >= max(p.stat().st_mtime for p in parts):
        return out
    ffmpeg = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
    if not Path(ffmpeg).exists():
        raise VideoError("ffmpeg is not installed on this machine")
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        listing = Path(tmp) / "parts.txt"
        escaped = [p.as_posix().replace("'", "'\\''") for p in parts]
        listing.write_text("".join(f"file '{path}'\n" for path in escaped))
        partial = Path(tmp) / FINAL_NAME
        # The recipe from the screen-recording work: 30 fps, long side at most
        # 1280, H.264 CRF 28, a silent AAC track (simulator recordings have no
        # audio, and players treat a missing track inconsistently).
        scale = ("scale='if(gt(iw,ih),min(1280,iw),-2)':'if(gt(iw,ih),-2,min(1280,ih))',fps=30")
        # Narrated cuts are already the single selected input. Preserve
        # their narration; raw simulator/browser captures get silent AAC.
        audio = ("-map", "0:a?") if "narrated" in parts[0].name else (
            "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000", "-map", "1:a", "-shortest")
        code, log = await _run(
            ffmpeg, "-y", "-loglevel", "error",
            "-f", "concat", "-safe", "0", "-i", str(listing),
            *audio, "-map", "0:v", "-vf", scale,
            "-c:v", "libx264", "-crf", "28", "-preset", "medium", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "64k", "-movflags", "+faststart", str(partial),
            timeout=_FFMPEG_TIMEOUT_S)
        if code != 0 or not partial.exists() or partial.stat().st_size == 0:
            tail = " ".join(log.strip().splitlines()[-3:])[:300]
            raise VideoError(f"ffmpeg could not make the video: {tail or f'exit {code}'}")
        os.replace(partial, out)
    return out


async def _drive_id(path: Path, wait_s: float) -> str | None:
    """The Drive file id Drive for desktop puts on a synced file, once it has one."""
    deadline = asyncio.get_running_loop().time() + wait_s
    while True:
        code, out = await _run("xattr", "-p", DRIVE_ID_XATTR, str(path), timeout=10)
        if code == 0 and out.strip():
            return out.strip()
        if asyncio.get_running_loop().time() >= deadline:
            return None
        await asyncio.sleep(2)


async def _publish_drive_folder(video: Path, *, ticket_key: str, run_id: int, label: str | None = None) -> dict:
    folder = Path(settings.uat_video_drive_dir or "").expanduser()
    if not settings.uat_video_drive_dir or not folder.is_dir():
        raise VideoError(f"Drive folder not found: {settings.uat_video_drive_dir or 'UAT_VIDEO_DRIVE_DIR unset'}"
                         " (is Google Drive for desktop running and signed in?)")
    dest_dir = folder / ticket_key
    dest_dir.mkdir(exist_ok=True)
    dest = dest_dir / f"{label or f'run-{run_id}'}-walkthrough.mp4"
    shutil.copyfile(video, dest)
    file_id = await _drive_id(dest, settings.uat_video_drive_wait_s)
    if not file_id:
        raise VideoError(f"Drive gave no file id within {settings.uat_video_drive_wait_s}s "
                         "(Drive for desktop may be paused or offline)")
    return {"host": "drive_folder", "name": dest.name, "bytes": dest.stat().st_size,
            "link": f"https://drive.google.com/file/d/{file_id}/view", "drive_id": file_id}


async def _attach_to_jira(video: Path, *, jira, ticket_key: str) -> dict:
    size = video.stat().st_size
    if size > MAX_ATTACHMENT_BYTES:
        return {"host": "jira", "name": video.name, "bytes": size, "too_large": True}
    uploaded = await jira.upload_attachments(ticket_key, [(video.name, video.read_bytes(), "video/mp4")])
    return {"host": "jira", "name": video.name, "bytes": size,
            "attachment_id": str((uploaded or [{}])[0].get("id"))}


async def publish(evidence_dir: str | None, *, jira, ticket_key: str, run_id: int,
                  label: str | None = None) -> dict | None:
    """Prepare and publish the run's video. None when the run recorded none.

    Returns what the comment needs: ``link`` (Drive), ``attachment_id``
    (Jira), ``too_large``, or ``error`` when it could not be made at all; plus
    ``fallback_reason`` when the chosen host failed and Jira took the video.
    ``label`` names the Drive copy (default ``run-<run_id>``).
    A Jira upload error propagates, so the caller can stop and resume.
    """
    if not sources(evidence_dir):
        return None
    try:
        video = await prepare(evidence_dir)
    except VideoError as exc:
        logger.warning("UAT run %s: video not prepared: %s", run_id, exc)
        return {"host": host(), "error": str(exc)}
    fallback = None
    if host() == "drive_folder":
        try:
            return await _publish_drive_folder(video, ticket_key=ticket_key, run_id=run_id, label=label)
        except (VideoError, OSError) as exc:
            logger.warning("UAT run %s: Drive publish failed, attaching to Jira: %s", run_id, exc)
            fallback = str(exc)
    out = await _attach_to_jira(video, jira=jira, ticket_key=ticket_key)
    if fallback:
        out["fallback_reason"] = fallback
    return out
