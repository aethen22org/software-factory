---
name: factory-spec
description: Use when writing or revising an approved factory spec.
---

# Specification

Inputs: assigned issue, approved triage JSON, issue branch, current repo and any
revision notes. Locate the approved proposal in the issue history. If the approval,
target or scope is unclear, stop and log the missing evidence rather than invent it.

1. Inspect the target code, tests and conventions. Use the assigned issue branch,
   creating it from the refreshed default only if it does not exist. Preserve prior work.
2. Write `docs/specs/issue-<n>.md`: link triage, define behavior, boundaries, failure
   handling and observable acceptance tests. A revision replaces the spec in place
   and addresses the notes; it cannot grant approval. Do not implement the change.
3. Check the diff, commit just the spec, push only the issue branch and verify its tip.
   Post a spec report linking the file at that commit, summarize changes, state what
   was checked and request owner review. Set `factory:spec-approval`, release only
   your working lock and verify the resulting state.

If a check, push or report fails, preserve work, identify the failed step and log
failure or blockage. Do not advance to coding.
