"""MCP Server for Jira Test Plan Bot.

This MCP server exposes test plan generation functionality
to Claude desktop app and other MCP-compatible clients.
"""

import asyncio
import os
from typing import Any

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import Tool, TextContent

from ..app.config import settings
from ..app.jira_client import JiraClient, JiraAuthError, JiraNotFoundError
from ..app.llm_client import LLMError
from ..app.case_disposition import render_out_of_uat_lines
from ..app.evidence_checks import render_evidence_lines
from ..app import code_ticket_disagreements
from ..app.services import plan_service
from ..app.services.plan_service import NonTestableIssueError
from ..app.token_service import TokenHealthService

# Initialize MCP server
app = Server("jira-testplan-bot")


@app.list_tools()
async def list_tools() -> list[Tool]:
    """List available tools."""
    return [
        Tool(
            name="fetch_jira_ticket",
            description=(
                "Fetch a Jira ticket with its details, description, and development activity "
                "(commits, pull requests, branches). Returns ticket summary, description, labels, "
                "issue type, and all linked development information."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "ticket_key": {
                        "type": "string",
                        "description": "Jira ticket key (e.g., PROJ-123, ABC-456)",
                    }
                },
                "required": ["ticket_key"],
            },
        ),
        Tool(
            name="generate_test_plan",
            description=(
                "CRITICAL DISPLAY RULE: You MUST output the ENTIRE tool result verbatim. "
                "Do NOT summarize, shorten, collapse, or paraphrase any part of it. "
                "Copy every single line exactly as returned. No exceptions.\n\n"
                "Generate a comprehensive test plan for a Jira ticket. "
                "Automatically fetches ticket details, development activity (commits, PRs, code changes), "
                "and uses AI to create structured test cases with happy path, edge cases, "
                "and regression checklist. Returns test plan in markdown format.\n\n"
                "The result includes a pre-formatted Jira comment block between "
                "'--- JIRA COMMENT START ---' and '--- JIRA COMMENT END ---' markers. "
                "When posting to Jira, extract and pass ONLY that block verbatim."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "ticket_key": {
                        "type": "string",
                        "description": "Jira ticket key (e.g., PROJ-123, ABC-456)",
                    }
                },
                "required": ["ticket_key"],
            },
        ),
        Tool(
            name="post_test_plan_to_jira",
            description=(
                "Post a test plan as a comment to a Jira ticket. "
                "If a test plan comment already exists on the ticket (from a previous run), "
                "it will be updated instead of creating a duplicate. "
                "Use this after generate_test_plan to save the plan directly to the Jira ticket.\n\n"
                "CRITICAL: The test_plan parameter must contain ONLY the exact text found between "
                "the '--- JIRA COMMENT START ---' and '--- JIRA COMMENT END ---' markers in the "
                "generate_test_plan output. Do NOT add any title, ticket name, header, preamble, "
                "or commentary. Extract and pass that block verbatim."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "ticket_key": {
                        "type": "string",
                        "description": "Jira ticket key (e.g., PROJ-123, ABC-456)",
                    },
                    "test_plan": {
                        "type": "string",
                        "description": (
                            "The exact text between '--- JIRA COMMENT START ---' and "
                            "'--- JIRA COMMENT END ---' from generate_test_plan output. "
                            "No headers, no preamble, no extra text."
                        ),
                    },
                },
                "required": ["ticket_key", "test_plan"],
            },
        ),
        Tool(
            name="check_token_health",
            description=(
                "Check the health status of all configured API tokens "
                "(Jira, Claude/Anthropic, GitHub, Figma). "
                "Returns validation status, error messages, and help URLs for each service."
            ),
            inputSchema={
                "type": "object",
                "properties": {},
            },
        ),
    ]


@app.call_tool()
async def call_tool(name: str, arguments: Any) -> list[TextContent]:
    """Handle tool calls."""

    # Validate environment configuration
    _validate_environment()

    if name == "fetch_jira_ticket":
        return await _fetch_jira_ticket(arguments["ticket_key"])
    elif name == "generate_test_plan":
        return await _generate_test_plan(arguments["ticket_key"])
    elif name == "post_test_plan_to_jira":
        return await _post_test_plan_to_jira(arguments["ticket_key"], arguments["test_plan"])
    elif name == "check_token_health":
        return await _check_token_health()
    else:
        raise ValueError(f"Unknown tool: {name}")


async def _fetch_jira_ticket(ticket_key: str) -> list[TextContent]:
    """Fetch Jira ticket details."""
    try:
        jira_client = JiraClient()
        issue = await jira_client.get_issue(ticket_key)

        # Format the response
        output = [
            f"# {issue.key}: {issue.summary}",
            "",
            f"**Type:** {issue.issue_type}",
            f"**Labels:** {', '.join(issue.labels) if issue.labels else 'None'}",
            "",
            "## Description",
            issue.description or "*No description provided*",
            "",
        ]

        # Add development info if available
        if issue.development_info:
            dev_info = issue.development_info

            if dev_info.pull_requests:
                output.append("## Pull Requests")
                for pr in dev_info.pull_requests:
                    output.append(f"- **{pr.title}** ({pr.status})")
                    output.append(f"  - Branch: {pr.source_branch} → {pr.destination_branch}")
                    output.append(f"  - URL: {pr.url}")
                output.append("")

            if dev_info.commits:
                output.append(f"## Commits ({len(dev_info.commits)} total)")
                for commit in dev_info.commits[:5]:  # Show first 5
                    output.append(f"- {commit.message}")
                if len(dev_info.commits) > 5:
                    output.append(f"  *...and {len(dev_info.commits) - 5} more*")
                output.append("")

            if dev_info.branches:
                output.append("## Branches")
                for branch in dev_info.branches:
                    output.append(f"- {branch}")
                output.append("")

        return [TextContent(type="text", text="\n".join(output))]

    except JiraNotFoundError:
        return [TextContent(
            type="text",
            text=f"❌ Ticket not found: {ticket_key}\n\nPlease check the ticket key and try again."
        )]
    except JiraAuthError as e:
        return [TextContent(
            type="text",
            text=f"❌ Jira authentication failed: {e}\n\nCheck your JIRA_API_TOKEN environment variable."
        )]
    except Exception as e:
        return [TextContent(
            type="text",
            text=f"❌ Error fetching ticket: {e}"
        )]


_SURFACE_LABELS = {
    "backend_http": "Backend / HTTP",
    "web_ui": "Web UI",
    "mobile": "Mobile",
    "cli": "CLI",
    "manual_only": "Manual only",
}


_PROVISIONING_LABELS = {
    "real_record": "real record — confirmed",
    "real_record_unconfirmed": "real record — UNCONFIRMED",
    "stub": "needs a stubbed payload (Engineering)",
    "unreachable": "not producible from live data",
}


def _data_shape_bits(test: dict) -> tuple[str, str, str] | None:
    """(headline, how-to-get-it, evidence) for a case that needs a specific
    input shape, or None when it runs on ordinary data."""
    shape = test.get("data_shape")
    if not isinstance(shape, dict):
        return None
    what = str(shape.get("shape") or "").strip()
    route = str(shape.get("provisioning") or "").strip()
    obtain = str(shape.get("obtain") or "").strip()
    evidence = str(shape.get("evidence") or "").strip()
    if not (what or route or obtain):
        return None
    headline = " — ".join(
        p for p in (what, _PROVISIONING_LABELS.get(route, route)) if p
    )
    return headline, obtain, evidence


def _case_grounding_text(test: dict) -> str:
    """Surface/credentials/environment + verified-vs-assumption, as plain text.

    Mirrors the UI's formatSurfaceJira/formatExpectedVerificationJira so an
    MCP-posted comment carries the same execution and provenance metadata.
    """
    out = ""

    bits = _data_shape_bits(test)
    if bits:
        headline, obtain, evidence = bits
        out += f"Data shape: {headline}\n"
        if obtain:
            out += f"How to get it: {obtain}\n"
        if evidence:
            out += f"Evidence: {evidence}\n"
        out += "\n"
    if test.get("data_ask_unactionable"):
        out += (
            "⚠️ Data ask is not actionable — "
            f"{test.get('data_ask_unactionable_reason') or 'no provisioning route given'}. "
            "Settle whether a real record can produce this shape before sending "
            "anyone to look for one.\n\n"
        )

    runs_on = []
    if test.get("surface"):
        runs_on.append(_SURFACE_LABELS.get(test["surface"], test["surface"]))
    if test.get("credentials"):
        runs_on.append(f"credentials: {test['credentials']}")
    if test.get("environment"):
        runs_on.append(f"environment: {test['environment']}")
    if runs_on:
        out += f"Runs on: {' · '.join(runs_on)}\n\n"

    verified = test.get("expected_verified")
    if verified is True:
        out += f"Expected verified against: {test.get('expected_source') or 'source not cited'}\n\n"
        if test.get("expected_source_unconfirmed"):
            out += (
                "⚠️ Citation unconfirmed — "
                f"{test.get('expected_source_unconfirmed_reason')}. Verify before "
                "treating a failure as a defect.\n\n"
            )
    elif verified is False:
        out += (
            "⚠️ Unverified — assumption. This expected result was not read from the "
            "implementation; confirm against the code before treating a failure as a defect.\n\n"
        )
    return out


_PR_STATE_LABELS = {
    "merged": "merged",
    "open": "open — not yet merged",
    "closed_unmerged": "closed without merging — not used",
    "unknown": "state unconfirmed",
}


def _provenance_text(test_plan_dict: dict) -> str:
    """What the plan was derived from: PR, its state at generation time, SHA.

    Mirrors the UI's "Grounded in" block. A caller acting on the plan
    (a UAT runner, say) needs to know whether a case rests on merged code
    or on a proposal that can still move.
    """
    prov = test_plan_dict.get("source_provenance") or {}
    entries = prov.get("pull_requests") or []
    if not entries:
        return ""
    text = "🔗 GROUNDED IN\n\n"
    if prov.get("grounded_on_unmerged"):
        text += (
            "⚠️ Part of this plan rests on code that has not merged — those cases "
            "describe proposed behaviour and can drift as the PR changes.\n\n"
        )
    for entry in entries:
        repo, number = entry.get("repository"), entry.get("number")
        name = f"{repo}#{number}" if repo and number else (
            entry.get("url") or entry.get("title") or "unidentified PR"
        )
        state = _PR_STATE_LABELS.get(entry.get("state"), entry.get("state") or "unknown")
        from src.app.pr_state_recheck import sha_suffix

        text += f"  • {name} — {state}{sha_suffix(entry)}"
        if entry.get("set_aside"):
            why = entry.get("set_aside_reason")
            text += f" (not this ticket's change, not used{': ' + why if why else ''})"
        elif not entry.get("used_as_grounding"):
            text += " (excluded)"
        text += "\n"
    if any(not e.get("used_as_grounding") and not e.get("set_aside") for e in entries):
        text += (
            "\nClosed-unmerged pull requests were deliberately not used as source.\n"
        )
    note = (prov.get("ticket_scope") or {}).get("note")
    if note:
        text += f"\n⚠️ {note}\n"
    text += "\n════════════════════════════════════════════\n\n"
    return text


def _needs_spec_text(test_plan_dict: dict) -> str:
    """Ungrounded cases, held out of the numbered sections and marked
    non-gradeable so nobody spends a cycle trying to run them."""
    cases = test_plan_dict.get("needs_spec_cases") or []
    if not cases:
        return ""
    text = f"🚧 NEEDS SPEC — NOT VERIFIABLE FROM SOURCE ({len(cases)})\n\n"
    text += (
        "Not test cases. Neither the UI these describe nor their expected results "
        "could be traced to the linked code, so they cannot be marked pass or fail.\n\n"
    )
    for i, case in enumerate(cases, 1):
        text += f"{i}. {case.get('title', 'Untitled case')}\n"
        if case.get("needs_spec_reason"):
            text += f"   {case['needs_spec_reason']}\n"
    text += "\n"
    return text


def _no_source_text(test_plan_dict: dict) -> str:
    """Replaces the plan body when nothing grounded it."""
    text = "🚫 NO IMPLEMENTATION FOUND — NO PLAN GENERATED\n\n"
    text += f"{test_plan_dict.get('no_source_message', '')}\n\n"
    searched = test_plan_dict.get("searched") or []
    if searched:
        text += "Searched:\n"
        for item in searched:
            text += f"  • {item}\n"
        text += "\n"
    text += _provenance_text(test_plan_dict)
    return text


def _format_test_plan_for_jira(test_plan_dict: dict) -> str:
    """Format test plan identically to the UI's formatTestPlanAsJira() function."""
    if test_plan_dict.get("no_source"):
        return _no_source_text(test_plan_dict)

    evidence = "\n".join(render_evidence_lines(test_plan_dict, markdown=False)).strip()
    # Rule AV first, as formatTestPlanAsJira does; empty (no heading) when no rows.
    jira = code_ticket_disagreements.jira_text(test_plan_dict)
    jira += (evidence + "\n\n════════════════════════════════════════════\n\n" if evidence else "")
    jira += _provenance_text(test_plan_dict)

    if test_plan_dict.get("happy_path"):
        jira += "✅ HAPPY PATH TEST CASES\n\n"
        for index, test in enumerate(test_plan_dict["happy_path"]):
            title = f"**{index + 1}. {test['title']}"
            if test.get("priority"):
                priority = test["priority"]
                emoji = "🔴" if priority == "critical" else "🟡" if priority == "high" else "🟢"
                title += f" {emoji} {priority.upper()}"
            title += "**"
            jira += f"{title}\n\n"
            if test.get("needs_manual_verification"):
                jira += "⚠️ Needs manual verification — AC element not found in PR diff/testID reference. See UI Grounding Warnings.\n\n"
            if test.get("steps"):
                jira += "Steps:\n"
                for step_index, step in enumerate(test["steps"]):
                    jira += f"{step_index + 1}. {step}\n"
                jira += "\n"
            if test.get("expected"):
                jira += f"Expected Result: {test['expected']}\n\n"
            if test.get("test_data"):
                jira += f"Test Data: {test['test_data']}\n\n"
            jira += _case_grounding_text(test)
            jira += "────────────────────────────────────────────\n\n"

    if test_plan_dict.get("edge_cases"):
        jira += "🔍 EDGE CASES & ERROR SCENARIOS\n\n"
        for index, test in enumerate(test_plan_dict["edge_cases"]):
            title = f"**{index + 1}. {test['title']}"
            if test.get("priority"):
                priority = test["priority"]
                emoji = "🔴" if priority == "critical" else "🟡" if priority == "high" else "🟢"
                title += f" {emoji} {priority.upper()}"
            if test.get("category"):
                title += f" [{test['category']}]"
            title += "**"
            jira += f"{title}\n\n"
            if test.get("needs_manual_verification"):
                jira += "⚠️ Needs manual verification — AC element not found in PR diff/testID reference. See UI Grounding Warnings.\n\n"
            if test.get("steps"):
                jira += "Steps:\n"
                for step_index, step in enumerate(test["steps"]):
                    jira += f"{step_index + 1}. {step}\n"
                jira += "\n"
            if test.get("expected"):
                jira += f"Expected Result: {test['expected']}\n\n"
            if test.get("test_data"):
                jira += f"Test Data: {test['test_data']}\n\n"
            jira += _case_grounding_text(test)
            jira += "────────────────────────────────────────────\n\n"

    if test_plan_dict.get("integration_tests"):
        jira += "🔗 INTEGRATION & BACKEND TESTS\n\n"
        for index, test in enumerate(test_plan_dict["integration_tests"]):
            title = f"**{index + 1}. {test['title']}"
            if test.get("priority"):
                priority = test["priority"]
                emoji = "🔴" if priority == "critical" else "🟡" if priority == "high" else "🟢"
                title += f" {emoji} {priority.upper()}"
            title += "**"
            jira += f"{title}\n\n"
            if test.get("needs_manual_verification"):
                jira += "⚠️ Needs manual verification — AC element not found in PR diff/testID reference. See UI Grounding Warnings.\n\n"
            if test.get("steps"):
                jira += "Steps:\n"
                for step_index, step in enumerate(test["steps"]):
                    jira += f"{step_index + 1}. {step}\n"
                jira += "\n"
            if test.get("expected"):
                jira += f"Expected Result: {test['expected']}\n\n"
            if test.get("test_data"):
                jira += f"Test Data: {test['test_data']}\n\n"
            jira += _case_grounding_text(test)
            jira += "────────────────────────────────────────────\n\n"

    if test_plan_dict.get("security_negative_tests"):
        jira += "🔐 SECURITY NEGATIVE TESTS\n\n"
        jira += (
            "API-level — run with curl/Postman/a Playwright request context, "
            "not the app UI. One principal and one protocol per case, on "
            "purpose.\n\n"
        )
        for index, test in enumerate(test_plan_dict["security_negative_tests"]):
            title = f"**{index + 1}. {test['title']}"
            if test.get("priority"):
                priority = test["priority"]
                emoji = "🔴" if priority == "critical" else "🟡" if priority == "high" else "🟢"
                title += f" {emoji} {priority.upper()}"
            title += "**"
            jira += f"{title}\n\n"
            if test.get("persona"):
                jira += f"Runs as: {test['persona']}\n\n"
            request = test.get("request")
            if isinstance(request, dict):
                call = " ".join(
                    str(request[k]).strip()
                    for k in ("method", "route")
                    if isinstance(request.get(k), str) and request[k].strip()
                )
                if call:
                    jira += f"Request: `{call}`\n\n"
                if request.get("params"):
                    jira += f"Params: `{request['params']}`\n\n"
                if request.get("auth"):
                    jira += f"Auth: {request['auth']}\n\n"
            if test.get("preconditions"):
                jira += f"Preconditions: {test['preconditions']}\n\n"
            if test.get("steps"):
                jira += "Steps:\n"
                for step_index, step in enumerate(test["steps"]):
                    jira += f"{step_index + 1}. {step}\n"
                jira += "\n"
            if test.get("expected"):
                jira += f"Expected Result: {test['expected']}\n\n"
            if test.get("test_data"):
                jira += f"Test Data: {test['test_data']}\n\n"
            jira += _case_grounding_text(test)
            jira += "────────────────────────────────────────────\n\n"
    if test_plan_dict.get("regression_checklist"):
        jira += "🔄 REGRESSION CHECKLIST\n\n"
        for item in test_plan_dict["regression_checklist"]:
            jira += f"  • {item}\n"
        jira += "\n"

    if test_plan_dict.get("risks_and_gaps"):
        jira += "⚠️ RISKS / GAPS OBSERVED\n\n"
        jira += "Not test cases — gaps in the ticket itself that no case can mark pass or fail.\n\n"
        for gap in test_plan_dict["risks_and_gaps"]:
            if isinstance(gap, str):
                jira += f"  • {gap}\n"
                continue
            prefix = "Follow-up, not counted: " if gap.get("follow_up") else ""
            jira += f"  • {prefix}{gap.get('gap', 'Unnamed gap')}\n"
            if gap.get("impact"):
                jira += f"    Impact: {gap['impact']}\n"
            if gap.get("evidence"):
                jira += f"    Evidence: {gap['evidence']}\n"
            if gap.get("owner"):
                jira += f"    Owner: {gap['owner']}\n"
            if gap.get("suggested_ticket"):
                jira += f"    Suggested ticket: {gap['suggested_ticket']}\n"
        jira += "\n"

    jira += _needs_spec_text(test_plan_dict)
    out_of_uat = render_out_of_uat_lines(test_plan_dict, markdown=False)
    if out_of_uat:
        jira += "\n".join(out_of_uat) + "\n"

    return jira


async def _generate_test_plan(ticket_key: str) -> list[TextContent]:
    """Generate test plan for a Jira ticket.

    Delegates to ``plan_service.generate_for_ticket``, which is the same
    pipeline the web UI runs — deliverable classifier, generation, the four
    post-generation critics, AC coverage and run persistence. This function
    used to assemble its own context and call ``llm.generate_test_plan``
    directly, which meant MCP-generated plans silently carried no critic
    badges, no AC coverage and no run history.
    """
    try:
        test_plan_dict = await plan_service.generate_for_ticket(ticket_key, trigger="mcp")

        # Build Jira-formatted block (same as UI's formatTestPlanAsJira)
        jira_text = _format_test_plan_for_jira(test_plan_dict)

        # Nothing grounded this ticket, so there is no plan to display —
        # only the report of what was searched for and not found.
        if test_plan_dict.get("no_source"):
            return [
                TextContent(
                    type="text",
                    text=(
                        f"🚫 **No implementation found for {ticket_key}** — "
                        "no test plan generated.\n\n"
                        + _no_source_text(test_plan_dict)
                    ),
                )
            ]

        # Build markdown display for Claude Desktop
        output = [
            "📋 **COMPLETE TEST PLAN** - Display this entire document without summarizing",
            "",
        ]
        output.extend(render_evidence_lines(test_plan_dict, markdown=True))
        provenance = _provenance_text(test_plan_dict).strip()
        if provenance:
            output.append(provenance)
            output.append("")

        def _render_section(heading: str, cases: list[dict]) -> None:
            output.append(heading)
            output.append("")
            for i, test in enumerate(cases, 1):
                output.append(f"### Test {i}: {test['title']}")
                output.append("")
                if test.get("needs_manual_verification"):
                    output.append(
                        "> ⚠️ **Needs manual verification** — the AC element referenced here could not be verified in the PR diff or testID reference."
                    )
                    output.append("")
                output.append("**Steps:**")
                for step_num, step in enumerate(test.get("steps", []), 1):
                    output.append(f"{step_num}. {step}")
                output.append("")
                output.append("**Expected Result:**")
                output.append(test.get("expected", ""))
                output.append("")
                grounding = _case_grounding_text(test).strip()
                if grounding:
                    output.append(grounding)
                    output.append("")

        if test_plan_dict.get("happy_path"):
            _render_section("## Happy Path Test Cases", test_plan_dict["happy_path"])
        if test_plan_dict.get("edge_cases"):
            _render_section("## Edge Cases", test_plan_dict["edge_cases"])
        if test_plan_dict.get("integration_tests"):
            _render_section(
                "## Integration & Backend Tests", test_plan_dict["integration_tests"]
            )

        if test_plan_dict.get("security_negative_tests"):
            _render_section(
                "## Security Negative Tests",
                test_plan_dict["security_negative_tests"],
            )

        if test_plan_dict.get("regression_checklist"):
            output.append("## Regression Checklist")
            output.append("")
            for item in test_plan_dict["regression_checklist"]:
                output.append(f"- {item}")
            output.append("")

        # Surface the critics' verdicts — the reason this path goes through
        # plan_service at all. A caller acting on the plan (e.g. a UAT
        # runner) needs to know which cases the pipeline couldn't ground.
        gaps = test_plan_dict.get("risks_and_gaps") or []
        if gaps:
            output.append("## Risks / Gaps Observed")
            output.append("")
            output.append(
                "_Not test cases — gaps in the ticket itself that no case can mark pass or fail._"
            )
            output.append("")
            for gap in gaps:
                if isinstance(gap, str):
                    output.append(f"- {gap}")
                    continue
                prefix = "Follow-up, not counted: " if gap.get("follow_up") else ""
                line = f"- {prefix}**{gap.get('gap', 'Unnamed gap')}**"
                if gap.get("impact"):
                    line += f" — {gap['impact']}"
                if gap.get("evidence"):
                    line += f" (`{gap['evidence']}`)"
                if gap.get("owner"):
                    line += f" Owner: {gap['owner']}."
                if gap.get("suggested_ticket"):
                    line += f" Suggested ticket: {gap['suggested_ticket']}."
                output.append(line)
            output.append("")

        needs_spec = _needs_spec_text(test_plan_dict).strip()
        if needs_spec:
            output.append(needs_spec)
            output.append("")
        output.extend(render_out_of_uat_lines(test_plan_dict, markdown=False))

        warnings = test_plan_dict.get("grounding_warnings") or []
        if warnings:
            output.append("## Grounding Warnings")
            output.append("")
            for w in warnings:
                severity = str(w.get("severity", "warn")).upper()
                output.append(f"- **{severity}** — {w.get('message', w)}")
            output.append("")

        coverage = test_plan_dict.get("ac_coverage") or {}
        uncovered = coverage.get("uncovered_acs") or []
        if uncovered:
            output.append("## Uncovered Acceptance Criteria")
            output.append("")
            for ac in uncovered:
                output.append(f"- {ac.get('id', '')}: {ac.get('text', ac)}")
            output.append("")

        output.append("---")
        output.append("")
        output.append(f"*Generated with {settings.llm_model}*")
        if test_plan_dict.get("plan_id"):
            output.append(
                f"*Run persisted as plan {test_plan_dict['plan_id']} "
                f"(version {test_plan_dict.get('version', '?')})*"
            )
        output.append("")
        output.append("--- JIRA COMMENT START ---")
        output.append(jira_text.rstrip())
        output.append("--- JIRA COMMENT END ---")

        return [TextContent(type="text", text="\n".join(output))]

    except NonTestableIssueError as e:
        return [TextContent(type="text", text=f"❌ {e}")]
    except JiraNotFoundError:
        return [TextContent(
            type="text",
            text=f"❌ Ticket not found: {ticket_key}\n\nPlease check the ticket key and try again."
        )]
    except JiraAuthError as e:
        return [TextContent(
            type="text",
            text=f"❌ Jira authentication failed: {e}\n\nCheck your JIRA_API_TOKEN environment variable."
        )]
    except LLMError as e:
        return [TextContent(
            type="text",
            text=f"❌ Test plan generation failed: {e}\n\nCheck your ANTHROPIC_API_KEY environment variable."
        )]
    except Exception as e:
        return [TextContent(
            type="text",
            text=f"❌ Error generating test plan: {e}"
        )]


async def _post_test_plan_to_jira(ticket_key: str, test_plan: str) -> list[TextContent]:
    """Post a test plan as a comment to a Jira ticket."""
    try:
        jira_client = JiraClient()
        result = await jira_client.post_comment(ticket_key, test_plan)

        action = "updated on" if result.get("updated") else "posted to"
        parts = result.get("parts", 1)
        posted = result.get("posted_parts", parts)
        # A plan too big for one Jira comment is split across several. Saying
        # only "posted" would leave the caller thinking it is one comment, and
        # a post that stopped partway has to say how far it got.
        spread = f" across {parts} comments" if parts > 1 else ""
        if result.get("attachment_filename"):
            spread += f" as an index, full plan attached as {result['attachment_filename']}"
        elif result.get("attachment_error"):
            spread += f" (could not attach the full plan: {result['attachment_error']})"
        if posted < parts:
            why = f" ({result['part_error']})" if result.get("part_error") else ""
            text = (
                f"⚠️ Test plan {action} {ticket_key}, but only {posted} of {parts} "
                f"comments landed{why} — the ticket has part of the plan."
            )
        elif result.get("truncated"):
            text = (
                f"⚠️ Test plan {action} {ticket_key}{spread}, but it was still too "
                f"long for Jira and the last comment was cut short."
            )
        else:
            text = (
                f"✅ Test plan {action} {ticket_key}{spread} "
                f"(comment ID: {result.get('id')})"
            )
        return [TextContent(type="text", text=text)]

    except JiraNotFoundError:
        return [TextContent(
            type="text",
            text=f"❌ Ticket not found: {ticket_key}\n\nPlease check the ticket key and try again."
        )]
    except JiraAuthError as e:
        return [TextContent(
            type="text",
            text=f"❌ Jira authentication failed: {e}\n\nCheck your JIRA_API_TOKEN environment variable."
        )]
    except Exception as e:
        return [TextContent(
            type="text",
            text=f"❌ Error posting test plan: {e}"
        )]


async def _check_token_health() -> list[TextContent]:
    """Check health status of all API tokens."""
    try:
        token_service = TokenHealthService()
        token_statuses = await token_service.validate_all_tokens()

        output = ["# API Token Health Status", ""]

        for status in token_statuses:
            if status.is_valid:
                output.append(f"✅ **{status.service_name}**: Valid")
                if status.details:
                    for key, value in status.details.items():
                        output.append(f"   - {key}: {value}")
            else:
                icon = "❌" if status.is_required else "⚠️"
                output.append(f"{icon} **{status.service_name}**: {status.error_type}")
                output.append(f"   - Error: {status.error_message}")
                output.append(f"   - Help: {status.help_url}")
            output.append("")

        # Overall status
        all_required_valid = all(
            status.is_valid for status in token_statuses if status.is_required
        )

        if all_required_valid:
            output.append("✅ **Overall Status:** All required services are configured correctly")
        else:
            output.append("❌ **Overall Status:** Some required services have issues")

        return [TextContent(type="text", text="\n".join(output))]

    except Exception as e:
        return [TextContent(
            type="text",
            text=f"❌ Error checking token health: {e}"
        )]


def _validate_environment():
    """Validate that required environment variables are set."""
    required_vars = {
        "JIRA_URL": "Jira base URL (e.g., https://company.atlassian.net)",
        "JIRA_USERNAME": "Jira account email",
        "JIRA_API_TOKEN": "Jira API token",
        "ANTHROPIC_API_KEY": "Anthropic/Claude API key",
    }

    # No LLM_PROVIDER/LLM_MODEL defaults are written here on purpose. Settings
    # already defaults them, and an env var written at startup outranks the
    # user's .env in pydantic-settings — so "helpfully" filling one in is how
    # a configured LLM_MODEL silently stopped taking effect.

    missing = []
    for var, description in required_vars.items():
        if not os.getenv(var):
            missing.append(f"  - {var}: {description}")

    if missing:
        error_msg = (
            "Missing required environment variables:\n" + "\n".join(missing) +
            "\n\nPlease set these variables before running the MCP server."
        )
        raise ValueError(error_msg)


async def _async_main():
    """Main async entry point."""
    # Run the server
    # Note: Environment variables will be passed by Claude desktop
    # and validated when tools are called
    async with stdio_server() as (read_stream, write_stream):
        await app.run(
            read_stream,
            write_stream,
            app.create_initialization_options()
        )


def main():
    """Main entry point for the MCP server."""
    asyncio.run(_async_main())


if __name__ == "__main__":
    main()
