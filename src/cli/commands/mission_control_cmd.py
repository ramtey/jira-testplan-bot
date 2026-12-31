"""mission-control command (n82): one read-only dashboard over local QA telemetry.

Zero-LLM, zero network, no writes except the files you ask for. Reads the
quality scorecard, the integ canary state, the seeded-fixture board, the
Swarm PR radar, and the Director registry / next-cycle plan / two
allow-listed Slack bot config fields. Paths come from MISSION_CONTROL_*
settings.

    scripts/wt-cli.sh testplan mission-control
    ... mission-control --html ~/uat-walkthroughs/n82-mission-control/ --json-out ~/uat-walkthroughs/n82-mission-control/
    ... mission-control --json

Exit: 0 every panel read (whatever it says) · 1 one or more panels UNKNOWN
or STALE (the page and JSON are still written).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.table import Table
from rich.text import Text
from typing_extensions import Annotated

console = Console()

_STYLE = {"ok": "green", "attention": "yellow", "alert": "bold red", "partial": "yellow",
          "unknown": "magenta", "stale": "dim"}


def _target(path_opt: str, default_name: str) -> Path:
    p = Path(os.path.expanduser(path_opt))
    if p.is_dir() or path_opt.endswith("/"):
        p.mkdir(parents=True, exist_ok=True)
        return p / default_name
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def mission_control(
    html_out: Annotated[Optional[str], typer.Option("--html", help="Write the HTML dashboard here (file or directory)")] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Print the aggregate as JSON instead of the table")] = False,
    json_out: Annotated[Optional[str], typer.Option("--json-out", help="Also write the JSON here (file or directory)")] = None,
):
    """Read-only QA mission control: scorecard, integ canary, fixtures, Swarm radar, orchestration."""
    from ...app.config import settings
    from ...app.services import mission_control as svc

    agg = svc.build(svc.Paths.from_settings(settings))
    stamp = agg["generated_at"][:10]
    written = []
    if html_out:
        p = _target(html_out, f"mission-control-{stamp}.html")
        p.write_text(svc.render_html(agg, out_path=str(p)), encoding="utf-8")
        written.append(str(p))
    if json_out:
        p = _target(json_out, f"mission-control-{stamp}.json")
        p.write_text(json.dumps(agg, indent=2), encoding="utf-8")
        written.append(str(p))
    if as_json:
        typer.echo(json.dumps(agg, indent=2))
    else:
        console.print(Text(f"Mission control: {agg['pill']}", style=_STYLE.get(agg["status"], "")))
        t = Table(header_style="bold")
        for col in ("Panel", "Status", "Detail", "Source", "Age"):
            t.add_column(col, overflow="fold")
        for p in agg["panels"].values():
            src = p["source"] or {}
            t.add_row(Text(p["title"]), Text(p["pill"], style=_STYLE.get(p["status"], "")),
                      Text(p["reason"] or ""), Text(str(src.get("path") or "")), Text(str(src.get("age") or "")))
        console.print(t)
        console.print(Text(" · ".join(f"{k['label']} {k['display']}" for k in agg["kpis"])))
        for w in written:
            console.print(Text(f"wrote {w}"))
    if any(p["status"] in ("unknown", "stale") for p in agg["panels"].values()):
        raise typer.Exit(1)
