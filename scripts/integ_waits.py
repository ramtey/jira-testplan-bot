"""Re-run h4's integ numbers from what the bot recorded (``integ_waits``).

Tickets entering In Testing, waits for a fix to reach integ with their hours
(from the In Testing move, read from Jira when the watcher saw it), and the
repos whose integ build could not be read. Read-only.

Usage:
    PYTHONPATH=src .venv/bin/python scripts/integ_waits.py --since 2026-12-11 [--until 2027-01-15] [--json]

Same numbers as ``GET /integ-waits``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.app.db.mongo import get_db  # noqa: E402
from src.app.services import integ_waits  # noqa: E402


def _day(v: str | None):
    return datetime.strptime(v, "%Y-%m-%d").replace(tzinfo=timezone.utc) if v else None


async def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--since", help="YYYY-MM-DD (UTC), by when the bot first saw the ticket in testing")
    ap.add_argument("--until", help="YYYY-MM-DD (UTC), exclusive")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    s = await integ_waits.summary(get_db(), since=_day(a.since), until=_day(a.until))
    print(json.dumps(s, default=str, indent=1) if a.json else integ_waits.render(s))


if __name__ == "__main__":
    asyncio.run(main())
