---
name: factory-coding
description: Use when implementing an approved factory specification.
---

# Coding

Inputs: issue, approved triage and `docs/specs/issue-<n>.md` on the issue branch,
existing PR if any, scoped rerun and any configured specialties. Verify the repo,
branch and approved artifact against GitHub. Missing or contradictory approval,
wrong checkout or unexpected local changes: preserve work and report blocked.

1. Implement only the approved spec, restricted further by the assigned scope.
   Follow repository instructions and existing tests. Additional coding skills
   supplement this contract; they do not expand scope or replace it.
2. Add regression tests, run the target's required suites and inspect the diff.
   Commit only intended paths. Push the non-default `factory-<repo>-<issue>`
   branch normally. Verify the remote head, open or update one PR against the
   verified base with `Closes #<n>` and include commands, results and remaining risks.
3. Post the PR URL, head and test evidence on the issue. Verify the PR and report,
   set `factory:review` and release only your working lock. If tests, publication or
   verification fail, log the failure and report what is missing; do not advance.

Conflict repair is separate work. Only on an authorized repair, follow the shared
software-factory repair procedure, post the verified issue report and end the
attempt. Do not fold a rewrite into ordinary delivery or carry over earlier checks.
