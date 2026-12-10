"""The escaped-bugs Markdown report (goal N4).

``render`` is the one producer: the CLI writes what it returns to a file, the
API serves it, and the run document stores it. Plain English, numbers first,
then one section per ticket, then the "possible" links and what could not be
read. Every Jira key is a link.
"""

from __future__ import annotations

import re
from collections import defaultdict

from .. import escaped_bugs as eb
from ..config import settings

_KEY = re.compile(r"(?<![\w/\[-])([A-Z][A-Z0-9]+-\d+)(?![\w\]])")


def _browse(key: str) -> str:
    return f"{(settings.jira_url or '').rstrip('/')}/browse/{key}"


def _k(key: str) -> str:
    return f"[{key}]({_browse(key)})"


def _link_keys(text: str) -> str:
    return _KEY.sub(lambda m: _k(m.group(1)), text or "")


def _esc(text: str) -> str:
    return (text or "").replace("|", "\\|").replace("\n", " ").strip()


def _num(v, suffix: str = "") -> str:
    return "n/a" if v is None else f"{v}{suffix}"


def _date(iso: str | None) -> str:
    return (iso or "")[:10]


def _delta(cur, prev, suffix: str = "") -> str:
    if cur is None or prev is None:
        return ""
    d = round(cur - prev, 3)
    if d == 0:
        return " (same as last run)"
    return f" ({'+' if d > 0 else ''}{d}{suffix} vs last run)"


def _coverage_line(c: dict | None) -> str:
    if not c:
        return "not checked"
    words = eb.OUTCOME_WORDS.get(c.get("outcome"), c.get("outcome") or "")
    bits = [f"**{words}**"]
    if c.get("case_id"):
        title = f' "{_esc(c.get("case_title") or "")}"' if c.get("case_title") else ""
        bits.append(f"case `{c['case_id']}`{title}")
    if c.get("plan_id"):
        bits.append(f"plan {c['plan_id']} v{c.get('plan_version')} ({c.get('plan_source')})")
    method = c.get("method")
    if method == "model":
        bits.append(f"decided by the small model ({c.get('model')})")
    elif method == "text":
        bits.append("decided by text overlap")
    elif method == "model_failed":
        bits.append("model call failed")
    line = " · ".join(bits)
    if c.get("reason"):
        line += f". Why: {_esc(c['reason'])}"
    return line


def render(run: dict, links: list[dict], *, previous: dict | None = None) -> str:
    s = run["summary"]
    p = (previous or {}).get("summary") or {}
    out: list[str] = []
    project = run["project"]
    created = run["created_at"]
    end = run.get("until") or (created.strftime("%Y-%m-%d") if hasattr(created, "strftime") else str(created)[:10])
    window = f"{run['since']} to {end}"
    out.append(f"# Escaped bugs: {project}, tickets signed off {window}")
    out.append("")
    out.append(f"Run `{run['_id']}`. An escaped bug is a bug filed after a ticket left QA "
               f"(moved from {', '.join(run['params']['qa_statuses'])} to "
               f"{', '.join(run['params']['signoff_statuses'])}) that traces back to that ticket. "
               "Only high and medium confidence links count below; low ones are listed at the end as possible.")
    out.append("")
    out.append("## Summary")
    out.append("")
    out.append("| Measure | Value |")
    out.append("|---|---|")
    out.append(f"| Tickets signed off in the window | {s['signed_off_tickets']}"
               f"{_delta(s['signed_off_tickets'], p.get('signed_off_tickets'))} |")
    out.append(f"| Escaped bugs (high + medium) | {s['escaped_bugs']}"
               f"{_delta(s['escaped_bugs'], p.get('escaped_bugs'))} |")
    out.append(f"| Escaped bugs per signed-off ticket | {_num(s['escaped_bugs_per_ticket'])}"
               f"{_delta(s['escaped_bugs_per_ticket'], p.get('escaped_bugs_per_ticket'))} |")
    out.append(f"| Escape rate (tickets with at least one escaped bug) | {_num(s['escape_rate_pct'], '%')} "
               f"({s['tickets_with_escape']} of {s['signed_off_tickets']})"
               f"{_delta(s['escape_rate_pct'], p.get('escape_rate_pct'), ' pts')} |")
    out.append(f"| Plan had a case that should have caught it | {_num(s['had_case_pct'], '%')} |")
    out.append(f"| ↳ the case was marked passed (missed in testing) | {_num(s['missed_pct'], '%')} |")
    out.append(f"| ↳ the case was not run, skipped or never marked | {_num(s['not_run_pct'], '%')} |")
    out.append(f"| Gap: the plan had no case for it | {_num(s['gap_pct'], '%')} |")
    out.append(f"| No stored plan for the ticket | {_num(s['no_plan_pct'], '%')} |")
    undecided = s["outcomes"].get(eb.UNDECIDED, 0)
    if undecided:
        out.append(f"| Undecided (text unclear, model not asked or failed) | {undecided} bug(s) |")
    out.append(f"| Median days from sign-off to the bug being filed | {_num(s['median_days_to_escape'])} |")
    where = ", ".join(f"{k} {v}" for k, v in sorted(s["found_in"].items(), key=lambda kv: -kv[1])) or "none"
    out.append(f"| Where found | {where} |")
    conf = s["by_confidence"]
    out.append(f"| Link confidence | high {conf.get('high', 0)}, medium {conf.get('medium', 0)}; "
               f"{s['possible_links']} possible (low) and {s.get('ruled_out_links', 0)} ruled-out link(s) "
               "listed separately |")
    out.append("")
    out.append("Percentages are of escaped bugs; each bug counts once, against its most confident ticket. "
               "Recently signed-off tickets have had less time for bugs to surface.")
    out.append("")

    strong = [link for link in links if link["confidence"] in (eb.HIGH, eb.MEDIUM)]
    by_ticket: dict[str, list[dict]] = defaultdict(list)
    for link in strong:
        by_ticket[link["ticket_key"]].append(link)
    out.append(f"## Tickets with escaped bugs ({len(by_ticket)})")
    out.append("")
    if not by_ticket:
        out.append("None found.")
        out.append("")
    for tkey in sorted(by_ticket, key=lambda k: (-len(by_ticket[k]), k)):
        rows = sorted(by_ticket[tkey], key=lambda link: link["bug_created"])
        first = rows[0]
        out.append(f"### {_k(tkey)} {_esc(first['ticket_summary'])}")
        out.append("")
        out.append(f"Signed off {_date(first['signoff_at'])} ({first['signoff_to']}"
                   f"{', by ' + first['signoff_by'] if first.get('signoff_by') else ''}). "
                   f"{len(rows)} escaped bug(s).")
        out.append("")
        for link in rows:
            out.append(f"- {_k(link['bug_key'])} {_esc(link['bug_summary'])}")
            out.append(f"  - Found {link['days_to_escape']} days after sign-off, in **{link['found_in']}** "
                       f"({_esc(link['found_in_reason'])}). Filed {_date(link['bug_created'])}"
                       f"{', by ' + link['bug_reporter'] if link.get('bug_reporter') else ''}; now {link['bug_status']}.")
            reasons = "; ".join(_link_keys(sig["reason"]) for sig in link["signals"])
            out.append(f"  - Link: **{link['confidence']}**. {reasons}.")
            out.append(f"  - Plan: {_coverage_line(link.get('coverage'))}")
        out.append("")

    weak = [link for link in links if link["confidence"] == eb.LOW]
    out.append(f"## Possible links, not counted ({len(weak)})")
    out.append("")
    if not weak:
        out.append("None.")
    for link in sorted(weak, key=lambda link: (link["ticket_key"], link["bug_key"])):
        reasons = "; ".join(_link_keys(sig["reason"]) for sig in link["signals"])
        out.append(f"- {_k(link['bug_key'])} → {_k(link['ticket_key'])}: {_esc(link['bug_summary'])}. "
                   f"{link['days_to_escape']} days after sign-off. {reasons}.")
    out.append("")

    ruled = [link for link in links if link["confidence"] == eb.RULED_OUT]
    out.append(f"## Ruled out by the bug's own words ({len(ruled)})")
    out.append("")
    out.append("The bug names the ticket but says the ticket did not cause it (\"not caused by it\", "
               "\"isn't a regression\", \"pre-existing\"). Not counted.")
    out.append("")
    for link in sorted(ruled, key=lambda link: (link["ticket_key"], link["bug_key"])):
        veto = next((sig["reason"] for sig in link["signals"] if sig["strength"] == "veto"), "")
        out.append(f"- {_k(link['bug_key'])} → {_k(link['ticket_key'])}: {_link_keys(_esc(veto))}")
    out.append("")

    excl = run.get("excluded_tickets")
    out.append(f"## Excluded handoff tickets ({len(excl or [])})")
    out.append("")
    if excl is None:
        out.append("This run predates the handoff exclusion: every signed-off ticket was counted.")
    else:
        out.append("QA or design-review handoffs are not escape sources: bugs found in them are QA catches. "
                   "They are left out of the signed-off count and every number above, and their bugs are "
                   "not moved to other tickets unless a bug has its own confident link to one.")
        out.append("")
        if not excl:
            out.append("None matched.")
        for t in excl:
            bugs = t["bugs_set_aside"]
            elsewhere = [b for b in bugs if b.get("counted_under_another_ticket")]
            tail = f" ({len(elsewhere)} still counted under another ticket by its own link)" if elsewhere else ""
            out.append(f"- {_k(t['key'])} {_esc(t['summary'])}: excluded because {_esc(t['reason'])}. "
                       f"{len(bugs)} bug(s) set aside{tail}"
                       + (": " + ", ".join(_k(b["bug_key"]) for b in bugs) if bugs else "") + ".")
    prev_excl = (previous or {}).get("excluded_tickets")
    if previous and excl is not None and prev_excl is None:
        out.append("")
        out.append(f"Last run (`{previous['_id']}`) counted these tickets, so the \"vs last run\" changes above "
                   "reflect the exclusion as well as any new bugs.")
    out.append("")

    out.append("## How this was worked out")
    out.append("")
    out.append("- **Sign-off**: the ticket's status changelog. Days to escape count from the most recent "
               "sign-off before the bug was filed. A bug filed before the ticket's first sign-off is not an escape "
               f"({run['counts']['links_dropped_found_before_signoff']} such link(s) were dropped).")
    out.append("- **Links**: high = a Jira \"is caused by\" / \"is caused by fix for\" link, the bug or a comment "
               "saying the ticket caused it (\"Cause: … SK-…\", \"regression from SK-…\"), or a person's link "
               "agreeing with Bug Lens. Medium = a \"relates to\" or clone link, the bug's description naming the "
               "ticket or saying it was found while testing it, or Bug Lens blaming a PR whose branch or title "
               "carries the ticket key. Low (possible) = only a comment naming the ticket, or the bug's fix PR "
               "changing the same files as the ticket's PR. A denial next to the key (\"not caused by it\") "
               "rules the link out; \"Follows SK-…\" / \"round 2\" follow-up work is not a link at all.")
    out.append("- **Plan coverage**: the plan the ticket was tested from (live, else last posted). The bug's summary "
               "and details are matched against each case's title, steps and expected result by text overlap; the "
               "small model is asked only when overlap is not clear either way. The matched case's recorded result "
               "says whether it passed (missed), was not run, or nothing was marked.")
    out.append("- **Where found**: the bug's own words when they name one environment; otherwise the ticket's "
               "status when the bug was filed (Ready for UAT = UAT, Ready for Release = staging, Done = prod).")
    c = run["counts"]
    out.append(f"- Read {c['bugs_read']} bug(s) and {c['tickets_signed_off']} signed-off ticket(s). "
               f"Model calls: {c['model_calls']} (${c['model_cost_usd']}). GitHub calls: {c['github_calls']}.")
    out.append("")
    if run.get("notes") or run.get("unread"):
        out.append("## Not read or limited")
        out.append("")
        for n in run.get("notes") or []:
            out.append(f"- {_link_keys(n)}")
        for u in run.get("unread") or []:
            out.append(f"- Could not read: {_link_keys(u)}")
        out.append("")
    return "\n".join(out).rstrip() + "\n"
