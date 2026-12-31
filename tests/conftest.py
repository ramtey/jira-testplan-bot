"""Test-suite guard rails.

Why this file exists
--------------------
``get_db()`` resolves ``MONGODB_URI`` lazily, from the environment or ``.env``,
the first time anything asks for the database. Nothing in the test suite
overrode that, so any test that reached ``run_tracker`` — every test that calls
``plan_service.generate_single``, ``generate_multi`` or a Bug Lens route —
opened a connection to the *production* database and wrote real records to it.

That was not theoretical. By 2026-09-10 the production DB held 364 runs whose
only tickets were fixtures (``SK-1``, ``PROJ-1``, ``BUG-10``, …), and three
live tickets carried fake plan versions because the source-grounding tests use
their real keys: SK-2563 was on v10, SK-2700 on v3, SK-2609 on v4, almost all
of them zero-case plans written by a stub LLM in ~1.5s. Those records show up
in the version history a tester reads, and — worse — they satisfy the watcher's
``has_successful_test_plan`` never-regenerate guard, so a real ticket whose key
a test borrows silently stops getting unattended plans.

Using real ticket keys as fixtures is deliberate here: the tests are named
after the failures they pin down, and the docstrings are the record of what
went wrong. So the fix is not to rename the keys — it is to make it impossible
for a test to reach a real database at all.

How it works
------------
Every test runs with ``init_client`` replaced by a raiser and the cached client
cleared, so the first attempt to get the database fails loudly with
``ProductionDatabaseAccess`` instead of quietly connecting. Callers that
already document graceful degradation (``run_tracker`` returns a
``RunContext(run_id=None)`` and carries on) degrade exactly as they would with
the DB down, which is the behaviour under test anyway.

Note that Motor connects lazily — constructing a client performs no I/O — so
without this guard a misconfigured test would not fail at connect time but at
first *write*, which is far too late. Blocking ``init_client`` is what makes
the failure immediate.

A test that genuinely needs a database can opt out with
``@pytest.mark.database`` — and is then responsible for pointing at a scratch
database itself. Nothing does today.
"""
from __future__ import annotations

import pytest

from src.app.db import mongo as db_mongo
from src.app import github_client as gh_client


class ProductionDatabaseAccess(RuntimeError):
    """Raised when a test tries to open a real database connection."""


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "database: test may open a real database connection (opts out of the "
        "conftest guard; must point at a scratch DB itself)",
    )


@pytest.fixture(autouse=True)
def block_real_database(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch):
    if request.node.get_closest_marker("database"):
        return

    def _blocked(*args, **kwargs):
        raise ProductionDatabaseAccess(
            "a test tried to open a database connection. Tests must not touch "
            "MONGODB_URI — it points at a shared cluster. Stub the repository "
            "call, patch the module's get_db, or mark the test "
            "@pytest.mark.database and supply your own scratch DB."
        )

    # get_db() reads these as module globals at call time, so patching them here
    # reaches every module that did `from ... import get_db` at import time.
    monkeypatch.setattr(db_mongo, "init_client", _blocked)
    monkeypatch.setattr(db_mongo, "_db", None)
    monkeypatch.setattr(db_mongo, "_client", None)


@pytest.fixture(autouse=True)
def jira_token_already_confirmed(monkeypatch: pytest.MonkeyPatch):
    """Start every test with the Jira token vouched for.

    ``JiraClient._ensure_authenticated`` asks /myself when a search answer
    lacks Jira's ``x-aaccountid`` header (an anonymous answer, 2026-12-28).
    Hand-built stubs do not carry that header, and a confirm call would hit
    whatever the stub serves. Tests of the guard itself undo this with
    ``monkeypatch.setattr(jira_auth, "auth_recently_confirmed", lambda: False)``.
    """
    from src.app import jira_auth
    from src.app.config import settings

    monkeypatch.setattr(jira_auth, "auth_recently_confirmed", lambda: True)
    # CI has no .env. JiraClient refuses to send a request with no
    # credentials (it would run anonymously), so stubbed tests get
    # placeholders; the .invalid host can never resolve to a real Jira.
    for name, value in (("jira_url", "https://jira.example.invalid"),
                        ("jira_username", "qa-bot@example.invalid"),
                        ("jira_api_token", "placeholder-not-a-token")):
        if not getattr(settings, name, None):
            monkeypatch.setattr(settings, name, value)


class RealJiraAttachmentAccess(RuntimeError):
    """Raised when a test reaches a real Jira attachment endpoint."""


@pytest.fixture(autouse=True)
def block_real_jira_attachments(monkeypatch: pytest.MonkeyPatch):
    """Keep `post_comment`'s attachment calls off real tickets.

    Many tests build a real ``JiraClient`` and patch only the comment calls,
    and several use live keys (SK-2623, SK-2331). Posting an oversized plan
    uploads its full text as an attachment, and every plan post clears earlier
    copies of that file — a DELETE on a real ticket if left unpatched. These
    fail loudly instead; a test that needs them patches them on its instance,
    which takes precedence over the class attribute set here.
    """
    from src.app.jira_client import JiraClient

    def _blocked(name):
        async def _raise(self, *args, **kwargs):
            raise RealJiraAttachmentAccess(
                f"a test called JiraClient.{name} unpatched — it would reach a real "
                "Jira ticket. Patch it on the client instance."
            )
        return _raise

    for name in (
        "upload_attachments",
        "get_attachments",
        "delete_attachment",
        "download_attachment_text",
    ):
        monkeypatch.setattr(JiraClient, name, _blocked(name))


@pytest.fixture(autouse=True)
def no_desktop_notifications(monkeypatch: pytest.MonkeyPatch):
    """Keep every test off the real macOS notification centre.

    Auto-post alerts and the watcher's token alerts both go through
    ``queue_watcher.notify``, which shells out to terminal-notifier or
    osascript. A test that reaches it unpatched would pop a real banner on
    the developer's screen. Tests that assert on notifications replace
    ``notify`` itself, which this does not affect.
    """
    monkeypatch.setenv("WATCH_NOTIFY", "off")


@pytest.fixture(autouse=True)
def no_local_authz_targets(monkeypatch: pytest.MonkeyPatch, tmp_path):
    """Keep plan generation under test from reading the developer's real
    authz targets file (n38), so the Security exploratory list stays empty
    unless a test supplies one."""
    monkeypatch.setenv("AUTHZ_TARGETS_FILE", str(tmp_path / "no-authz-targets.yaml"))


@pytest.fixture(autouse=True)
def isolated_no_pr_alert_state(monkeypatch: pytest.MonkeyPatch, tmp_path):
    """Keep sweeps under test from reading or writing the real no-PR alert
    state in ~/.jira-testplan-bot, which the live watcher dedupes on."""
    from src.app.services import queue_watcher

    monkeypatch.setattr(queue_watcher, "NO_PR_ALERT_STATE_PATH", tmp_path / "no-pr-alerts.json")
    # Same for the token-health state: the live watcher reads it to decide
    # "working again" banners and whether a Jira refusal re-checks tokens, and
    # tests used to leave fake Jira/Claude failures in the real file.
    monkeypatch.setattr(queue_watcher, "TOKEN_STATE_PATH", tmp_path / "token-health.json")


@pytest.fixture(autouse=True)
def isolated_evidence_root(monkeypatch: pytest.MonkeyPatch, tmp_path):
    """Never read real walkthroughs under ~/uat-walkthroughs: pass-to-UAT now
    publishes a local narrated walkthrough when it finds one."""
    from src.app.config import settings

    root = tmp_path / "uat-walkthroughs"
    root.mkdir()
    monkeypatch.setattr(settings, "uat_evidence_root", str(root))


@pytest.fixture(autouse=True)
def fresh_sprint_mode_cache():
    """A project's sprint mode is cached in-process (n48); a mode one test's
    fake Jira produced must never answer for the next test."""
    from src.app.jira_client import clear_sprint_mode_cache

    clear_sprint_mode_cache()
    yield
    clear_sprint_mode_cache()


@pytest.fixture(autouse=True)
def no_live_vault(monkeypatch: pytest.MonkeyPatch, tmp_path):
    """A leg with a Vault login checks the Vault token first (vault_problem).
    Point that check at a stub that answers ok, so no test reaches the real
    vault-safe.sh or Vault; Vault tests replace the stub or _vault_check."""
    stub = tmp_path / "vault-safe-stub.sh"
    stub.write_text('#!/bin/sh\necho "vault $1: ok, ttl 8h00m (test stub)"\n')
    stub.chmod(0o755)
    monkeypatch.setenv("QA_RUNNER_VAULT_SAFE", str(stub))


@pytest.fixture
def enable_sk_workflow(monkeypatch: pytest.MonkeyPatch):
    """Opt the fixture project into the workflow routes' configured gate (d9f08fb)."""
    from src.app.config import settings

    monkeypatch.setattr(settings, "workflow_project_prefixes", ["SK"])


@pytest.fixture(autouse=True)
def no_watch_schedule(monkeypatch: pytest.MonkeyPatch):
    """Run every test as if the watcher had no active hours.

    ``.env`` may set WATCH_ACTIVE_DAYS / WATCH_ACTIVE_HOURS, and a suite that
    inherited them would pass on a weekday afternoon and fail at night.
    Schedule tests set their own.
    """
    from src.app.config import settings

    monkeypatch.setattr(settings, "watch_active_days", "")
    monkeypatch.setattr(settings, "watch_active_hours", "")


@pytest.fixture(autouse=True)
def reset_code_search_budget():
    """Give every test a fresh GitHub code-search budget.

    The limiter is deliberately process-wide — GitHub bills the quota to the
    token, not to a client object — which means without this the tenth search
    in a *session* starts blocking or raising inside whichever test happens to
    run tenth. Shared rate-limit state is per-process by design and per-test by
    necessity.
    """
    gh_client.reset_code_search_limiter()
    yield
    gh_client.reset_code_search_limiter()


class _NoopDatabase:
    """Stands in for the Motor database handle and does nothing.

    For route tests whose repository calls are already stubbed: the handle is
    only something the route threads through to the repository, so it needs no
    behaviour of its own. Indexing it (``db["runs"]``) returns another no-op so
    an accidental collection access fails on use rather than on lookup.
    """

    def __getitem__(self, _name):
        return self

    def __getattr__(self, _name):
        return self


def noop_get_db():
    """Drop-in replacement for a module's imported ``get_db``.

    Patch it onto the module under test — ``patch.object(bug_lens_routes,
    "get_db", noop_get_db)`` — when the route's own repository calls are stubbed
    and only the database plumbing is in the way.
    """
    return _NoopDatabase()


@pytest.fixture(autouse=True)
def no_live_repo_evidence(monkeypatch: pytest.MonkeyPatch):
    """Keep plan generation's repo-evidence read off real GitHub.

    ``generate_single`` and ``generate_multi`` list each PR repo's tree and read
    its tests, CI files and Dockerfiles (src/app/evidence_checks.py). With a
    token in ``.env`` that is live traffic from any test whose fixture PR names
    a repository. Returns no evidence by default; tests of the evidence path
    patch ``plan_service._read_repo_evidence`` themselves.
    """
    from src.app.services import plan_service

    async def _none(*_args, **_kwargs):
        return []

    monkeypatch.setattr(plan_service, "_read_repo_evidence", _none)

    async def _nothing_found(*_args, **_kwargs):
        return {"deployments_repos": [], "deploy_sources": {}, "pipelines": {}, "errors": []}

    # Deployments-repo discovery (src/app/build_targets.py) lists trees too.
    monkeypatch.setattr(plan_service, "_discover_deployments", _nothing_found)

    async def _not_read(*_args, **_kwargs):
        return None

    # So does the whole-file source read the grounding re-read uses
    # (src/app/source_facts.py). None = nothing to re-read; tests of that path
    # patch ``plan_service._read_sources`` themselves.
    monkeypatch.setattr(plan_service, "_read_sources", _not_read)

    # The build gate reads a PR's commit messages when its branch and title do
    # not name the ticket (build_targets.annotate_ticket_match). None is
    # "could not read"; tests of that path pass their own client.
    from src.app.github_client import GitHubClient

    monkeypatch.setattr(GitHubClient, "fetch_pr_commit_messages", _not_read)

    # The save-time PR state re-check re-reads every fixture PR from GitHub
    # (src/app/pr_state_recheck.py). Its own tests pass a fake client.
    from src.app.config import settings

    monkeypatch.setattr(settings, "pr_state_recheck_before_save", False)


@pytest.fixture(autouse=True)
def no_previous_plan(monkeypatch: pytest.MonkeyPatch):
    """Keep regeneration's previous-plan read off the real database.

    ``generate_single`` looks up the ticket's last stored plan and its QA marks
    (``plan_revision``). With ``MONGODB_URI`` in ``.env`` that would read
    whatever plan the fixture's ticket key last got in Atlas. Tests of the
    revision path patch ``plan_service._load_previous_plan`` themselves.
    """
    from src.app.services import plan_service

    async def _none(*_args, **_kwargs):
        return None, None

    monkeypatch.setattr(plan_service, "_load_previous_plan", _none)


@pytest.fixture(autouse=True)
def no_watcher_status_read(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch):
    """Keep the watcher's after-generate status read off the real Jira.

    ``note_watcher_plan`` builds its own ``JiraClient``, so a sweep test that
    mocks only the client it passes in would still read a real ticket's
    status. Its own tests live in test_auto_post_after_generate.
    """
    if request.module.__name__.endswith("test_auto_post_after_generate"):
        return
    from src.app.services import auto_post

    async def _nothing(*_args, **_kwargs):
        return None

    monkeypatch.setattr(auto_post, "note_watcher_plan", _nothing)


@pytest.fixture(autouse=True)
def isolated_figma_probe_cache(monkeypatch: pytest.MonkeyPatch, tmp_path):
    """Give every test its own Figma probe cache.

    The real one lives in ~/.jira-testplan-bot and is shared with the running
    app: a test reading it would see yesterday's verdict instead of its mock,
    and a test writing it would tell the live header pill a made-up answer.
    """
    from src.app import token_service

    monkeypatch.setattr(token_service, "FIGMA_PROBE_CACHE_PATH",
                        tmp_path / "figma-probe.json")


@pytest.fixture(autouse=True)
def no_live_deploy_reads(monkeypatch: pytest.MonkeyPatch):
    """Keep the sign-off deploy check (``deploy_check``) off real Jira and GitHub.

    Pass to UAT and the UAT review's Approve & post both read the ticket's
    deploy state through ``uat_runs.read_ticket_builds``. Unpatched, every
    workflow test would read a live ticket. The default here is a ticket with
    no code PR (nothing to check, so no warning); tests about deploys patch
    ``read_ticket_builds`` themselves, which takes precedence. The check's
    short cache is cleared so one test's read never answers another's.
    """
    from src.app import deploy_check
    from src.app.services import uat_runs

    async def _no_prs(key, jira=None):
        return {"issue_type": "Story", "status": "In Testing", "dev_status_unavailable": False,
                "targets": [], "builds": [], "pr_count": 0, "deploy_errors": []}

    monkeypatch.setattr(uat_runs, "read_ticket_builds", _no_prs)
    # The real read (tests that restore it) lists each repo's tree to find
    # mobile apps (SK-3488). None = could not read: the path-name fallback.
    from src.app import mobile_build

    async def _no_tree(repo, ref):
        return None

    monkeypatch.setattr(mobile_build, "_read_app_tree", _no_tree)
    deploy_check.clear_cache()
    yield
    deploy_check.clear_cache()


@pytest.fixture(autouse=True)
def no_swarm_unless_asked(monkeypatch: pytest.MonkeyPatch):
    """Keep test routing on "local runner only" and Slack unreachable.

    A developer's .env may configure Swarm (SWARM_LOGINS, SWARM_SLACK_CHANNEL);
    tests that route to Swarm set it themselves. The real Slack sender raises
    here, so no test can post a handoff: the send path is tested with a fake.
    """
    from src.app.config import settings
    from src.app.services import swarm_handoff

    monkeypatch.setattr(settings, "swarm_logins", {})
    monkeypatch.setattr(settings, "swarm_missing_logins", {})
    monkeypatch.setattr(settings, "swarm_slack_channel", "")
    monkeypatch.setattr(settings, "swarm_local_tz", "")

    async def _refuse(self, *a, **kw):
        raise AssertionError("a test reached the real Slack sender")

    monkeypatch.setattr(swarm_handoff.SlackApiSender, "send", _refuse)


@pytest.fixture(autouse=True)
def no_results_message_unless_asked(monkeypatch: pytest.MonkeyPatch):
    """Keep the team-channel results message (N3) off, and Slack unreachable.

    A developer's .env may set RESULTS_SLACK_MODE=post; tests that exercise
    the message set the mode themselves and post through a fake. The real
    chat.postMessage poster raises here, so no test can reach Slack.
    """
    from src.app.config import settings
    from src.app.services import results_slack

    monkeypatch.setattr(settings, "results_slack_mode", "off")
    monkeypatch.setattr(settings, "results_slack_channel", "")
    monkeypatch.setattr(settings, "results_slack_channel_name", "")
    monkeypatch.setattr(settings, "results_slack_token", None)
    monkeypatch.setattr(settings, "results_slack_bot_token", None)
    monkeypatch.setattr(settings, "results_slack_webhook_url", None)
    monkeypatch.setattr(settings, "slack_user_token", None)

    # The chat.postMessage poster is refused, unless a test hands it a mock transport.
    real_chat_post = results_slack.SlackChatPoster.post

    async def _chat_post(self, *a, **kw):
        if self._transport is None:
            raise AssertionError("a test reached the real Slack poster")
        return await real_chat_post(self, *a, **kw)

    monkeypatch.setattr(results_slack.SlackChatPoster, "post", _chat_post)
    # The webhook poster is refused too, unless a test hands it a mock transport.
    real_webhook_post = results_slack.SlackWebhookPoster.post

    async def _webhook_post(self, *a, **kw):
        if self._transport is None:
            raise AssertionError("a test reached the real Slack webhook")
        return await real_webhook_post(self, *a, **kw)

    monkeypatch.setattr(results_slack.SlackWebhookPoster, "post", _webhook_post)

    # The signer's display name is looked up in Jira by QA_ACTOR_EMAIL; no
    # test reaches Jira for it, and no name leaks between tests.
    async def _no_jira_name(email):
        return None

    monkeypatch.setattr(results_slack, "_jira_display_name", _no_jira_name)

    # A ticket row without a title falls back to Jira's summary; no test
    # reaches Jira for it either.
    async def _no_jira_summary(key):
        return None

    monkeypatch.setattr(results_slack, "_jira_summary", _no_jira_summary)
    monkeypatch.setattr(results_slack, "_display_names", {})


@pytest.fixture(autouse=True)
def no_real_simulator_settings(monkeypatch: pytest.MonkeyPatch):
    """Keep sim_settings off real simulators. run_leg resets a mobile leg's
    simulator before and after the leg, and the run_leg tests name the UAT
    runner's own UDID: unpatched, the suite would change a simulator a live
    run may be using. Every call answers as a failed simctl instead; tests of
    sim_settings pass their own runner."""
    import subprocess

    from src.uat_mcp import sim_settings

    def _blocked(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 1, "", "simctl is blocked in tests")

    monkeypatch.setattr(sim_settings, "RUN", _blocked)


@pytest.fixture(autouse=True)
def no_real_protected_accounts(tmp_path_factory, monkeypatch: pytest.MonkeyPatch):
    """The shared-account guard's file is local and names real logins: tests
    get none unless they write their own and point the setting at it."""
    from src.app.config import settings

    missing = tmp_path_factory.mktemp("guard") / "protected-accounts.json"
    monkeypatch.setattr(settings, "uat_protected_accounts_file", str(missing))


@pytest.fixture(autouse=True)
def no_backend_logs_mcp(monkeypatch: pytest.MonkeyPatch):
    """Keep the developer's .env backend-log settings (t2) out of tests.

    With UAT_BACKEND_LOGS_MCP set locally, every leg's allow list gains the
    grafana-npe tools, and tests that pin the exact list fail on that machine
    only. Tests of the feature set these values themselves.
    """
    import sys

    for name in ("app.config", "src.app.config"):
        mod = sys.modules.get(name)
        if mod is not None and hasattr(mod, "settings"):
            monkeypatch.setattr(mod.settings, "uat_backend_logs_mcp", "", raising=False)
            monkeypatch.setattr(mod.settings, "uat_backend_logs_grafana_url", "", raising=False)


@pytest.fixture(autouse=True)
def no_auto_rebuild_unless_asked(monkeypatch: pytest.MonkeyPatch):
    """Keep the watcher's automatic re-run on build (p3) off.

    It is on by default with UAT_AUTO_QUEUE, which a developer's .env may set;
    a watcher test would then read real runs, Jira and GitHub. Its own tests
    turn it on and stub every read.
    """
    from src.app.config import settings

    monkeypatch.setattr(settings, "uat_auto_rebuild_enabled", False)
    # Retest on re-entry (p3) reads runs and Jira the same way.
    monkeypatch.setattr(settings, "uat_retest_reentry_enabled", False)


@pytest.fixture(autouse=True)
def no_real_swarm_fix_pr_guard(monkeypatch: pytest.MonkeyPatch):
    """The c5 PR guard reads GitHub and raises a decision card in Ram's DM
    (notify-decision.sh). No test may reach either: both fail the test
    loudly (``pytest.fail`` is not swallowed by the guard's own error
    handling). Tests of the guard pass their own fakes."""
    from src.app.config import settings
    from src.app.services import swarm_fix_followup

    async def _no_github(url):
        pytest.fail(f"a test reached the real fix-PR read ({url}); pass read_pr= or patch read_fix_pr")

    def _no_notify(args):
        pytest.fail("a test reached the real decision-card notifier; pass notify= or patch notify_decision")

    monkeypatch.setattr(swarm_fix_followup, "read_fix_pr", _no_github)
    monkeypatch.setattr(swarm_fix_followup, "notify_decision", _no_notify)
    monkeypatch.setattr(settings, "swarm_fix_pr_alert_script", "")
