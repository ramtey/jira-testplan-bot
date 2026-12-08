# Automatic plan replacement

The bot updates its recorded Jira comment in place only after checking the
replacement. A newer version alone is not sufficient. A version deliberately
posted after the replacement was generated, or a comment the bot did not
record, is still left alone.

Implementation:

1. Compare the stored live plan with the replacement. Every existing manual,
   regression, security, and unit-covered case must retain its executable
   content. Additional cases and reordered or renumbered cases are allowed.
   Anything else produces `coverage_review`. Each live case is first matched to
   its counterpart by identity, with the progress remap's matcher. The hold
   then reports it in one group: missing (no counterpart, or a weak match),
   left the manual checklist (moved to needs-spec, code review, pre-existing,
   low-confidence regression, or unit-covered only), lost an assertion (empty
   steps and expected, or a request case's status no longer named), or
   reworded. Reworded cases still hold. The grouping exists so a reviewer can
   find the real loss: on SK-2721 the earlier wording named five intact cases
   out of 40 and missed the two that left the checklist.
2. Re-read grounding PRs and compare recorded/current commits. A replacement
   without recorded grounding PRs requires regeneration. New commits or
   different merged code stop posting. An unchanged head that has since merged
   still uses the existing file comparison and PR-state refresh.
3. Check all linked merge times against the plan creation time. Missing times
   get a direct GitHub PR-metadata lookup, independent of file/comment
   enrichment. A recovered timestamp still goes through the freshness gate.
4. Retry unresolved reads up to three attempts, with one- and two-second
   delays, under a 90-second total verification deadline. Each attempt starts
   from the original plan, so a failed attempt cannot persist partial refreshes.
   Jira writes are never included in this retry loop.
5. Post once on success. Record and notify only the final outcome. Persistent
   failures retain the existing Jira plan and explain that automatic retries
   were exhausted. The existing watcher may retry while the ticket remains
   eligible; this change does not extend its status/lookback window.

Coverage comparison is conservative, not semantic AI approval. Matching titles
or case counts do not prove matching coverage. Wording changes can require
human review. The check cannot establish whether an old requirement is obsolete;
a reviewer can restore required coverage or use the existing manual Update Jira
flow after reviewing the change. The manual workflow is unchanged.

Group plans use the same read retries and freshness checks across their members.
They retain their existing first-post-only policy; automatic group replacement
is not introduced.

No deployment, Jira writes, or live-account mutations are required to test this
implementation. Tests exercise the actual verification and rendering code with
fake external responses and a blocked production database.
