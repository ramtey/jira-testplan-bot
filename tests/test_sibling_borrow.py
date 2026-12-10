"""Sibling PR borrowing for spec-only plans takes only relevant PRs.

SK-3346, SK-3347 and SK-3348 (no PRs of their own, under SK-2963) borrowed
every PR of the parent's first 8 children: 104 PRs, 100 used for grounding,
~202s per plan. Their own work had been merged under SK-3021, the epic's
100-PR proof of concept, whose ticket text says nothing about any of them.
"""
from itertools import count
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.app import sibling_borrow as sb
from src.app.source_grounding import spec_only_notice


_pr_numbers = count(1)


def _pr(title, branch="", status="MERGED"):
    return SimpleNamespace(title=title, source_branch=branch, status=status,
                           url=f"https://github.com/acme/mcp/pull/{next(_pr_numbers)}")


def _row(key, summary, description="", linked_keys=()):
    return {"key": key, "id": key.split("-")[1], "summary": summary,
            "description": description, "components": [], "labels": [],
            "linked_keys": list(linked_keys)}


# The shape of SK-2963: product-prefixed summaries, a family vocabulary every
# ticket shares ("agent", "chat", "MCP"), and a POC ticket holding the PRs.
FORMS_CREATE = _row(
    "SK-3346", "Forms MCP: Create a Forms file from chat (optionally from a template)",
    "Goal: Agents can create a new Forms file from chat.\nAC\n"
    "- Agents can list their own Forms templates and the published brokerage "
    "templates available to them.\n- Agents can create a new Forms file with a "
    "file name, side and optional address after confirming in chat.\n"
    "- The result links straight to the new file in Forms.",
)
FAMILY = [
    _row("SK-3021", "POC: SkySlope MCP running end-to-end in integ",
         "Take the agent chat MCP server end to end in integ."),
    _row("SK-3180", "Search Forms files and read a file's details",
         "Agents can search their Forms files from chat and read details."),
    _row("SK-3311", "Forms MCP: File contacts, deal details & enhanced file lookup",
         "Agents can add contacts to a Forms file from chat."),
    _row("SK-3347", "Prime MCP: Check blank required details & start buyer purchase drafts",
         "Agents can ask which required details are blank on a Prime file, and "
         "create an Agent Dashboard purchase draft from chat."),
    _row("SK-3348", "DigiSign MCP: List, track activity, send & cancel envelopes",
         "Agents can list DigiSign envelopes from chat and cancel them."),
    _row("SK-3318", "DigiSign MCP: Envelope action links & smart search",
         "Agents can search DigiSign envelopes from chat."),
    _row("SK-3178", "DigiSign MCP: start standalone draft envelopes",
         "Agents can start a DigiSign draft envelope from chat."),
    _row("SK-3175", "Search and browse Prime sales and listings",
         "Agents can search Prime sales from chat."),
    _row("SK-3310", "Prime MCP: Pipeline review & upcoming tasks",
         "Agents can review their Prime pipeline from chat."),
    _row("SK-3174", "SkySlope MCP sign-in and scoped authorization",
         "Agents sign in to the MCP server before using chat tools."),
    _row("SK-3233", "Prod hardening: shared MCP rate limiter",
         "Move the MCP rate limiter to a shared store."),
    _row("SK-3361", "Production hardening: token-exchange scope records",
         "Each MCP scope maps to only the backend access its tools need."),
]
POC_PRS = [
    _pr("SK-3021 feat(forms): add forms_create_file tool", "sk-3021-forms-create-file"),
    _pr("SK-3021 feat(forms): list personal and brokerage templates",
        "sk-3021-forms-list-templates"),
    _pr("SK-3021 feat(prime): start a draft purchase in the Agent dashboard from chat",
        "sk-3021-prime-create-transaction-draft"),
    _pr("SK-3021 feat(prime): find blank required details on a Prime file",
        "sk-3021-prime-missing-details"),
    _pr("SK-3021 feat: confirm DigiSign envelope cancellations in MCP Apps",
        "sk-3021-digisign-confirm-cancel"),
    _pr("SK-3021 fix(server): restore typecheck and portable MCP schemas on main",
        "sk-3021-typecheck"),
    _pr("SK-3021 chore: bump dependencies", "sk-3021-deps"),
] + [_pr(f"SK-3021 feat(server): unrelated server change {i}", f"sk-3021-misc-{i}")
     for i in range(40)]


def _select(ticket=FORMS_CREATE, family=FAMILY, prs=None):
    siblings = [r for r in family if r["key"] != ticket["key"]]
    prs = prs if prs is not None else {"SK-3021": POC_PRS}
    return sb.select_pull_requests(ticket, siblings, prs)


def _titles(selected):
    return [pr.title for _, pr, _ in selected]


def test_the_tickets_own_work_under_an_unrelated_poc_sibling_is_borrowed():
    selected, dropped = _select()
    titles = _titles(selected)
    assert "SK-3021 feat(forms): add forms_create_file tool" in titles
    assert "SK-3021 feat(forms): list personal and brokerage templates" in titles
    assert len(selected) <= sb.MAX_BORROWED_PRS
    # Everything else was considered and is accounted for.
    assert len(selected) + len(dropped) == len(POC_PRS)


def test_every_borrowed_pr_says_why_and_every_dropped_pr_says_why_not():
    selected, dropped = _select()
    for key, _pr_obj, reason in selected:
        assert reason.startswith(f"PR on {key}: ") and len(reason) > len(f"PR on {key}: ")
    assert all(d["reason"] and d["url"] and d["key"] == "SK-3021" for d in dropped)


def test_a_pr_scoped_to_another_product_is_dropped_however_many_words_it_shares():
    """feat(prime) "start a draft purchase ... from chat" shares 'create' and
    'chat' with SK-3346 but is Prime's work; SK-3346 never mentions Prime."""
    selected, dropped = _select()
    assert not any("feat(prime)" in t for t in _titles(selected))
    reasons = {d["title"]: d["reason"] for d in dropped}
    assert reasons[
        "SK-3021 feat(prime): start a draft purchase in the Agent dashboard from chat"
    ] == "scoped to prime, which SK-3346 does not mention"


def test_the_prime_ticket_gets_the_prime_prs():
    prime = next(r for r in FAMILY if r["key"] == "SK-3347")
    family = [FORMS_CREATE, *FAMILY]
    selected, _ = _select(ticket=prime, family=family)
    titles = _titles(selected)
    assert "SK-3021 feat(prime): find blank required details on a Prime file" in titles
    assert "SK-3021 feat(prime): start a draft purchase in the Agent dashboard from chat" in titles
    assert not any("feat(forms)" in t for t in titles)


def test_family_wide_words_do_not_qualify_a_pr():
    """'chat', 'agent' and 'MCP' are in nearly every SK-2963 ticket."""
    selected, dropped = _select(prs={"SK-3021": [
        _pr("SK-3021 fix(server): restore typecheck and portable MCP schemas on main"),
        _pr("SK-3021 feat(server): agent chat MCP tweaks"),
    ]})
    assert selected == []
    assert len(dropped) == 2


def test_a_pr_naming_the_ticket_is_borrowed_first():
    pr = _pr("SK-9 wire up the thing for SK-3346", "sk-9-thing")
    selected, _ = _select(prs={"SK-3021": POC_PRS, "SK-3180": [pr]})
    assert selected[0][1] is pr
    assert "names SK-3346" in selected[0][2]


def test_a_pr_naming_an_identifier_the_spec_names_is_borrowed():
    ticket = {**FORMS_CREATE, "description": FORMS_CREATE["description"]
              + "\nTechnical: backed by forms_create_file."}
    pr = _pr("SK-3021 wire forms_create_file into the registry", "registry")
    selected, _ = _select(ticket=ticket, prs={"SK-3021": [pr]})
    assert [p for _, p, _ in selected] == [pr]
    assert "forms_create_file" in selected[0][2]


def test_a_jira_linked_siblings_prs_are_borrowed_without_shared_terms():
    family = [*FAMILY, _row("SK-3400", "Plumbing", linked_keys=["SK-3346"])]
    pr = _pr("SK-3400 rework the queue consumer", "queue")
    selected, _ = _select(family=family, prs={"SK-3400": [pr]})
    assert [p for _, p, _ in selected] == [pr]
    assert "linked to SK-3346 in Jira" in selected[0][2]


def test_closed_unmerged_prs_are_never_borrowed():
    pr = _pr("SK-3021 feat(forms): add forms_create_file tool v1", status="DECLINED")
    selected, dropped = _select(prs={"SK-3021": [pr]})
    assert selected == []
    assert dropped[0]["reason"] == "closed without merging"


def test_borrowing_is_capped_and_the_overflow_is_recorded():
    many = [_pr(f"SK-3021 feat(forms): create a forms file from template variant {i}",
                f"forms-create-template-{i}") for i in range(12)]
    selected, dropped = _select(prs={"SK-3021": many})
    assert len(selected) == sb.MAX_BORROWED_PRS
    assert sum("PR cap" in d["reason"] for d in dropped) == 12 - sb.MAX_BORROWED_PRS


def test_a_small_family_still_matches_on_words_two_tickets_share():
    """The family-wide filter must not swallow every word when there are
    only two or three tickets."""
    ticket = _row("SK-1", "Invite email: Sign Up button lands in account creation",
                  "AC: the invite email's Sign Up button opens account creation.")
    sib = _row("SK-2", "Build the file-share invite email", "Send an invite email.")
    pr = _pr("SK-2 feat: add file-share invite email endpoint", "invite-email")
    selected, _ = sb.select_pull_requests(ticket, [sib], {"SK-2": [pr]})
    assert [p for _, p, _ in selected] == [pr]


@pytest.mark.asyncio
async def test_borrow_reads_github_only_for_the_chosen_prs():
    jira = SimpleNamespace(
        get_sibling_issues=AsyncMock(return_value=[FORMS_CREATE, *FAMILY]),
        # SK-3180's panel lists one of SK-3021's PRs too: considered once.
        get_issue_pull_requests=AsyncMock(
            side_effect=lambda _id, key: ({"SK-3021": POC_PRS, "SK-3180": POC_PRS[:1]}.get(key, []),
                                          key == "SK-3318")),
        enrich_pull_request=AsyncMock(),
    )
    result = await sb.borrow(jira, "SK-3346", FORMS_CREATE["summary"],
                             FORMS_CREATE["description"], "SK-2963")

    assert jira.get_issue_pull_requests.await_count == len(FAMILY)
    assert jira.enrich_pull_request.await_count == len(result["selected"])
    assert 0 < len(result["selected"]) <= sb.MAX_BORROWED_PRS
    assert result["prs_considered"] == len(POC_PRS)
    assert result["dev_status_unavailable"] == ["SK-3318"]
    assert len(result["selected"]) + len(result["prs_dropped"]) == len(POC_PRS)


def test_the_notice_says_how_many_were_borrowed_and_why_the_rest_were_not():
    selected, dropped = _select()
    notice = spec_only_notice({
        "ac_count": 3, "parent_key": "SK-2963", "borrowed_from": ["SK-3021"],
        "sibling_prs_considered": len(POC_PRS),
        "borrowed_prs": [{"key": k, "title": p.title, "url": p.url, "reason": r}
                         for k, p, r in selected],
        "sibling_prs_dropped": dropped,
    })["message"]
    assert f"{len(selected)} pull requests from SK-3021 (of {len(POC_PRS)} under SK-2963)" in notice
    assert f"{len(dropped)} other pull requests under the same parent were considered" in notice
    assert "scoped to prime" in notice


def test_the_notice_when_nothing_qualified_does_not_claim_no_sibling_has_a_pr():
    notice = spec_only_notice({
        "ac_count": 1, "parent_key": "SK-2963", "borrowed_from": [],
        "sibling_prs_considered": 2,
        "sibling_prs_dropped": [
            {"key": "SK-3021", "title": "x", "url": "u1",
             "reason": "its title and branch share no term with SK-3346"},
            {"key": "SK-3021", "title": "y", "url": "u2", "reason": "closed without merging"},
        ],
    })["message"]
    assert "No other ticket" not in notice
    assert "None of the 2 pull requests" in notice
    assert "too few terms in common" in notice and "closed without merging" in notice
