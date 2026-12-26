---
name: factory-review
description: Use when reviewing a factory PR or rechecking threads.
---

# Review and review-recheck

Inputs: approved spec, PR, current head and existing inline threads. A recheck also
requires the assigned thread IDs. Verify the same-repo PR branch and review the
actual head. If the head moves, an input is missing or a read fails, stop and log
blocked rather than reporting a clean review.

1. Compare the changes to each acceptance criterion. Inspect failure and regression
   paths and reproduce findings with focused tests where possible. Do not edit code.
2. For `review`, give each distinct finding a stable `Factory findings: <id> <path>:<line>`
   in the report, with consequence, evidence and suggested fix. Use `Factory findings:`
   alone if clean. Do not rely on inline writes. For `review-recheck`, re-list the
   assigned IDs, including inline IDs, and give each a verdict per the shared query.
   Never start duplicate threads, spend extra turns or reset the per-thread budget.
3. Use `gh pr review --comment --body-file` for the PR report, giving the reviewed
   head, tests, thread IDs and verdict even if clean. For `review`, start the report
   with `Factory review: N=<full reviewed oid>` and `Attempt <attempt>: PR #<number>`
   on separate lines. Verify it, then post an issue receipt with those same two lines,
   the PR report link and final bot marker. Verify delivery
   before releasing only the assigned working lock. A recheck keeps its own stage
   and attempt, not a new phase. Report failed writes or
   unresolved owner decisions explicitly; never infer delivery from an empty read.
