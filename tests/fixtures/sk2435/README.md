# SK-2435 fixture: integ moved to a feature build without the fix

Plan 879 v1 (2026-12-07). The ticket's one PR, files-ui #528, merged as
`e5817ee`. Run 197 (2026-12-07 23:54 UTC) saw integ on `dev-e5817ee`, so the
fix was on integ when the runner tested it.

Then the shared integ copy was taken over by a feature branch: from
2026-12-08 20:38 UTC it ran `featureforms-reskin-climb-*` builds, last
`featureforms-reskin-climb-c78477f` (values commit 30bea78, 2026-12-09
09:05 UTC) until `dev-8669c55` came back at 16:16 UTC. GitHub compare
`e5817ee...c78477f` is `diverged` (ahead 229, behind 6): the reskin build does
not contain the fix. A sign-off in that window would have passed a ticket
whose fix was not on integ.

- `deploy_state_reskin_integ.json`: the state in that window (integ without
  the fix; staging and prod on `hotfixv2.56.4-f03c49e`, also without it,
  compare `diverged`).
- `deploy_state_fix_on_integ.json`: the state at 16:53 UTC, integ on
  `dev-8669c55` (compare `ahead`), which contains it.

Both are `read_deploy_state` entries. Sanitized: the org is `example-org`,
the deployments repo `example-org/app-deployments`. Tags, paths, commit ids
and the PR number are verbatim.

Used by `tests/test_deploy_check.py`.
