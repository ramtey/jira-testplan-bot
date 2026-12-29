# Review rubric

Report only bugs that change behaviour, each with file:line evidence and a concrete failing scenario.
Focus on: send/claim locks and leases, queue and retry state machines, anything that posts to Jira/Slack/Swarm, transient failures reported as final results, and progress-key/ticket-identity mixups.
Skip: style, naming, formatting, lockfiles, generated files, and tests that only restate the code.
If you are unsure, mark the finding "plausible" and say what evidence would confirm it.
