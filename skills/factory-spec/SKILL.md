---
name: factory-spec
description: Use when writing or revising an approved factory spec.
---

# Specification

For GitHub reads, use gh --jq or --template, or read a saved file with file tools.
Unattended runs block inline Python flags, pipes to Python and temporary parsing
scripts. Keep redirected output in a worktree-relative path.

Drafts and revisions use Strata only. An operator may separately request a
read-only Astra critique with `--critique-spec <n>` before coding. Suggestions
are input to a normal revision and cannot approve the spec.

Inputs: assigned issue, approved triage JSON, issue branch, current repo and any
revision notes. Locate the approved proposal in the issue history. If the approval,
target or scope is unclear, stop and log the missing evidence rather than invent it.

1. Inspect the target code, tests and conventions. Use the assigned issue branch,
   creating it from the refreshed default only if it does not exist. Preserve prior work.
2. Write `docs/specs/issue-<n>.md` locally (#45 S4: specs are local-only, gitignored and
   never committed): link triage, define behavior, boundaries, failure handling and
   observable acceptance tests. Use `## Scope` and then `## Acceptance criteria` as
   separate headings, each followed by at least five words of substantive text (at
   least 25 words overall, excluding links). A revision replaces the spec and addresses the
   notes; it cannot grant approval. Do not implement the change.
3. Paste the WHOLE spec into one bot-marked issue/card comment whose first non-empty line
   is `Spec #<n> delivered` (or `Spec #<n> revised`). That comment is the delivery proof and
   the handoff to coding, so there is no spec commit and no spec push. If the comment write
   fails, keep the local file, log failure and do NOT set `factory:spec-approval`.
4. Before setting any phase label or releasing the lock, fetch the exact posted comment
   by ID. Verify its item, author, timestamp and marker. Save the returned body in a worktree-relative file. Redirect that file into `python scripts/factory-scan.py --verify-spec <n>`:
   `gh api repos/<repo>/issues/comments/<id> --jq .body` supplies the issue body; for a card
   use the corresponding GraphQL readback. Require both commands to succeed. The verifier
   compares the entire pasted text against the local draft, including every section.
   On mismatch or unreadable evidence, keep the draft and lock, log failure and stop.
   Only on success set `factory:spec-approval`, release your working lock and verify state.

If a check, push or report fails, preserve work, identify the failed step and log
failure or blockage. Do not advance to coding.
