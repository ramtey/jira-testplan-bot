"""n48: sprint mode comes from a sprint running NOW, not from sprint history.

Skunks moves from Scrum to Kanban on 2027-01-04. The old probe
(`project = X AND sprint is not EMPTY`) stays True forever on a migrated
project because closed-sprint tickets keep their sprint values, so every badge
got `AND sprint in openSprints()` (→ 0) and every row was muted as backlog.

These tests drive `JiraClient` against a fake Jira (agile board + sprint
endpoints, JQL search, approximate count) through every caller:
`count_project_issues_by_status`, `search_project_issues` and
`list_project_statuses`. n64 (2026-12-28) added SK's live shape: Scrum 208 + Kanban
1622 side by side, 1622's Backlog column, and its "does not support sprints" 400.
"""

from __future__ import annotations

import json as _json
from contextlib import asynccontextmanager
from unittest.mock import patch

import pytest

from src.app import jira_client as jc
from src.app.jira_client import JiraClient, SprintMode, choose_board

SCRUM, KANBAN = 208, 1617
SK_KANBAN = 1622

ACTIVE = {"id": 14185, "name": "Sprint 25", "state": "active"}
CLOSED = {"id": 14137, "name": "Sprint 24", "state": "closed"}
FUTURE = {"id": 13972, "name": "Holding Spot", "state": "future"}


class _Resp:
    def __init__(self, status_code: int, payload: dict | None = None):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = _json.dumps(self._payload)

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class FakeJira:
    """A project with some boards, sprints and tickets.

    `boards`: list of (id, type). `active_boards`: board ids with an active
    sprint. `issues`: (key, [sprint objects]) rows returned for any status.
    `in_open_sprint`: answer to `project = X AND sprint in openSprints()`.
    """

    def __init__(self, *, boards=(), active_boards=(), issues=(), in_open_sprint=False,
                 board_status=200, sprint_status=200, project="SK", columns=None, statuses=None):
        self.columns = dict(columns or {})
        self.statuses = statuses
        self.boards = list(boards)
        self.active_boards = set(active_boards)
        self.issues = list(issues)
        self.in_open_sprint = in_open_sprint
        self.board_status = board_status
        self.sprint_status = sprint_status
        self.project = project
        self.gets: list[tuple[str, dict]] = []
        self.jqls: list[str] = []
        self.count_jqls: list[str] = []

    async def get(self, url, headers=None, params=None):
        self.gets.append((url, dict(params or {})))
        if url.endswith("/rest/agile/1.0/board"):
            if self.board_status != 200:
                return _Resp(self.board_status)
            return _Resp(200, {"values": [
                {"id": bid, "type": typ, "name": f"{typ} {bid}",
                 "location": {"projectKey": self.project}}
                for bid, typ in self.boards
            ]})
        if url.endswith("/sprint"):
            bid = int(url.rsplit("/", 2)[-2])
            assert (params or {}).get("state") == "active", "only active sprints count"
            if dict(self.boards).get(bid) == "kanban":
                # Live answer from board 1622 (2026-12-22).
                return _Resp(400, {"errorMessages": ["The board does not support sprints"]})
            if self.sprint_status != 200:
                return _Resp(self.sprint_status)
            return _Resp(200, {"values": [ACTIVE] if bid in self.active_boards else []})
        if url.endswith("/configuration"):
            bid = int(url.rsplit("/", 2)[-2])
            if bid in self.columns:
                return _Resp(200, {"columnConfig": {"columns": [
                    {"name": name, "statuses": [{"id": sid}]} for name, sid in self.columns[bid]
                ]}})
            cols = ["To Do", "Ready to Test"] if bid == KANBAN else ["To Do", "Code Review"]
            return _Resp(200, {"columnConfig": {"columns": [
                {"name": c, "statuses": [{"id": str(i)}]} for i, c in enumerate(cols)
            ]}})
        if url.endswith("/statuses"):
            if self.statuses is not None:
                return _Resp(200, [{"statuses": [
                    {"id": sid, "name": name, "statusCategory": {"key": cat}}
                    for sid, name, cat in self.statuses
                ]}])
            return _Resp(200, [{"statuses": [
                {"id": "0", "name": "To Do", "statusCategory": {"key": "new"}},
                {"id": "1", "name": "Ready to Test", "statusCategory": {"key": "indeterminate"}},
            ]}])
        raise AssertionError(f"unexpected GET {url}")

    async def post(self, url, headers=None, json=None):
        jql = json["jql"]
        assert "sprint is not EMPTY" not in jql, "history must never decide sprint mode"
        if url.endswith("/approximate-count"):
            self.count_jqls.append(jql)
            return _Resp(200, {"count": 3})
        self.jqls.append(jql)
        if jql.endswith("AND sprint in openSprints()") and "status" not in jql:
            return _Resp(200, {"issues": [{"key": "X-1"}] if self.in_open_sprint else []})
        return _Resp(200, {"issues": [
            {"key": key, "fields": {
                "summary": key, "issuetype": {"name": "Story"},
                "status": {"name": "Ready to Test", "statusCategory": {"key": "indeterminate"}},
                "customfield_10007": sprints,
            }}
            for key, sprints in self.issues
        ]})


@pytest.fixture
def fake(monkeypatch):
    holder: dict = {}

    @asynccontextmanager
    async def _client(*args, **kwargs):
        yield holder["jira"]

    monkeypatch.setattr(jc, "retrying_client", _client)

    def _use(jira: FakeJira) -> FakeJira:
        holder["jira"] = jira
        return jira

    return _use


HISTORY_ROWS = [
    ("SK-1", [CLOSED]),          # finished in an old sprint
    ("SK-2", None),              # never in a sprint
    ("SK-3", [CLOSED, FUTURE]),  # parked in a standing future sprint
]


async def _rows(jira_client: JiraClient) -> dict[str, bool | None]:
    rows = await jira_client.search_project_issues("SK", "Ready to Test")
    return {r.key: r.in_active_sprint for r in rows}


# ---------------------------------------------------------------- (a) Scrum


@pytest.mark.asyncio
async def test_active_scrum_project_filters_counts_and_mutes_backlog(fake):
    jira = fake(FakeJira(boards=[(SCRUM, "scrum")], active_boards=[SCRUM],
                         issues=[("SK-9", [CLOSED, ACTIVE])] + HISTORY_ROWS))
    c = JiraClient()

    assert await c.project_sprint_mode("SK") == SprintMode(SCRUM, True, "board")
    assert await c.count_project_issues_by_status("SK", ["Ready to Test"]) == {"Ready to Test": 3}
    assert jira.count_jqls == ['project = SK AND status = "Ready to Test" AND sprint in openSprints()']
    assert await _rows(c) == {"SK-9": True, "SK-1": False, "SK-2": False, "SK-3": False}


@pytest.mark.asyncio
async def test_skunks_today_active_sprint_wins_over_the_new_kanban_board(fake):
    """n64, SK until sprint 14185 is completed: Scrum board 208 runs the
    sprint while Kanban board 1622 already exists. Sprint mode stays on, the
    badge counts only the sprint, rows outside it are muted, and the rail keeps
    board 208's columns. The Kanban board is never asked for sprints."""
    jira = fake(FakeJira(boards=[(SCRUM, "scrum"), (SK_KANBAN, "kanban")], active_boards=[SCRUM],
                         issues=[("SK-9", [CLOSED, ACTIVE])] + HISTORY_ROWS, statuses=SK_STATUSES,
                         columns={SCRUM: SK_SCRUM_COLUMNS, SK_KANBAN: SK_KANBAN_COLUMNS}))
    c = JiraClient()

    assert await c.project_sprint_mode("SK") == SprintMode(SCRUM, True, "board")
    await c.count_project_issues_by_status("SK", ["Ready to Test"])
    assert jira.count_jqls == ['project = SK AND status = "Ready to Test" AND sprint in openSprints()']
    assert await _rows(c) == {"SK-9": True, "SK-1": False, "SK-2": False, "SK-3": False}
    assert [s["name"] for s in await c.list_project_statuses("SK")] == [
        "To Do", "In Progress", "Ready To Test", "In Testing"]
    sprint_reads = [u for u, _ in jira.gets if u.endswith("/sprint")]
    assert sprint_reads and all(f"/board/{SCRUM}/" in u for u in sprint_reads)


# --------------------------------------------------------------- (b) Kanban


@pytest.mark.asyncio
async def test_pure_kanban_project_has_no_filter_and_no_muting(fake):
    jira = fake(FakeJira(boards=[(KANBAN, "kanban")], issues=[("SK-2", None)]))
    c = JiraClient()

    assert await c.project_sprint_mode("SK") == SprintMode(KANBAN, False, "board")
    await c.count_project_issues_by_status("SK", ["Ready to Test"])
    assert jira.count_jqls == ['project = SK AND status = "Ready to Test"']
    assert await _rows(c) == {"SK-2": None}
    # A Kanban-only project needs no sprint read at all.
    assert not [u for u, _ in jira.gets if u.endswith("/sprint")]


# Board 1622's live columns (2026-12-22): Backlog first, category new.
SK_STATUSES = [
    ("10720", "Backlog", "new"), ("1", "To Do", "new"), ("3", "In Progress", "indeterminate"),
    ("10500", "Ready for Code Reveiw", "indeterminate"), ("10600", "Ready To Test", "indeterminate"),
    ("10601", "In Testing", "indeterminate"), ("10602", "Ready for UAT", "indeterminate"),
    ("10603", "Ready for Release", "indeterminate"), ("11273", "Waiting on Release", "new"),
    ("10001", "Done", "done"), ("6", "Closed", "done"),
]
SK_SCRUM_COLUMNS = [("To Do", "1"), ("In Progress", "3"), ("Ready to Test", "10600"),
                    ("In Testing", "10601")]
SK_KANBAN_COLUMNS = [
    ("Backlog", "10720"), ("To Do", "1"), ("In Progress", "3"), ("Code Review", "10500"),
    ("Ready to Test", "10600"), ("In Testing", "10601"), ("Ready for UAT", "10602"),
    ("Done", "10001"), ("Done", "6"), ("Done", "10603"),
]


@pytest.mark.asyncio
async def test_kanban_board_1622_backlog_column_comes_first_and_sprint_api_is_never_needed(fake):
    """SK as pure Kanban: board 1622 answers 400 "does not support sprints",
    so the bot must never ask it. Sprint mode is off and cached (not an error
    re-read every call), nothing is muted, counts are unfiltered, and the rail
    lists board 1622's columns with Backlog (category new) first. Backlog's
    category is what keeps it out of the badges (JiraBrowser + statusBadges)."""
    jira = fake(FakeJira(boards=[(SK_KANBAN, "kanban")], issues=[("SK-2", None), ("SK-3", [FUTURE])],
                         columns={SK_KANBAN: SK_KANBAN_COLUMNS}, statuses=SK_STATUSES))
    c = JiraClient()

    assert await c.project_sprint_mode("SK") == SprintMode(SK_KANBAN, False, "board")
    assert jc._sprint_mode_cache["SK"][1].source == "board", "a clean Kanban answer is cached"
    await c.count_project_issues_by_status("SK", ["Ready To Test"])
    assert jira.count_jqls == ['project = SK AND status = "Ready To Test"']
    assert await _rows(c) == {"SK-2": None, "SK-3": None}

    statuses = await c.list_project_statuses("SK")
    assert [(s["name"], s["status_category"]) for s in statuses] == [
        ("Backlog", "new"), ("To Do", "new"), ("In Progress", "indeterminate"),
        ("Ready for Code Reveiw", "indeterminate"), ("Ready To Test", "indeterminate"),
        ("In Testing", "indeterminate"), ("Ready for UAT", "indeterminate"),
        ("Done", "done"), ("Closed", "done"), ("Ready for Release", "indeterminate"),
    ]
    # Waiting on Release is in the workflow but on no column, so the rail hides it.
    assert "Waiting on Release" not in [s["name"] for s in statuses]
    assert not [u for u, _ in jira.gets if u.endswith("/sprint")]


# ------------------------------------------------------ (c) Scrum → Kanban


@pytest.mark.asyncio
async def test_migrated_project_with_old_scrum_board_left_behind(fake):
    """Skunks after 2027-01-04: a new Kanban board, the old Scrum board still
    there with closed history and standing future sprints, no active sprint."""
    jira = fake(FakeJira(boards=[(SCRUM, "scrum"), (KANBAN, "kanban")], issues=HISTORY_ROWS))
    c = JiraClient()

    assert await c.project_sprint_mode("SK") == SprintMode(KANBAN, False, "board")
    await c.count_project_issues_by_status("SK", ["Ready to Test"])
    assert jira.count_jqls == ['project = SK AND status = "Ready to Test"']
    assert await _rows(c) == {"SK-1": None, "SK-2": None, "SK-3": None}
    # The rail shows the Kanban board's columns, not the abandoned Scrum board's.
    statuses = await c.list_project_statuses("SK")
    assert [s["name"] for s in statuses] == ["To Do", "Ready to Test"]
    assert any(u.endswith(f"/board/{KANBAN}/configuration") for u, _ in jira.gets)


@pytest.mark.asyncio
async def test_migrated_project_on_its_old_scrum_board_only(fake):
    """The same move done by switching the old board's sprints off: one Scrum
    board, closed history, no active sprint → no filter, nothing muted."""
    jira = fake(FakeJira(boards=[(SCRUM, "scrum")], issues=HISTORY_ROWS))
    c = JiraClient()

    assert await c.project_sprint_mode("SK") == SprintMode(SCRUM, False, "board")
    await c.count_project_issues_by_status("SK", ["Ready to Test"])
    assert jira.count_jqls == ['project = SK AND status = "Ready to Test"']
    assert await _rows(c) == {"SK-1": None, "SK-2": None, "SK-3": None}


# ------------------------------------------------------- between sprints


@pytest.mark.asyncio
async def test_scrum_team_between_sprints_shows_everything_until_next_starts(fake):
    """Last sprint completed, next one created but not started: future sprints
    don't count, so nothing is muted (rather than everything muted) and the
    rail keeps the Scrum board's columns. Starting the sprint brings the
    filter back on the next read."""
    jira = fake(FakeJira(boards=[(SCRUM, "scrum")], issues=[("SK-5", [CLOSED, FUTURE])]))
    c = JiraClient()

    assert await c.project_sprint_mode("SK") == SprintMode(SCRUM, False, "board")
    assert await _rows(c) == {"SK-5": None}

    jira.active_boards = {SCRUM}
    jc.clear_sprint_mode_cache()
    assert (await c.project_sprint_mode("SK")).uses_sprints is True


@pytest.mark.asyncio
async def test_dual_board_project_running_a_sprint_keeps_scrum(fake):
    """ML today: a Kanban board AND a Scrum board with an active sprint. The
    running sprint wins, so nothing changes for it until that sprint ends."""
    fake(FakeJira(boards=[(198, "scrum"), (KANBAN, "kanban")], active_boards=[198], project="ML"))
    assert await JiraClient().project_sprint_mode("ML") == SprintMode(198, True, "board")


# --------------------------------------------------------------- caching


@pytest.mark.asyncio
async def test_cached_sprint_mode_expires_so_the_move_is_picked_up(fake, monkeypatch):
    """n64: sprint 14185 is completed mid-day on the same running backend.
    Inside the TTL the old answer stands (at most 10 minutes of stale muting);
    after it, the same client flips to Kanban: counts lose the sprint filter
    and no row stays muted. No restart, code or config change."""
    now = [1000.0]
    monkeypatch.setattr(jc.time, "monotonic", lambda: now[0])
    # SK today: both boards exist, 208 runs sprint 14185.
    jira = fake(FakeJira(boards=[(SCRUM, "scrum"), (SK_KANBAN, "kanban")], active_boards=[SCRUM],
                         issues=[("SK-9", [CLOSED, ACTIVE])] + HISTORY_ROWS))
    c = JiraClient()

    assert (await c.project_sprint_mode("SK")).uses_sprints is True
    reads = len(jira.gets)
    assert (await c.project_sprint_mode("SK")).uses_sprints is True
    assert len(jira.gets) == reads, "second read inside the TTL is served from cache"
    await c.count_project_issues_by_status("SK", ["Ready to Test"])
    assert await _rows(c) == {"SK-9": True, "SK-1": False, "SK-2": False, "SK-3": False}

    # Sprint completed: SK-9's sprint is now closed history too.
    jira.active_boards = set()
    jira.issues = [("SK-9", [CLOSED, {**ACTIVE, "state": "closed"}])] + HISTORY_ROWS
    now[0] += jc.SPRINT_MODE_TTL_S - 1
    assert (await c.project_sprint_mode("SK")).uses_sprints is True, "still inside the TTL"

    now[0] += 2
    assert await c.project_sprint_mode("SK") == SprintMode(SK_KANBAN, False, "board")
    jira.count_jqls.clear()
    await c.count_project_issues_by_status("SK", ["Ready to Test"])
    assert jira.count_jqls == ['project = SK AND status = "Ready to Test"']
    assert await _rows(c) == {"SK-9": None, "SK-1": None, "SK-2": None, "SK-3": None}


@pytest.mark.asyncio
async def test_failed_sprint_read_is_not_cached_and_means_no_filter(fake):
    jira = fake(FakeJira(boards=[(SCRUM, "scrum")], active_boards=[SCRUM], sprint_status=503))
    c = JiraClient()

    assert await c.project_sprint_mode("SK") == SprintMode(None, False, "error")
    jira.sprint_status = 200
    assert await c.project_sprint_mode("SK") == SprintMode(SCRUM, True, "board")


# ------------------------------------------------------- JQL fallback


@pytest.mark.asyncio
@pytest.mark.parametrize("in_open_sprint", [True, False])
async def test_no_agile_access_falls_back_to_open_sprint_jql(fake, in_open_sprint):
    jira = fake(FakeJira(board_status=403, in_open_sprint=in_open_sprint))
    c = JiraClient()

    assert await c.project_sprint_mode("SK") == SprintMode(None, in_open_sprint, "jql")
    assert jira.jqls == ["project = SK AND sprint in openSprints()"]


# ------------------------------------------------------ board choice


def test_choose_board_order():
    scrum_old = {"id": 10, "type": "scrum"}
    scrum_new = {"id": 20, "type": "scrum"}
    kanban = {"id": 15, "type": "kanban"}
    assert choose_board([scrum_old, kanban], set()) == (kanban, False)
    assert choose_board([scrum_old, kanban], {10}) == (scrum_old, True)
    assert choose_board([scrum_old, scrum_new], set()) == (scrum_new, False)
    assert choose_board([scrum_old, scrum_new], {10}) == (scrum_old, True)
    assert choose_board([], set()) == (None, False)
