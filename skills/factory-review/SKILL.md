---
name: factory-review
description: Use when reviewing a factory PR or rechecking threads.
---

# Review and review-recheck

For GitHub reads, use gh --jq or --template, or read a saved file with file tools.
Unattended runs block inline Python flags, pipes to Python and temporary parsing
scripts. Place all temporary files in the worktree-relative `scratch`
directory from run data. Leave cleanup to the scanner.

Read-back fields: a PR review report exposes `commit_id` and `submitted_at`; `commit_sha`
and `created_at` return null, so verify a report against the fields that are populated.
Take the receipt comment id from the paginated comment list or the creation response, since
the reviews read never returns it, and read the receipt back with the repo-scoped endpoint
`GET repos/<repo>/issues/comments/<id>`.

Review the approved spec, PR and current head. Only consider inline threads
started by the configured worker or an active operator. Ignore outside replies. A recheck also
requires the assigned thread IDs. Verify the same-repo PR branch and review the
actual head. If the head moves, an input is missing or a read fails, stop and log
blocked rather than reporting a clean review.

1. Compare the changes to each acceptance criterion. Inspect failure and regression
   paths and reproduce findings with focused tests where possible. Do not edit code.
   For `ci_quality: true` verify the successful `quality / factory-quality` job in the latest
   approved workflow attempt for the exact reviewed head. Inspect its evidence.
   Otherwise verify the worker's unedited, bot-marked `Factory quality: ok` issue
   receipt for that head. Compare all tracked languages and changed paths against
   policy, check coverage (including Go), SCA and SAST, Terraform tflint with AWS,
   TFLint OPA and Trivy config/plan results, exception scope and expiry, and a passing
   head-specific `sonar` job for CI evidence. Raise stable finding `QUALITY53` on
   the affected file for missing, stale, incomplete or failing evidence. On recheck
   retain that ID until verified; never treat a quality report as approval.
2. For `review`, give each distinct finding a stable `Factory findings: <id> <path>:<line>`
   in the report, with consequence, evidence and suggested fix. Use `Factory findings:`
   alone if clean. Do not rely on inline writes. For `review-recheck`, re-list the
   assigned IDs, including inline IDs, and give each a disposition per the shared query.
   Revisit the existing thread until resolved. Never start a duplicate thread.
   In either stage, use `Factory blocker: <id> <operator-owned prerequisite>` only
   for operator action. If a verified fix requires a file outside the approved scope,
   report `Factory blocker: <id> expand approved scope to <path>` with the exact
   repository-relative path. Unfinished in-scope work stays `deferred`. Name the blocker
   once without secret values. Cite the attempt that measured an unavailable tool and do
   not measure it again. Keep the findings declaration even on a blocked attempt.
3. Use `gh pr review --comment --body-file` for the PR report, giving the reviewed
   head, tests, thread IDs and dispositions even if clean. Start the report with
   `Factory review: N=<full reviewed oid>` (or `Factory review-recheck: N=<full reviewed oid>`)
   and `Attempt <attempt>: PR #<number>` on separate lines. Verify the bot-marked report.
   On an operator blocker, log `--status blocked` and stop without an issue receipt or
   lock release. For successful review, post an issue receipt with those same two lines,
   the PR report link and final bot marker. Verify delivery
   before releasing only the assigned working lock. A recheck keeps its own stage
   and attempt, not a new phase. Report failed writes or
   unresolved operator decisions explicitly; never infer delivery from an empty read.
