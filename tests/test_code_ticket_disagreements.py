"""Rule AV: the "Where Code & Ticket Disagree" table at the top of a plan.

From the 2026-12-31 benchmark (a raw agent's best habit was an opening table of
where the code differs from the ticket). These pin:

* the prompt asks for 0-4 rows, each citing a read file, and never padding;
* the save-time check drops rows whose code source the generator never read;
* every renderer (Python markdown, Python/MCP Jira text, the JS formatter the
  backend runs under node) shows a table first when there are rows, and no
  heading at all when there are none;
* the Jira text becomes a real ADF table, and a table never lands inside a
  nestedExpand (ADF forbids it there);
* a stored plan without the field still loads and renders;
* the field changes neither the progress key nor coverage review.
"""

from __future__ import annotations

import copy
import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.app import code_ticket_disagreements as av
from src.app.jira_client import TEST_PLAN_MARKER, _wrap_body_in_expand, markdown_to_adf
from src.app.llm_client import SUBMIT_TEST_PLAN_TOOL, SYSTEM_PROMPT
from src.app.services import progress_key
from src.app.services.plan_replacement import coverage_problem
from src.app.services.plan_service import _record_disagreements

ROW = {
    "jira_says": "Agents see the new Coach tab",
    "code_shows": "The tab renders only when coachTab is on, and it defaults to off",
    "code_source": "src/flags/defaults.ts:42",
    "qa_impact": "Turn coachTab on for the test account first",
}
ROW_PIPE = {
    "jira_says": "Upload accepts PDF | DOCX",
    "code_shows": "Only PDF is accepted",
    "code_source": "acme/api:src/upload/validate.ts:18 — the allow list",
    "qa_impact": "Mark the DOCX case blocked; ask the owner",
}


def _plan(**extra) -> dict:
    """A stored plan body as saved before rule AV (no disagreement field)."""
    body = {
        "ticket_key": "SK-1",
        "happy_path": [{"title": "Open the Coach tab", "steps": ["Tap Coach"], "expected": "Tab opens"}],
        "edge_cases": [{"title": "Flag off", "steps": ["Open app"], "expected": "No tab"}],
        "integration_tests": [],
        "regression_checklist": ["🔴 Home still loads"],
        "risks_and_gaps": [],
    }
    body.update(extra)
    return body


# --- prompt ------------------------------------------------------------------


def test_prompt_asks_for_the_table_with_read_file_citations_and_no_padding():
    assert "WHERE CODE & TICKET DISAGREE (rule AV)" in SYSTEM_PROMPT
    assert "`code_ticket_disagreements`" in SYSTEM_PROMPT
    assert "0 TO 4 ROWS, NEVER PADDED" in SYSTEM_PROMPT
    assert "Emit an EMPTY array when the code matches the ticket" in SYSTEM_PROMPT
    assert "a row citing anything else is removed before the plan is" in SYSTEM_PROMPT
    # In the JSON template and the self-check too.
    assert '"code_ticket_disagreements": [' in SYSTEM_PROMPT
    assert "it is empty when the code matches the ticket (AV)" in SYSTEM_PROMPT


def test_tool_schema_has_the_optional_field_with_required_row_keys():
    schema = SUBMIT_TEST_PLAN_TOOL["input_schema"]
    prop = schema["properties"]["code_ticket_disagreements"]
    assert prop["type"] == "array"
    assert set(prop["items"]["required"]) == {"jira_says", "code_shows", "code_source", "qa_impact"}
    assert "code_ticket_disagreements" not in schema.get("required", [])


# --- save-time check -----------------------------------------------------------


def test_check_keeps_rows_citing_a_read_file_and_drops_the_rest():
    other = {**ROW, "jira_says": "Search is instant", "code_source": "src/search/never_read.ts:9"}
    plan = SimpleNamespace(code_ticket_disagreements=[ROW, ROW_PIPE, other])
    dropped = av.check_code_ticket_disagreements(
        plan, {"app/src/flags/defaults.ts", "src/upload/validate.ts"})
    assert [r["jira_says"] for r in plan.code_ticket_disagreements] == [ROW["jira_says"], ROW_PIPE["jira_says"]]
    assert dropped == [{"reason": "source_not_read", "jira_says": "Search is instant",
                        "code_source": "src/search/never_read.ts:9"}]


def test_check_drops_incomplete_rows_caps_at_four_and_empties_to_none():
    rows = [dict(ROW, jira_says=f"AC{i}") for i in range(6)] + [{"jira_says": "half a row"}]
    plan = SimpleNamespace(code_ticket_disagreements=rows)
    dropped = av.check_code_ticket_disagreements(plan, {"src/flags/defaults.ts"})
    assert len(plan.code_ticket_disagreements) == av.MAX_ROWS
    assert {"reason": "incomplete", "count": 1} in dropped
    assert {"reason": "over_limit", "count": 2} in dropped

    nothing_read = SimpleNamespace(code_ticket_disagreements=[ROW])
    av.check_code_ticket_disagreements(nothing_read, set())
    assert nothing_read.code_ticket_disagreements is None


def test_a_ticket_or_comment_is_never_a_code_source():
    for source in ("ticket description", "comment 10234", "PR #12 description", ""):
        assert not av.source_was_read(source, {"description", "src/x.ts"})


def test_removed_rows_join_the_grounding_reread_findings():
    provenance: dict = {}
    _record_disagreements(provenance, [
        {"reason": "source_not_read", "jira_says": "Search is instant", "code_source": "x.ts:9"},
        {"reason": "incomplete", "count": 1},
    ])
    assert len(provenance["code_ticket_disagreements_dropped"]) == 2
    (finding,) = provenance["plan_recheck"]["findings"]
    assert finding["rule"] == "AV" and finding["action"] == "removed"
    assert "x.ts:9" in finding["reason"]


# --- Python renderers ------------------------------------------------------------


def test_markdown_renders_a_table_with_escaped_pipes():
    md = av.markdown_table(_plan(code_ticket_disagreements=[ROW, ROW_PIPE]))
    assert md.startswith("## ⚖️ Where Code & Ticket Disagree (2)\n\n| Jira says | Code shows | QA impact |\n|---|---|---|\n")
    assert "| Agents see the new Coach tab | The tab renders only when coachTab is on, and it defaults to off (`src/flags/defaults.ts:42`) |" in md
    assert "Upload accepts PDF \\| DOCX" in md


@pytest.mark.parametrize("value", [None, [], [{"jira_says": "only one key"}], "not a list"])
def test_no_rows_means_no_heading_anywhere(value):
    plan = _plan() if value is None else _plan(code_ticket_disagreements=value)
    assert av.markdown_table(plan) == ""
    assert av.jira_text(plan) == ""

    from src.cli.commands.generate_cmd import _format_test_plan
    from src.mcp_server.server import _format_test_plan_for_jira

    for text in (_format_test_plan(plan, "markdown", "SK-1"), _format_test_plan(plan, "jira", "SK-1"),
                 _format_test_plan_for_jira(plan)):
        assert "Disagree" not in text and "DISAGREE" not in text


def test_cli_and_mcp_put_the_table_first():
    from src.cli.commands.generate_cmd import _format_test_plan
    from src.mcp_server.server import _format_test_plan_for_jira

    plan = _plan(code_ticket_disagreements=[ROW])
    md = _format_test_plan(plan, "markdown", "SK-1")
    assert md.index("Where Code & Ticket Disagree") < md.index("Happy Path")
    jira = _format_test_plan_for_jira(plan)
    assert jira.startswith("⚖️ WHERE CODE & TICKET DISAGREE (1)\n\n| Jira says |")
    assert jira.index("DISAGREE") < jira.index("HAPPY PATH")


# --- Jira ADF ------------------------------------------------------------------------


def _jira_adf(body: str) -> dict:
    return _wrap_body_in_expand(markdown_to_adf(f"{TEST_PLAN_MARKER}\n\n{body}"))


def test_jira_text_becomes_an_adf_table_at_the_top_of_the_expand():
    adf = _jira_adf(av.jira_text(_plan(code_ticket_disagreements=[ROW, ROW_PIPE])))
    inner = adf["content"][1]["content"]
    table = next(n for n in inner if n["type"] == "table")
    header, *rows = table["content"]
    assert [c["type"] for c in header["content"]] == ["tableHeader"] * 3
    assert len(rows) == 2
    first_cell_text = "".join(t["text"] for t in rows[1]["content"][0]["content"][0]["content"])
    assert first_cell_text == "Upload accepts PDF | DOCX"
    code_marks = [t for t in rows[0]["content"][1]["content"][0]["content"] if t.get("marks")]
    assert code_marks[0]["text"] == "src/flags/defaults.ts:42"
    assert code_marks[0]["marks"] == [{"type": "code"}]


def test_a_table_inside_a_case_is_flattened_because_nested_expands_forbid_tables():
    body = "✅ HAPPY PATH TEST CASES\n\n**1. A case**\n\n| a | b |\n|---|---|\n| 1 | 2 |\n"
    adf = _jira_adf(body)
    nested = next(n for n in adf["content"][1]["content"] if n["type"] == "nestedExpand")
    assert all(n["type"] != "table" for n in nested["content"])
    texts = ["".join(t.get("text", "") for t in n.get("content", [])) for n in nested["content"]]
    assert "1 | 2" in texts


def test_lines_with_pipes_but_no_separator_stay_paragraphs():
    adf = markdown_to_adf("| not a table |\nnext line")
    assert [n["type"] for n in adf["content"]] == ["paragraph", "paragraph"]


# --- backward compatibility and the progress key ---------------------------------------


def test_field_changes_neither_the_progress_key_nor_case_ids():
    old = _plan()
    new = _plan(code_ticket_disagreements=[ROW, ROW_PIPE])
    assert progress_key.fingerprint(old) == progress_key.fingerprint(new)
    assert progress_key.build_progress_key(["SK-1"], old) == progress_key.build_progress_key(["SK-1"], new)
    assert progress_key.case_index(old) == progress_key.case_index(new)


def test_field_does_not_trigger_coverage_review():
    old = _plan()
    new = copy.deepcopy(old)
    new["code_ticket_disagreements"] = [ROW]
    assert coverage_problem(old, new) is None
    assert coverage_problem(new, old) is None


def test_a_stored_plan_without_the_field_still_renders():
    old = json.loads(json.dumps(_plan()))  # as read back from the plans table
    assert av.rows_of(old) == []
    from src.mcp_server.server import _format_test_plan_for_jira

    assert "HAPPY PATH" in _format_test_plan_for_jira(old)


# --- parity with the JS formatter the backend runs under node ---------------------------

FORMATTER = Path(__file__).resolve().parents[1] / "frontend" / "scripts" / "format-plan-jira.mjs"


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node")
@pytest.mark.parametrize("rows", [[ROW, ROW_PIPE], []])
def test_js_jira_formatter_opens_with_the_same_section_as_python(rows):
    plan = _plan(code_ticket_disagreements=rows)
    out = subprocess.run(
        ["node", str(FORMATTER)], input=json.dumps({"plan": plan}), capture_output=True,
        text=True, check=True, timeout=30,
    ).stdout
    expected = av.jira_text(plan)
    if rows:
        assert out.startswith(expected)
    else:
        assert expected == "" and "DISAGREE" not in out
