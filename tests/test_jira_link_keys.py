"""Every issue-link key reaches the watcher's grouping, and only the watcher.

`_get_linked_issues` keeps blocks/causes for the prompt and drops "relates
to" — the link type teams actually put between a backend and a client
ticket under different epics. The grouping reads `link_keys` instead, which
must never leak into the generate payload the model sees.
"""

from types import SimpleNamespace

from src.app.jira_client import _issue_link_keys
from src.app.services import plan_service


def test_link_keys_cover_every_link_type_and_direction_once():
    links = [
        {"type": {"name": "Relates"}, "outwardIssue": {"key": "sk-2"}},
        {"type": {"name": "Blocks"}, "inwardIssue": {"key": "SK-3"}},
        {"type": {"name": "Duplicate"}, "outwardIssue": {"key": "SK-2"}},
        {"type": {"name": "Cloners"}, "inwardIssue": None},
        "not-a-link",
    ]
    assert _issue_link_keys(links) == ["SK-2", "SK-3"]
    assert _issue_link_keys(None) == []


def test_link_keys_are_serialized_but_never_sent_to_the_model():
    issue = SimpleNamespace(
        key="SK-1", summary="s", description=None, labels=[], issue_type="Story",
        assignee=None, assignee_account_id=None, assignee_history=None,
        assignee_history_account_ids=None,
        description_analysis=SimpleNamespace(has_description=False, gaps=[], char_count=0, word_count=0),
        development_info=None, attachments=None, comments=None, parent=None, children=None,
        linked_issues=None, link_keys=["SK-2"], status="Ready to Test",
        status_category="indeterminate", bounce_history=None, story_points=None,
    )
    serialized = plan_service.serialize_issue(issue)
    assert serialized["link_keys"] == ["SK-2"]
    assert "link_keys" not in plan_service.prompt_payload(serialized)
