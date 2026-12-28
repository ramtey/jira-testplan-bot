"""n64: the impact dashboard counts a send-back to Backlog as a QA bounce.

Skunks turned the Backlog status on 2026-12-22, and a "not now" rejection out
of testing lands there. `--bounce-to` used to default to "In Progress,To Do",
which undercounted those bounces.
"""

from __future__ import annotations

import datetime as dt

from scripts import impact_metrics as im

REQUIRED = ["--out", "/tmp/x", "--project", "SK", "--weekly-since", "2026-12-21",
            "--monthly-since", "2026-12", "--wait-since", "2026-12-01"]


def test_bounce_to_default_includes_backlog():
    args = im.build_parser().parse_args(REQUIRED)
    assert args.bounce_to == ["In Progress", "To Do", "Backlog"]
    assert args.bounce_from == ["In Testing", "Ready for UAT"]


def test_bounce_jql_asks_for_moves_to_backlog(monkeypatch):
    args = im.build_parser().parse_args(REQUIRED)
    jqls: list[str] = []
    monkeypatch.setattr(im, "_count", lambda jira, jql: jqls.append(jql) or 0)
    im._period_counts(None, "SK", "In Testing", args.bounce_from, args.bounce_to,
                      dt.date(2026, 12, 21), dt.date(2026, 12, 28))
    bounce = next(j for j in jqls if "CHANGED FROM" in j)
    for src in ("In Testing", "Ready for UAT"):
        assert f'status CHANGED FROM "{src}" TO "Backlog" DURING ("2026-12-21", "2026-12-27")' in bounce
