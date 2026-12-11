"""n16 step 1: post a ticket's stored Swarm handoff into Ram's Swarm DM, gated.

Reads only, unless --send and SWARM_AUTOSEND_ENABLED are both set. The DM's
newest messages are read through a headless ``claude -p`` with the Slack
connector (read tool only, writes denied) for Swarm's ⏳ marker.

Usage:
    PYTHONPATH=src .venv/bin/python scripts/swarm_autosend.py SK-1234 --dry-run
    PYTHONPATH=src .venv/bin/python scripts/swarm_autosend.py SK-1234 --dry-run --channel D0... --no-slack-read
    PYTHONPATH=src .venv/bin/python scripts/swarm_autosend.py SK-1234 --send     # flag-gated

Exit codes: 0 would send / sent, 3 a gate failed, 4 send refused or failed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.app.config import settings  # noqa: E402
from src.app.db.mongo import get_db  # noqa: E402
from src.app.services import swarm_autosend  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("ticket")
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="print the gates and the exact messages")
    mode.add_argument("--send", action="store_true", help="post it (needs SWARM_AUTOSEND_ENABLED)")
    ap.add_argument("--channel", help="override SWARM_SLACK_CHANNEL for this call")
    ap.add_argument("--no-slack-read", action="store_true", help="skip the DM read (the marker gate fails)")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    if a.channel:
        settings.swarm_slack_channel = a.channel
    channel = settings.swarm_slack_channel
    read = None if a.no_slack_read or not channel else swarm_autosend.read_dm(channel, cwd=REPO)
    db = get_db()
    prep = await swarm_autosend.prepare(db, a.ticket, slack_read=read)
    if read is not None:
        prep["slack_read"] = {k: read.get(k) for k in ("ok", "error", "_cost_usd", "_permission_denials")}
    print(json.dumps(prep, default=str, indent=1, ensure_ascii=False) if a.json else swarm_autosend.render(prep))
    if a.dry_run:
        return 0 if prep["sendable"] else 3
    try:
        out = await swarm_autosend.send(db, prep, cwd=REPO)
    except RuntimeError as e:
        print(f"Not sent: {e}")
        return 4
    print(json.dumps(out, default=str))
    return 0 if out.get("sent") else 4


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
