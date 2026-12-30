---
name: factory-review
description: Use when reviewing a factory PR or rechecking threads.
---

# Review and review-recheck

For GitHub reads, use gh --jq or --template, or read a saved file with file tools.
Unattended runs block inline Python flags, pipes to Python and temporary parsing
scripts. Keep redirected output in a worktree-relative path.

Read-back fields: a PR review report exposes `commit_id` and `submitted_at`; `commit_sha`
and `created_at` return null, so verify a report against the fields that are populated.
Take the receipt comment id from the paginated comment list or the creation response, since
the reviews read never returns it, and read the receipt back with the repo-scoped endpoint
`GET repos/<repo>/issues/comments/<id>`.

Inputs: approved spec, PR, current head and existing inline threads. A recheck also
requires the assigned thread IDs. Verify the same-repo PR branch and review the
actual head. If the head moves, an input is missing or a read fails, stop and log
blocked rather than reporting a clean review.

1. Compare the changes to each acceptance criterion. Inspect failure and regression
   paths and reproduce findings with focused tests where possible. Do not edit code.
   For `ci_quality: true` verify the successful `factory-quality` job in the latest
   approved workflow attempt for the exact reviewed head. Inspect its evidence.
   Otherwise verify the worker's unedited, bot-marked `Factory quality: ok` issue
   receipt for that head. Compare all tracked languages and changed paths against
   policy, check coverage (including Go), SCA and SAST, Terraform tflint with AWS,
   Checkov and Trivy config/plan results, exception scope and expiry, and a passing
   head-specific `sonar` job for CI evidence. Raise stable finding `QUALITY53` on
   the affected file for missing, stale, incomplete or failing evidence. On recheck
   retain that ID until verified; never treat a quality report as approval.
2. For `review`, give each distinct finding a stable `Factory findings: <id> <path>:<line>`
   in the report, with consequence, evidence and suggested fix. Use `Factory findings:`
   alone if clean. Do not rely on inline writes. For `review-recheck`, re-list the
   assigned IDs, including inline IDs, and give each a verdict per the shared query.
   Revisit the existing thread until resolved. Never start a duplicate thread.
3. Use `gh pr review --comment --body-file` for the PR report, giving the reviewed
   head, tests, thread IDs and verdict even if clean. For `review`, start the report
   with `Factory review: N=<full reviewed oid>` and `Attempt <attempt>: PR #<number>`
   on separate lines. Verify it, then post an issue receipt with those same two lines,
   the PR report link and final bot marker. Verify delivery
   before releasing only the assigned working lock. A recheck keeps its own stage
   and attempt, not a new phase. Report failed writes or
   unresolved operator decisions explicitly; never infer delivery from an empty read.
