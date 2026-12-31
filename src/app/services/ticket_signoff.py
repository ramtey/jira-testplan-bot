"""The pass-ticket command's resumable Jira steps, kept under backend tests."""
from __future__ import annotations

import hashlib
from dataclasses import dataclass

from ..jira_client import JiraClient
from .uat_runs import RunRefused


@dataclass
class TicketSignoff:
    jira: JiraClient
    target: str
    aliases: tuple[str, ...]
    assignee: str
    note: str
    environments: list[str]
    files: list[tuple[str, bytes, str]]
    skip_transition: bool = False
    attestation: dict | None = None
    # The note before any timestamped line, so a later retry is the same request.
    request_note: str | None = None

    def identity(self) -> dict:
        """Pin the request without copying the note or attachment contents into Mongo."""
        note = self.note if self.request_note is None else self.request_note
        return {"target": self.target, "assignee": self.assignee, "environments": self.environments,
                "note": hashlib.sha256(note.encode()).hexdigest(),
                "files": [[name, hashlib.sha256(data).hexdigest()] for name, data, _ in self.files]}

    async def execute(self, key, outcome, operation_id, receipts, checkpoint, check_plan):
        """Return the comment receipt only after the target and assignee match."""
        jira = self.jira
        if "comment_id" not in receipts:
            # A comment may have landed just before a process died. Reconcile
            # the Jira property before ever retrying a non-idempotent POST.
            written = None
            if operation_id and receipts.get("comment_started"):
                written = await jira.find_signoff_comment(key, operation_id)
            if not written:
                if self.files and "uploads" not in receipts:
                    uploaded = await jira.upload_attachments(key, self.files)
                    await checkpoint(uploads=[{k: item[k] for k in ("id", "filename", "content")}
                                              for item in uploaded])
                attachments = await jira.enrich_attachments_with_media_ids(receipts.get("uploads", []))
                await checkpoint(comment_started=True)
                if outcome == "fail":
                    written = await jira.post_qa_fail_comment(
                        key, self.note, None, attachments or None, None, self.target, signoff_id=operation_id)
                else:
                    written = await jira.post_qa_pass_comment(
                        key, None, self.note, self.environments or None, None, attachments or None, None,
                        signoff_id=operation_id)
            if not (written or {}).get("id"):
                raise RunRefused("comment_missing", "the QA note was not posted")
            await checkpoint(comment_id=str(written["id"]))

        targets = (self.target, *self.aliases)
        target = receipts.get("moved_to")
        if not target:
            await check_plan()
            current = await jira.get_issue_status(key)
            if current in targets:
                target = current
            elif self.skip_transition:
                raise RunRefused("verification_failed", f"expected {self.target}, found {current}")
            else:
                transitions = await jira.list_transitions(key)
                offered = {(t.get("to") or {}).get("name", "").strip().lower(): t["id"] for t in transitions}
                target = next((name for name in targets if name.lower() in offered), None)
                if not target:
                    raise RunRefused("transition_missing", f"no transition to {self.target} from {current}")
                await jira.transition_issue(key, offered[target.lower()])
            await checkpoint(moved_to=target)
        status, who = await jira.signoff_status(key)
        if status != target:
            raise RunRefused("verification_failed", f"expected {target}, found {status}")
        if who != self.assignee:
            await jira.assign_issue(key, self.assignee)
            status, who = await jira.signoff_status(key)
        if status != target or who != self.assignee:
            raise RunRefused("verification_failed", "status or assignee mismatch")
        await checkpoint(assigned_to=who, verified=True)
        if self.attestation and not receipts.get("label_added"):
            await jira.add_human_tested_label(key, self.attestation)
            await checkpoint(label_added=True)
        return {"id": receipts["comment_id"], "status": status, "assignee": who}
