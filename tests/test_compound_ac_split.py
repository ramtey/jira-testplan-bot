"""One case per action: multi-action AC lines must not collapse into one case.

Covers the three places the collapse got through:
1. facet extraction never saw base-form verb lists ("add, edit, or delete");
2. the coverage check accepted one case that named every action;
3. nothing rewrote such a case — the split pass now does, and keeps the
   original whenever the split would lose an action.
"""

import inspect

import pytest

from src.app.compound_ac_split import (
    facet_is_covered,
    find_collapsed_cases,
    match_actions,
    split_collapsed_cases,
    text_stems,
)
from src.app.description_analyzer import extract_ac_action_facets, extract_ac_action_groups
from src.app.llm_client import _format_ac_line
from src.app.models import TestPlan as _TestPlan
from src.app.services.test_plan_generator import compute_ac_coverage


# ─── 1. extraction: positive splits ───────────────────────────────────────────


@pytest.mark.parametrize("text, facets", [
    ("User can add, edit, or delete a contact", ["add", "edit", "delete"]),
    ("Agents can add/edit/delete notes on a file", ["add", "edit", "delete"]),
    ("An admin adds, edits and removes users", ["adds", "edits", "removes"]),
    ("Users can view and download the signed PDF", ["view", "download"]),
    ("Users can add or remove agents and grant or revoke admin access",
     ["add", "remove", "grant", "revoke"]),
    ("Brokers can approve or reject a submitted document", ["approve", "reject"]),
    # "added" was a stopword, so this line silently lost its first action.
    ("A contact being added, edited, or deleted is logged", ["added", "edited", "deleted"]),
    ("Users can archive and/or restore a transaction", ["archive", "restore"]),
    # The -ed/-ing shapes the extractor already handled keep working.
    ("A calculation being created, updated, or deleted is captured",
     ["created", "updated", "deleted"]),
    ("A calculation being shared or sent (email/PDF) is captured",
     ["shared", "sent", "email", "PDF"]),
])
def test_multi_action_lines_are_split_into_actions(text, facets):
    assert extract_ac_action_facets(text) == facets


def test_channel_variants_are_their_own_group():
    """"(email/PDF)" names channels of the send action, not two more actions:
    the email case may also be the 'sent' case."""
    assert extract_ac_action_groups("A calculation being shared or sent (email/PDF) is captured") == [
        ["shared", "sent"], ["email", "PDF"],
    ]


# ─── 1. extraction: single-action lines are not over-split ────────────────────


@pytest.mark.parametrize("text", [
    "Verify the user can upload a document",
    "A user deleting their account is captured",
    "A user deleting archived files is logged",          # adjacent, no connector
    "Click Save and Close to finish the form",            # a control's label
    "User can save and close the form",                   # one combined flow
    "The Add and Remove buttons appear in the toolbar",   # labels, not actions
    "The record is saved and displayed in the list",      # action + outcome
    "The page loads and displays the transaction list",   # outcomes only
    "Open and closed transactions are both listed",       # adjectives
    "Email and phone are required fields",                # nouns
    "Sort by name and date",                              # one sort, two keys
    "Fields added going forward are captured",            # why "added" was a stopword
    "A user updating their profile (name, email, phone, state/county) is captured",
])
def test_single_action_lines_are_not_split(text):
    assert extract_ac_action_facets(text) == []
    assert extract_ac_action_groups(text) == []


# ─── prompt ───────────────────────────────────────────────────────────────────


def test_prompt_asks_for_one_case_per_action_and_closes_the_parameterized_loophole():
    line = _format_ac_line("SK-1-AC1", "User can add, edit, or delete a contact")
    assert "COMPOUND AC" in line and "add · edit · delete" in line
    assert "ONE CASE PER ACTION" in line
    assert "one parameterized case with a row per action" not in line


def test_prompt_leaves_single_action_lines_alone():
    assert "COMPOUND" not in _format_ac_line("SK-1-AC1", "Verify the user can upload a document")


# ─── 2. matching: a distinct case per action ──────────────────────────────────


def test_matching_rejects_one_case_naming_every_action():
    result = match_actions([["add", "edit", "delete"]],
                           ["add, edit and delete a contact in one pass"])
    assert result["missing"] == []
    assert [c["action"] for c in result["collapsed"]] == ["edit", "delete"]


def test_matching_prefers_dedicated_cases_over_mentions_in_preconditions():
    """The delete case's precondition mentions a created contact; matching
    must still give every action its own case."""
    result = match_actions([["add", "edit", "delete"]], [
        "add a contact",
        "edit a contact (precondition: an added contact exists)",
        "delete a contact (precondition: an added contact exists)",
    ])
    assert result["missing"] == [] and result["collapsed"] == []


def test_matching_lets_one_case_serve_one_member_of_each_group():
    result = match_actions([["shared", "sent"], ["email", "PDF"]], [
        "share the calculation link",
        "send the calculation by email",
        "send the calculation as a PDF",
    ])
    assert result["missing"] == [] and result["collapsed"] == []


def test_short_words_no_longer_match_every_facet():
    """`a` used to prefix-match 'add' (and 'address' matched too), so an
    action could read as covered by any case containing the article."""
    assert not facet_is_covered("add", text_stems("open a contact's address"))
    assert facet_is_covered("add", text_stems("adding a contact"))
    assert facet_is_covered("deleted", text_stems("the deletion is logged"))
    assert facet_is_covered("delete", text_stems("deleted contacts"))


def test_coverage_flags_base_verb_ac_collapsed_into_one_case():
    tickets = [{"ticket_key": "SK-9", "acceptance_criteria": ["User can add, edit, or delete a contact"]}]
    plan = _TestPlan(
        happy_path=[{"title": "Contact CRUD", "steps": ["Add a contact", "Edit it", "Delete it"],
                     "covers_acs": ["SK-9-AC1"]}],
        edge_cases=[], integration_tests=[], regression_checklist=[],
    )
    cov = compute_ac_coverage(plan, tickets)
    uc = cov["tickets"]["SK-9"]["under_covered"]
    assert cov["under_covered_total"] == 1
    assert uc[0]["collapsed_actions"] == ["edit", "delete"]
    assert uc[0]["missing_actions"] == []


def test_coverage_single_action_ac_with_one_case_is_clean():
    tickets = [{"ticket_key": "SK-9", "acceptance_criteria": ["Verify the user can upload a document"]}]
    plan = _TestPlan(
        happy_path=[{"title": "Upload a document", "steps": ["Upload"], "covers_acs": ["SK-9-AC1"]}],
        edge_cases=[], integration_tests=[], regression_checklist=[],
    )
    assert compute_ac_coverage(plan, tickets)["under_covered_total"] == 0


def test_posted_gap_text_names_collapsed_actions():
    from src.app.services.plan_posting import _partial_gap_text
    assert _partial_gap_text({"collapsed_actions": ["edit", "delete"]}) == \
        "no case of its own: edit, delete"
    assert _partial_gap_text({"missing_actions": ["delete"]}) == "partly covered: delete"


# ─── 3. the split pass ────────────────────────────────────────────────────────


AC = "User can add, edit, or delete a contact"
TICKETS = [{"ticket_key": "SK-9", "acceptance_criteria": ["Unrelated AC", AC]}]


def _collapsed():
    return {"title": "Contact CRUD", "surface": "web_ui", "priority": "high",
            "steps": ["Add a contact", "Edit the contact", "Delete the contact"],
            "expected": "Each change is saved", "covers_acs": ["SK-9-AC2", "SK-9-AC1"]}


def _plan(**sections):
    base = dict(happy_path=[], edge_cases=[], integration_tests=[], regression_checklist=[])
    base.update(sections)
    return _TestPlan(**base)


def _split(source, action, title, steps):
    return {"source": source, "action": action, "title": title, "steps": steps,
            "expected": f"{action} is saved", "priority": "high", "covers_acs": ["SK-9-AC2"]}


class SplitLLM:
    model = "claude-test"

    def __init__(self, cases=None, raises=None, content=None):
        self.cases, self.raises, self.content = cases or [], raises, content
        self.calls = 0

    def _budget(self, visible, *, thinking):
        return visible + thinking

    async def _post_messages(self, payload, **kw):
        self.calls += 1
        self.payload = payload
        if self.raises:
            raise self.raises
        if self.content is not None:
            return {"content": self.content}
        return {"content": [{"type": "tool_use", "id": "s", "name": "split_cases",
                             "input": {"cases": self.cases}}]}


GOOD = [
    _split("C1", "add", "Add a contact", ["Open Contacts", "Add a contact"]),
    _split("C1", "edit", "Edit a contact", ["Open an existing contact", "Edit the phone"]),
    _split("C1", "delete", "Delete a contact", ["Open an existing contact", "Delete it"]),
]


def test_finds_the_collapsed_case_and_the_actions_it_holds():
    before = {"title": "Before", "steps": ["s"], "covers_acs": []}
    plan = _plan(happy_path=[before, _collapsed()])
    jobs, skipped = find_collapsed_cases(plan, TICKETS)
    assert skipped == []
    assert len(jobs) == 1
    assert (jobs[0]["section"], jobs[0]["index"], jobs[0]["ac_id"]) == ("happy_path", 1, "SK-9-AC2")
    assert jobs[0]["actions"] == ["add", "edit", "delete"]


def test_only_the_collapsed_actions_are_split_out_when_one_has_its_own_case():
    plan = _plan(happy_path=[
        {"title": "Add a contact", "steps": ["Add a contact"], "covers_acs": ["SK-9-AC2"]},
        {"title": "Edit then delete", "steps": ["Edit the contact", "Delete the contact"],
         "covers_acs": ["SK-9-AC2"]},
    ])
    jobs, _ = find_collapsed_cases(plan, TICKETS)
    assert [(j["index"], sorted(j["actions"])) for j in jobs] == [(1, ["delete", "edit"])]


@pytest.mark.asyncio
async def test_collapsed_case_is_replaced_by_one_case_per_action_in_place():
    before = {"title": "Before", "steps": ["s"], "covers_acs": []}
    after = {"title": "After", "steps": ["s"], "covers_acs": []}
    plan = _plan(happy_path=[before, _collapsed(), after])
    llm = SplitLLM(GOOD)
    record = await split_collapsed_cases(llm, plan, TICKETS, summary="Contacts")

    titles = [c["title"] for c in plan.happy_path]
    assert titles == ["Before", "Add a contact", "Edit a contact", "Delete a contact", "After"]
    for case, action in zip(plan.happy_path[1:4], ["add", "edit", "delete"]):
        assert "source" not in case and "action" not in case
        assert case["covers_acs"] == ["SK-9-AC2"]
        assert case["surface"] == "web_ui"          # carried from the original
        assert case["compound_split"] == {"ac_id": "SK-9-AC2", "action": action,
                                          "original_title": "Contact CRUD"}
    assert record["split"][0]["into"] == ["Add a contact", "Edit a contact", "Delete a contact"]
    assert record["cases_added"] == 2
    # The model saw the AC and the actions it must produce.
    brief = llm.payload["messages"][0]["content"]
    assert AC in brief and "add · edit · delete" in brief
    # …and the coverage check now finds a case per action.
    assert compute_ac_coverage(plan, TICKETS)["under_covered_total"] == 0


@pytest.mark.asyncio
async def test_a_split_that_drops_an_action_keeps_the_original():
    plan = _plan(happy_path=[_collapsed()])
    record = await split_collapsed_cases(SplitLLM(GOOD[:2]), plan, TICKETS)
    assert [c["title"] for c in plan.happy_path] == ["Contact CRUD"]
    assert "split" not in record
    assert record["kept"][0]["reason"] == "no case came back for 'delete'"
    # Still reported, never read as covered.
    assert compute_ac_coverage(plan, TICKETS)["tickets"]["SK-9"]["under_covered"][0][
        "collapsed_actions"] == ["edit", "delete"]


@pytest.mark.asyncio
async def test_a_split_case_must_say_what_it_does_not_just_carry_the_label():
    bad = [dict(GOOD[0]), dict(GOOD[1]),
           {"source": "C1", "action": "delete", "title": "Third case", "steps": ["Do it"],
            "expected": "ok"}]
    plan = _plan(happy_path=[_collapsed()])
    record = await split_collapsed_cases(SplitLLM(bad), plan, TICKETS)
    assert [c["title"] for c in plan.happy_path] == ["Contact CRUD"]
    assert record["kept"][0]["reason"] == "no case came back for 'delete'"


@pytest.mark.asyncio
async def test_a_failed_call_keeps_the_plan_and_says_so():
    plan = _plan(happy_path=[_collapsed()])
    record = await split_collapsed_cases(SplitLLM(raises=RuntimeError("overloaded")), plan, TICKETS)
    assert record["split_error"] == "RuntimeError: overloaded"
    assert record["kept"][0]["reason"] == "split call failed"
    assert [c["title"] for c in plan.happy_path] == ["Contact CRUD"]


@pytest.mark.asyncio
async def test_an_empty_tool_call_is_an_error_not_a_clean_split():
    """Transient failure stated as fact: no tool_use block is no answer."""
    plan = _plan(happy_path=[_collapsed()])
    record = await split_collapsed_cases(
        SplitLLM(content=[{"type": "text", "text": "sorry"}]), plan, TICKETS)
    assert "split_error" in record and "split" not in record
    assert [c["title"] for c in plan.happy_path] == ["Contact CRUD"]


@pytest.mark.asyncio
async def test_a_case_qa_already_passed_is_not_split():
    plan = _plan(happy_path=[_collapsed()])
    llm = SplitLLM(GOOD)
    record = await split_collapsed_cases(llm, plan, TICKETS, protected_titles={"Contact CRUD"})
    assert llm.calls == 0
    assert record["kept"][0]["reason"] == "QA already recorded a result on this case"
    assert [c["title"] for c in plan.happy_path] == ["Contact CRUD"]


@pytest.mark.asyncio
async def test_nothing_to_split_makes_no_call():
    plan = _plan(happy_path=[
        {"title": "Add a contact", "steps": ["Add"], "covers_acs": ["SK-9-AC2"]},
        {"title": "Edit a contact", "steps": ["Edit"], "covers_acs": ["SK-9-AC2"]},
        {"title": "Delete a contact", "steps": ["Delete"], "covers_acs": ["SK-9-AC2"]},
        {"title": "Upload", "steps": ["Upload"], "covers_acs": ["SK-9-AC1"]},
    ])
    llm = SplitLLM(GOOD)
    assert await split_collapsed_cases(llm, plan, TICKETS) == {}
    assert llm.calls == 0


@pytest.mark.asyncio
async def test_security_cases_are_reported_not_split():
    plan = _plan(security_negative_tests=[_collapsed()])
    llm = SplitLLM(GOOD)
    record = await split_collapsed_cases(llm, plan, TICKETS)
    assert llm.calls == 0
    assert record["kept"][0]["reason"] == "security_negative_tests cases are not split"


@pytest.mark.asyncio
async def test_a_client_without_the_call_is_reported_not_silently_skipped():
    class Local:
        pass
    plan = _plan(happy_path=[_collapsed()])
    record = await split_collapsed_cases(Local(), plan, TICKETS)
    assert record["split_error"] == "Local cannot run the split call"


def test_split_runs_before_the_critics_in_both_generators():
    from src.app.services import plan_service
    for fn in (plan_service.generate_single, plan_service.generate_multi):
        src = inspect.getsource(fn)
        assert src.index("split_collapsed_cases(") < src.index("run_grounding_critic(")
        assert src.index("split_collapsed_cases(") < src.index("compute_ac_coverage(")
        # A failed split is recorded in critics_unavailable before the critic
        # chain runs, so the chain must add to that list, not replace it.
        assert 'provenance["critics_unavailable"] =' not in src


def test_split_tool_keeps_the_main_case_schema():
    from src.app.compound_ac_split import _split_tool
    from src.app.llm_client import TEST_CASE_SCHEMA
    tool = _split_tool()
    item = tool["input_schema"]["properties"]["cases"]["items"]
    assert set(TEST_CASE_SCHEMA["properties"]) <= set(item["properties"])
    assert {"source", "action"} <= set(item["required"])
    # The main plan tool never grows split duties (f02bd19's lesson).
    assert "source" not in TEST_CASE_SCHEMA["properties"]
