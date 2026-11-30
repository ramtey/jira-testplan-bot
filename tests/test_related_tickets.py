"""Which queued tickets are one piece of work (src/app/services/related_tickets.py).

The repeat failure: related tickets under *different* epics got a plan and a
testing pass each. What's pinned here is the grouping rule both ways — work
that is shared groups whatever the epic, and tickets that merely share an
epic (or a hub file, or a default branch) never do. A false merge puts one
ticket's cases on another ticket's tester, so the "never" half matters as
much as the "always" half.
"""

import pytest

from src.app.services import related_tickets as rt


def _pr(url, *, status="MERGED", repository=None, number=None, branch=None, title=None):
    pr = {"url": url, "status": status, "title": title or "A change"}
    if repository:
        pr["repository"] = repository
    if number is not None:
        pr["number"] = number
    if branch:
        pr["source_branch"] = branch
    return pr


def _ticket(*prs, epic=None, parent=None, parent_type="Story", link_keys=(), linked_info=None):
    t = {"development_info": {"pull_requests": list(prs)}, "link_keys": list(link_keys)}
    if epic:
        t["parent_info"] = {"key": epic, "issue_type": "Epic"}
    if parent:
        t["parent_info"] = {"key": parent, "issue_type": parent_type}
    if linked_info:
        t["linked_info"] = linked_info
    return t


def _groups(tickets: dict, **kw) -> list[list[str]]:
    return [g.keys for g in rt.group_related(list(tickets), tickets, **kw)]


# ---------------------------------------------------------------------------
# Different epics, same work: one group
# ---------------------------------------------------------------------------


def test_a_shared_pr_groups_tickets_under_different_epics():
    # Backend story under the API epic, mobile story under the app epic, one PR.
    tickets = {
        "SK-1": _ticket(_pr("https://github.com/acme/api/pull/42"), epic="SK-100"),
        "SK-2": _ticket(_pr("https://github.com/acme/api/pull/42"), epic="SK-200"),
    }
    groups = rt.group_related(list(tickets), tickets)
    assert [g.keys for g in groups] == [["SK-1", "SK-2"]]
    assert groups[0].relations[0].signal == rt.SIGNAL_SHARED_PR
    assert "acme/api#42" in groups[0].why()


def test_the_same_pr_spelled_differently_is_still_one_pr():
    # Jira's dev panel and GitHub enrichment disagree on the URL's spelling.
    tickets = {
        "SK-1": _ticket(_pr("https://github.com/Acme/Api/pull/42/")),
        "SK-2": _ticket(_pr("https://github.com/acme/api/pulls/42?tab=files")),
        "SK-3": _ticket(_pr("https://example.invalid/x", repository="acme/api", number=42)),
    }
    assert _groups(tickets) == [["SK-1", "SK-2", "SK-3"]]


def test_a_shared_feature_branch_groups_tickets():
    tickets = {
        "SK-1": _ticket(_pr("https://github.com/acme/api/pull/1", branch="feature/sk-1-orders")),
        "SK-2": _ticket(_pr("https://github.com/acme/api/pull/2", branch="feature/sk-1-orders")),
    }
    assert _groups(tickets) == [["SK-1", "SK-2"]]


def test_an_issue_link_of_any_type_groups_tickets_in_different_epics():
    # "relates to" is not one of the typed blocks/causes lists; link_keys has it.
    tickets = {
        "SK-1": _ticket(_pr("https://github.com/acme/api/pull/1"), epic="SK-100", link_keys=["SK-2"]),
        "SK-2": _ticket(_pr("https://github.com/acme/app/pull/9"), epic="SK-200"),
    }
    groups = rt.group_related(list(tickets), tickets)
    assert [g.keys for g in groups] == [["SK-1", "SK-2"]]
    assert groups[0].relations[0].signal == rt.SIGNAL_ISSUE_LINK


def test_a_typed_block_link_groups_tickets_too():
    tickets = {
        "SK-1": _ticket(_pr("https://github.com/acme/api/pull/1"),
                        linked_info={"blocks": [{"key": "SK-2", "link_type": "blocks"}]}),
        "SK-2": _ticket(_pr("https://github.com/acme/app/pull/9")),
    }
    assert _groups(tickets) == [["SK-1", "SK-2"]]


def test_a_story_and_its_subtask_are_one_piece_of_work():
    tickets = {
        "SK-1": _ticket(_pr("https://github.com/acme/api/pull/1")),
        "SK-2": _ticket(_pr("https://github.com/acme/api/pull/2"), parent="SK-1"),
    }
    groups = rt.group_related(list(tickets), tickets)
    assert [g.keys for g in groups] == [["SK-1", "SK-2"]]
    assert groups[0].relations[0].signal == rt.SIGNAL_PARENT_CHILD


def test_relations_chain_into_one_group_in_queue_order():
    # SK-3 shares a PR with SK-1, SK-2 links to SK-3: one group, queue order.
    tickets = {
        "SK-2": _ticket(_pr("https://github.com/acme/app/pull/9"), link_keys=["SK-3"]),
        "SK-9": _ticket(_pr("https://github.com/acme/x/pull/5")),
        "SK-3": _ticket(_pr("https://github.com/acme/api/pull/42")),
        "SK-1": _ticket(_pr("https://github.com/acme/api/pull/42")),
    }
    assert _groups(tickets) == [["SK-2", "SK-3", "SK-1"], ["SK-9"]]


# ---------------------------------------------------------------------------
# Never merged: unrelated work, whatever they share
# ---------------------------------------------------------------------------


def test_the_same_epic_alone_never_groups_tickets():
    tickets = {
        "SK-1": _ticket(_pr("https://github.com/acme/api/pull/1"), epic="SK-100"),
        "SK-2": _ticket(_pr("https://github.com/acme/api/pull/2"), epic="SK-100"),
    }
    assert _groups(tickets) == [["SK-1"], ["SK-2"]]


def test_an_epic_parent_in_the_queue_is_not_a_parent_child_relation():
    tickets = {
        "SK-100": _ticket(),
        "SK-1": _ticket(_pr("https://github.com/acme/api/pull/1"), epic="SK-100"),
    }
    assert _groups(tickets) == [["SK-100"], ["SK-1"]]


def test_a_default_branch_shared_by_every_pr_is_not_a_relation():
    tickets = {
        "SK-1": _ticket(_pr("https://github.com/acme/api/pull/1", branch="main")),
        "SK-2": _ticket(_pr("https://github.com/acme/api/pull/2", branch="main")),
        "SK-3": _ticket(_pr("https://github.com/acme/api/pull/3", branch="release/2026.11")),
        "SK-4": _ticket(_pr("https://github.com/acme/api/pull/4", branch="release/2026.11")),
    }
    assert _groups(tickets) == [["SK-1"], ["SK-2"], ["SK-3"], ["SK-4"]]


def test_the_same_branch_name_in_two_repos_is_not_a_relation():
    tickets = {
        "SK-1": _ticket(_pr("https://github.com/acme/api/pull/1", branch="fix-login")),
        "SK-2": _ticket(_pr("https://github.com/acme/app/pull/1", branch="fix-login")),
    }
    assert _groups(tickets) == [["SK-1"], ["SK-2"]]


def test_a_shared_pr_that_was_closed_unmerged_is_not_a_relation():
    tickets = {
        "SK-1": _ticket(_pr("https://github.com/acme/api/pull/7", status="DECLINED"),
                        _pr("https://github.com/acme/api/pull/8")),
        "SK-2": _ticket(_pr("https://github.com/acme/api/pull/7", status="DECLINED"),
                        _pr("https://github.com/acme/api/pull/9")),
    }
    assert _groups(tickets) == [["SK-1"], ["SK-2"]]


def test_a_link_to_a_ticket_not_being_planned_pulls_nothing_in():
    tickets = {
        "SK-1": _ticket(_pr("https://github.com/acme/api/pull/1"), link_keys=["SK-500"]),
        "SK-2": _ticket(_pr("https://github.com/acme/api/pull/2"), link_keys=["SK-500"]),
    }
    assert _groups(tickets) == [["SK-1"], ["SK-2"]]


def test_tickets_with_no_development_info_stay_apart():
    tickets = {"SK-1": {}, "SK-2": {"development_info": None}, "SK-3": _ticket()}
    assert _groups(tickets) == [["SK-1"], ["SK-2"], ["SK-3"]]


def test_a_disabled_signal_does_not_group():
    tickets = {
        "SK-1": _ticket(_pr("https://github.com/acme/api/pull/1"), link_keys=["SK-2"]),
        "SK-2": _ticket(_pr("https://github.com/acme/app/pull/9")),
    }
    assert _groups(tickets, signals=(rt.SIGNAL_SHARED_PR,)) == [["SK-1"], ["SK-2"]]


def test_a_component_bigger_than_the_cap_is_not_merged():
    shared = _pr("https://github.com/acme/api/pull/42")
    tickets = {f"SK-{i}": _ticket(shared) for i in range(1, 5)}
    groups = rt.group_related(list(tickets), tickets, max_size=3)
    assert [g.keys for g in groups] == [["SK-1"], ["SK-2"], ["SK-3"], ["SK-4"]]
    assert all(g.oversized_component == 4 for g in groups)
    assert not any(g.is_group for g in groups)


# ---------------------------------------------------------------------------
# Siblings named by a PR, settings, and what counts as a watcher group
# ---------------------------------------------------------------------------


def test_mentioned_keys_reads_titles_and_branches_of_live_prs_only():
    ticket = _ticket(
        _pr("https://github.com/acme/api/pull/1", title="SK-1 SK-2: fix UTF-8 parsing",
            branch="feature/sk-3-orders"),
        _pr("https://github.com/acme/api/pull/2", status="DECLINED", title="SK-4 attempt"),
        _pr("https://github.com/acme/api/pull/3", title="OTHER-5 bump"),
    )
    assert rt.mentioned_keys("SK-1", ticket, ["SK"]) == {"SK-2", "SK-3"}


def test_parse_signals_refuses_a_typo_rather_than_switching_grouping_off():
    assert rt.parse_signals(" shared_pr , issue_link ") == ("shared_pr", "issue_link")
    assert rt.parse_signals(None) == rt.ALL_SIGNALS
    with pytest.raises(ValueError, match="shared_files"):
        rt.parse_signals("shared_pr,shared_files")


class _Run:
    def __init__(self, keys, trigger, host):
        self.ticket_keys, self.trigger, self.batch_host_key = keys, trigger, host


@pytest.mark.parametrize(
    "keys,trigger,host,expected",
    [
        (["SK-1", "SK-2"], "watcher", "SK-1", True),
        (["SK-1", "SK-2"], "ui", "SK-1", False),  # a person's batch: their call
        (["SK-1"], "watcher", None, False),  # the watcher's single plan
        (["SK-1", "SK-2"], "watcher", None, False),  # no recorded host
    ],
)
def test_only_a_multi_ticket_watcher_run_with_a_host_is_a_watcher_group(keys, trigger, host, expected):
    assert rt.is_watcher_group(_Run(keys, trigger, host)) is expected
    assert rt.is_watcher_group({"ticket_keys": keys, "trigger": trigger, "batch_host_key": host}) is expected
