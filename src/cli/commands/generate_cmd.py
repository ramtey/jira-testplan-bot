"""Generate command for creating test plans."""

import asyncio
import json
from pathlib import Path
from typing import List, Optional

import typer
from rich.console import Console
from rich.markdown import Markdown
from rich.panel import Panel
from rich.progress import Progress, SpinnerColumn, TextColumn
from rich.syntax import Syntax
from typing_extensions import Annotated

from ..cli_config import config_manager
from ...app.case_disposition import render_out_of_uat_lines
from ...app.jira_client import (
    JiraAuthError,
    JiraClient,
    JiraConnectionError,
    JiraNotFoundError,
)
from ...app.llm_client import LLMError
from ...app.models import GenerateTestPlanRequest
from ...app.evidence_checks import render_evidence_lines
from ...app import code_ticket_disagreements
from ...app.services import plan_service
from ...app.services.plan_service import NonTestableIssueError

console = Console()


def generate(
    ticket_keys: Annotated[
        List[str], typer.Argument(help="Jira ticket key(s) (e.g., PROJ-123)")
    ],
    output: Annotated[
        Optional[Path],
        typer.Option(
            "--output",
            "-o",
            help="Output file path (default: display in terminal)",
        ),
    ] = None,
    format: Annotated[
        str,
        typer.Option(
            "--format",
            "-f",
            help="Output format: markdown, jira, or json",
        ),
    ] = "markdown",
    post_to_jira: Annotated[
        bool,
        typer.Option(
            "--post-to-jira",
            help="Post test plan as a Jira comment",
        ),
    ] = False,
    copy: Annotated[
        bool,
        typer.Option(
            "--copy",
            "-c",
            help="Copy output to clipboard (requires pbcopy/xclip)",
        ),
    ] = False,
    quiet: Annotated[
        bool,
        typer.Option(
            "--quiet",
            "-q",
            help="Minimal output (useful for scripting)",
        ),
    ] = False,
    verbose: Annotated[
        bool,
        typer.Option(
            "--verbose",
            "-v",
            help="Show detailed output and API calls",
        ),
    ] = False,
):
    """
    Generate comprehensive test plans from Jira tickets.

    Automatically uses:
        - Ticket details and description
        - Development activity (commits, PRs)
        - Code changes from pull requests
        - PR discussions and reviews
        - Repository documentation
        - Figma design context (if available)

    Examples:
        testplan generate PROJ-123
        testplan generate PROJ-123 -o plan.md
        testplan generate PROJ-123 --post-to-jira
        testplan generate PROJ-123 PROJ-124 PROJ-125
    """
    # Validate format
    valid_formats = ["markdown", "jira", "json"]
    if format not in valid_formats:
        console.print(
            f"[red]✗ Invalid format:[/red] {format}. Choose from: {', '.join(valid_formats)}"
        )
        raise typer.Exit(1)

    # Check if configuration exists
    if not config_manager.is_configured():
        console.print("[red]✗ Configuration incomplete![/red]")
        console.print(
            "\nRun [cyan]testplan config set[/cyan] to configure your API tokens."
        )
        raise typer.Exit(1)

    # Load configuration and set environment variables
    config = config_manager.load()
    import os

    os.environ["JIRA_URL"] = config.jira_url or ""
    os.environ["JIRA_USERNAME"] = config.jira_email or ""
    os.environ["JIRA_API_TOKEN"] = config.jira_token or ""
    os.environ["ANTHROPIC_API_KEY"] = config.anthropic_key or ""
    os.environ["GITHUB_TOKEN"] = config.github_token or ""
    os.environ["FIGMA_TOKEN"] = config.figma_token or ""
    os.environ["LLM_PROVIDER"] = "claude"
    # LLM_MODEL is deliberately not set: Settings resolves env > .env >
    # DEFAULT_CLAUDE_MODEL, and writing it here pinned the CLI to one model
    # while the API and watcher followed .env.

    # Process each ticket
    for ticket_key in ticket_keys:
        if not quiet:
            console.print(f"\n[bold blue]Processing {ticket_key}...[/bold blue]")

        try:
            # Fetch ticket
            if verbose:
                console.print(f"[dim]Fetching ticket from Jira...[/dim]")

            jira_client = JiraClient()
            issue = asyncio.run(jira_client.get_issue(ticket_key))

            if not quiet:
                console.print(f"[green]✓[/green] Ticket fetched: {issue.summary}")

            # Generate test plan
            if not quiet:
                console.print(
                    "[bold blue]Generating test plan with Claude Opus 4.5...[/bold blue]"
                )

            with Progress(
                SpinnerColumn(),
                TextColumn("[progress.description]{task.description}"),
                console=console,
            ) as progress:
                task = progress.add_task("Analyzing ticket and generating tests...", total=None)

                # One call through plan_service — the same pipeline the web
                # UI runs (deliverable classifier, four post-generation
                # critics, AC coverage, run persistence). This block used to
                # assemble its own context and call llm.generate_test_plan
                # directly, so CLI plans silently carried no critic badges
                # and no AC coverage.
                test_plan_dict = asyncio.run(
                    plan_service.generate_single(
                        GenerateTestPlanRequest(
                            **plan_service.prompt_payload(
                                plan_service.serialize_issue(issue)
                            )
                        ),
                        trigger="cli",
                    )
                )

                progress.remove_task(task)

            if not quiet:
                console.print("[green]✓[/green] Test plan generated successfully!")

            # Format output
            formatted_output = _format_test_plan(test_plan_dict, format, issue.key)

            # Handle output
            if output:
                # Save to file
                output.write_text(formatted_output)
                if not quiet:
                    console.print(f"[green]✓[/green] Saved to: {output}")
            elif quiet:
                # Just print the raw output
                print(formatted_output)
            else:
                # Display in terminal with rich formatting
                console.print("\n")
                console.print(Panel(f"[bold]Test Plan for {issue.key}[/bold]", border_style="blue"))
                console.print()

                if format == "json":
                    syntax = Syntax(formatted_output, "json", theme="monokai")
                    console.print(syntax)
                else:
                    console.print(Markdown(formatted_output))

            # Copy to clipboard if requested
            if copy:
                _copy_to_clipboard(formatted_output)
                if not quiet:
                    console.print("[green]✓[/green] Copied to clipboard")

            # Post to Jira if requested
            if post_to_jira:
                if verbose:
                    console.print("[dim]Posting to Jira...[/dim]")

                # Use Jira format for posting
                jira_formatted = _format_test_plan(test_plan_dict, "jira", issue.key)
                result = asyncio.run(jira_client.post_comment(issue.key, jira_formatted))

                if not quiet:
                    verb = "updated in" if result.get("updated") else "posted to"
                    parts = result.get("parts", 1)
                    posted = result.get("posted_parts", parts)
                    spread = f" across {parts} comments" if parts > 1 else ""
                    if posted < parts:
                        console.print(
                            f"[yellow]![/yellow] Test plan {verb} Jira, but only "
                            f"{posted} of {parts} comments landed"
                        )
                    elif result.get("truncated"):
                        console.print(
                            f"[yellow]![/yellow] Test plan {verb} Jira{spread}, "
                            f"but the last comment was cut short"
                        )
                    else:
                        console.print(f"[green]✓[/green] Test plan {verb} Jira{spread}")

        except NonTestableIssueError as e:
            # Epic. A per-ticket condition, so a batch skips it and
            # keeps going rather than aborting the whole run.
            console.print(f"[yellow]⊘ Skipped:[/yellow] {e}")
            if len(ticket_keys) == 1:
                raise typer.Exit(1)
            continue
        except JiraNotFoundError:
            console.print(f"[red]✗ Ticket not found:[/red] {ticket_key}")
            if len(ticket_keys) == 1:
                raise typer.Exit(1)
            continue
        except JiraAuthError as e:
            console.print(f"[red]✗ Jira authentication failed:[/red] {e}")
            raise typer.Exit(1)
        except LLMError as e:
            console.print(f"[red]✗ LLM generation failed:[/red] {e}")
            raise typer.Exit(1)
        except Exception as e:
            console.print(f"[red]✗ Unexpected error:[/red] {e}")
            if verbose:
                import traceback

                console.print("[dim]" + traceback.format_exc() + "[/dim]")
            raise typer.Exit(1)

    if not quiet and len(ticket_keys) > 1:
        console.print(f"\n[green]✓ Processed {len(ticket_keys)} tickets successfully![/green]")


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


def _case_grounding_lines(test: dict, format: str) -> list[str]:
    """Surface/credentials/environment + the verified-vs-assumption marker.

    Emitted for every case so a runner knows what it takes to execute it and a
    reviewer knows which assertions were read from the implementation.
    """
    lines: list[str] = []

    bits = _data_shape_bits(test)
    if bits:
        headline, obtain, evidence = bits
        lines.append("**Data shape:**" if format == "markdown" else "Data shape:")
        lines.append(headline)
        if obtain:
            lines.append(f"How to get it: {obtain}")
        if evidence:
            lines.append(f"Evidence: {evidence}")
        lines.append("")
    if test.get("data_ask_unactionable"):
        reason = test.get("data_ask_unactionable_reason") or "no provisioning route given"
        lines.append(
            f"> ⚠️ **Data ask is not actionable** — {reason}. Settle whether a real "
            "record can produce this shape before sending anyone to look for one."
            if format == "markdown"
            else f"⚠️ Data ask is not actionable — {reason}. Settle whether a real "
            "record can produce this shape before sending anyone to look for one."
        )
        lines.append("")

    runs_on = []
    if test.get("surface"):
        runs_on.append(_SURFACE_LABELS.get(test["surface"], test["surface"]))
    if test.get("credentials"):
        runs_on.append(f"credentials: {test['credentials']}")
    if test.get("environment"):
        runs_on.append(f"environment: {test['environment']}")
    if runs_on:
        lines.append("**Runs on:**" if format == "markdown" else "Runs on:")
        lines.append(" · ".join(runs_on))
        lines.append("")

    verified = test.get("expected_verified")
    if verified is True:
        source = test.get("expected_source") or "source not cited"
        lines.append(
            f"**Expected verified against:** `{source}`"
            if format == "markdown"
            else f"Expected verified against: {source}"
        )
        if test.get("expected_source_unconfirmed"):
            reason = test.get("expected_source_unconfirmed_reason")
            lines.append(
                f"> ⚠️ **Citation unconfirmed** — {reason}. Verify before "
                "treating a failure as a defect."
                if format == "markdown"
                else f"⚠️ Citation unconfirmed — {reason}. Verify before "
                "treating a failure as a defect."
            )
        lines.append("")
    elif verified is False:
        lines.append(
            "> ⚠️ **Unverified — assumption.** This expected result was not read from the implementation; confirm it against the code before treating a failure as a defect."
            if format == "markdown"
            else "⚠ Unverified — assumption. Not read from the implementation; confirm against the code before treating a failure as a defect."
        )
        lines.append("")

    return lines


_PR_STATE_LABELS = {
    "merged": "merged",
    "open": "open — not yet merged",
    "closed_unmerged": "closed without merging — not used",
    "unknown": "state unconfirmed",
}


def _provenance_lines(test_plan: dict, format: str) -> list[str]:
    """What the plan was derived from — PR, state at generation time, SHA.

    Without it a reader cannot tell whether a case rests on code that
    shipped, code still in review, or (as in SK-2563) code that was
    abandoned before the plan was written.
    """
    prov = test_plan.get("source_provenance") or {}
    entries = prov.get("pull_requests") or []
    if not entries:
        return []
    lines: list[str] = []
    if format == "markdown":
        lines.append("## 🔗 Grounded in\n")
    else:
        lines.append("GROUNDED IN")
        lines.append("-" * 60)
        lines.append("")
    if prov.get("grounded_on_unmerged"):
        lines.append(
            "> ⚠️ Part of this plan rests on code that has not merged."
            if format == "markdown"
            else "⚠ Part of this plan rests on code that has not merged."
        )
        lines.append("")
    for entry in entries:
        repo, number = entry.get("repository"), entry.get("number")
        name = f"{repo}#{number}" if repo and number else (
            entry.get("url") or entry.get("title") or "unidentified PR"
        )
        state = _PR_STATE_LABELS.get(entry.get("state"), entry.get("state") or "unknown")
        from src.app.pr_state_recheck import sha_suffix

        suffix = sha_suffix(entry)
        if entry.get("set_aside"):
            why = entry.get("set_aside_reason")
            excluded = f" (not this ticket's change, not used{': ' + why if why else ''})"
        else:
            excluded = "" if entry.get("used_as_grounding") else " (excluded)"
        lines.append(f"- {name} — {state}{suffix}{excluded}")
    if any(not e.get("used_as_grounding") and not e.get("set_aside") for e in entries):
        lines.append("")
        lines.append(
            "Closed-unmerged pull requests were deliberately not used as source."
        )
    note = (prov.get("ticket_scope") or {}).get("note")
    if note:
        lines.append("")
        lines.append(f"⚠ {note}")
    lines.append("")
    return lines


def _no_source_lines(test_plan: dict, format: str, ticket_key: str) -> list[str]:
    """The short result that replaces a plan when nothing grounded it."""
    lines: list[str] = []
    if format == "markdown":
        lines.append(f"# Test Plan: {ticket_key}\n")
        lines.append("## 🚫 No implementation found — no plan generated\n")
    else:
        lines.append("=" * 60)
        lines.append("")
        lines.append("NO IMPLEMENTATION FOUND — NO PLAN GENERATED")
        lines.append("-" * 60)
        lines.append("")
    lines.append(test_plan.get("no_source_message", ""))
    lines.append("")
    searched = test_plan.get("searched") or []
    if searched:
        lines.append("**Searched:**\n" if format == "markdown" else "Searched:")
        for item in searched:
            lines.append(f"- {item}")
        lines.append("")
    lines.extend(_provenance_lines(test_plan, format))
    return lines


def _needs_spec_lines(test_plan: dict, format: str) -> list[str]:
    """Ungrounded cases, held outside the numbered sections and marked
    explicitly non-gradeable so nobody spends a cycle on them."""
    cases = test_plan.get("needs_spec_cases") or []
    if not cases:
        return []
    lines: list[str] = []
    if format == "markdown":
        lines.append(f"## 🚧 Needs spec — not verifiable from source ({len(cases)})\n")
    else:
        lines.append("")
        lines.append(f"NEEDS SPEC — NOT VERIFIABLE FROM SOURCE ({len(cases)})")
        lines.append("-" * 60)
        lines.append("")
    lines.append(
        "_Not test cases. Neither the UI these describe nor their expected results "
        "could be traced to the linked code, so they cannot be marked pass or fail._"
        if format == "markdown"
        else "Not test cases. Neither the UI these describe nor their expected results "
        "could be traced to the linked code, so they cannot be marked pass or fail."
    )
    lines.append("")
    for i, case in enumerate(cases, 1):
        lines.append(f"{i}. {case.get('title', 'Untitled case')}")
        if case.get("needs_spec_reason"):
            lines.append(f"   - {case['needs_spec_reason']}")
    lines.append("")
    return lines


def _format_test_plan(test_plan: dict, format: str, ticket_key: str) -> str:
    """Format test plan based on output format."""
    if format == "json":
        return json.dumps(test_plan, indent=2)

    if test_plan.get("no_source"):
        return "\n".join(_no_source_lines(test_plan, format, ticket_key))

    # Markdown or Jira format
    lines = []

    if format == "markdown":
        lines.append(f"# Test Plan: {ticket_key}\n")
    else:
        # For Jira format, don't add marker here - jira_client.post_comment() adds it
        lines.append("=" * 60)
        lines.append("")

    # Rule AV: where the code and the ticket disagree, first. No heading when empty.
    disagreements = (code_ticket_disagreements.markdown_table(test_plan) if format == "markdown"
                     else code_ticket_disagreements.jira_text(test_plan))
    if disagreements:
        lines.append(disagreements.rstrip("\n"))
        lines.append("")

    # Evidence rules A–F: deployment, Acceptance gaps, Build & CI, notes.
    lines.extend(render_evidence_lines(test_plan, markdown=format == "markdown"))
    lines.extend(_provenance_lines(test_plan, format))

    # Happy Path
    if test_plan.get("happy_path"):
        if format == "markdown":
            lines.append("## Happy Path Test Cases\n")
        else:
            lines.append("HAPPY PATH TEST CASES")
            lines.append("-" * 60)
            lines.append("")

        for i, test in enumerate(test_plan["happy_path"], 1):
            lines.append(f"### Test {i}: {test['title']}\n" if format == "markdown" else f"Test {i}: {test['title']}")
            lines.append("")
            if test.get("needs_manual_verification"):
                lines.append(
                    "> ⚠️ **Needs manual verification** — the AC element referenced here could not be verified in the PR diff or testID reference."
                    if format == "markdown"
                    else "⚠ Needs manual verification — AC element not found in PR diff/testID reference."
                )
                lines.append("")
            if test.get("preconditions"):
                lines.append("**Preconditions:**" if format == "markdown" else "Preconditions:")
                lines.append(test["preconditions"])
                lines.append("")
            lines.append("**Steps:**" if format == "markdown" else "Steps:")
            for step_num, step in enumerate(test.get("steps", []), 1):
                lines.append(f"{step_num}. {step}")
            lines.append("")
            lines.append("**Expected Result:**" if format == "markdown" else "Expected Result:")
            lines.append(test.get("expected", ""))
            lines.append("")
            if test.get("test_data"):
                lines.append("**Test Data:**" if format == "markdown" else "Test Data:")
                lines.append(test["test_data"])
                lines.append("")
            lines.extend(_case_grounding_lines(test, format))

    # Edge Cases
    if test_plan.get("edge_cases"):
        if format == "markdown":
            lines.append("## Edge Cases\n")
        else:
            lines.append("")
            lines.append("EDGE CASES")
            lines.append("-" * 60)
            lines.append("")

        for i, test in enumerate(test_plan["edge_cases"], 1):
            lines.append(f"### Test {i}: {test['title']}\n" if format == "markdown" else f"Test {i}: {test['title']}")
            lines.append("")
            if test.get("needs_manual_verification"):
                lines.append(
                    "> ⚠️ **Needs manual verification** — the AC element referenced here could not be verified in the PR diff or testID reference."
                    if format == "markdown"
                    else "⚠ Needs manual verification — AC element not found in PR diff/testID reference."
                )
                lines.append("")
            if test.get("preconditions"):
                lines.append("**Preconditions:**" if format == "markdown" else "Preconditions:")
                lines.append(test["preconditions"])
                lines.append("")
            lines.append("**Steps:**" if format == "markdown" else "Steps:")
            for step_num, step in enumerate(test.get("steps", []), 1):
                lines.append(f"{step_num}. {step}")
            lines.append("")
            lines.append("**Expected Result:**" if format == "markdown" else "Expected Result:")
            lines.append(test.get("expected", ""))
            lines.append("")
            if test.get("test_data"):
                lines.append("**Test Data:**" if format == "markdown" else "Test Data:")
                lines.append(test["test_data"])
                lines.append("")
            lines.extend(_case_grounding_lines(test, format))

    # Regression Checklist
    if test_plan.get("regression_checklist"):
        if format == "markdown":
            lines.append("## Regression Checklist\n")
        else:
            lines.append("")
            lines.append("REGRESSION CHECKLIST")
            lines.append("-" * 60)
            lines.append("")

        for item in test_plan["regression_checklist"]:
            lines.append(f"- {item}")

        lines.append("")

    # Gaps that would break the ticket's goal but that no case covers. Kept
    # out of the checklist deliberately — they aren't pass/fail items.
    if test_plan.get("risks_and_gaps"):
        if format == "markdown":
            lines.append("## ⚠️ Risks / Gaps Observed\n")
        else:
            lines.append("")
            lines.append("RISKS / GAPS OBSERVED")
            lines.append("-" * 60)
            lines.append("")
        lines.append(
            "_Not test cases — gaps in the ticket itself that no case can mark pass or fail._"
            if format == "markdown"
            else "Not test cases — gaps in the ticket itself that no case can mark pass or fail."
        )
        lines.append("")
        for gap in test_plan["risks_and_gaps"]:
            if isinstance(gap, str):
                lines.append(f"- {gap}")
                continue
            prefix = "Follow-up, not counted: " if gap.get("follow_up") else ""
            lines.append(f"- {prefix}{gap.get('gap', 'Unnamed gap')}")
            if gap.get("impact"):
                lines.append(f"  - Impact: {gap['impact']}")
            if gap.get("evidence"):
                lines.append(f"  - Evidence: {gap['evidence']}")
            if gap.get("owner"):
                lines.append(f"  - Owner: {gap['owner']}")
            if gap.get("suggested_ticket"):
                lines.append(f"  - Suggested ticket: {gap['suggested_ticket']}")
        lines.append("")

    lines.extend(_needs_spec_lines(test_plan, format))
    lines.extend(render_out_of_uat_lines(test_plan, markdown=format == "markdown"))

    return "\n".join(lines)


def _copy_to_clipboard(text: str) -> None:
    """Copy text to clipboard using pbcopy (macOS) or xclip (Linux)."""
    import platform
    import subprocess

    try:
        if platform.system() == "Darwin":
            # macOS
            subprocess.run(["pbcopy"], input=text.encode(), check=True)
        else:
            # Linux
            subprocess.run(["xclip", "-selection", "clipboard"], input=text.encode(), check=True)
    except (subprocess.CalledProcessError, FileNotFoundError):
        console.print("[yellow]⚠ Clipboard copy failed (pbcopy/xclip not available)[/yellow]")
