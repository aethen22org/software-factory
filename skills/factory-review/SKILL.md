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
2. For `review`, open one inline thread per distinct actionable finding, with the
   path, line, consequence, evidence and suggested fix. Check for duplicates first.
   For `review-recheck`, revisit the supplied IDs on the new head, reply in each
   existing thread with evidence and explicitly uphold or withdraw the finding.
   Never start duplicate threads, spend extra turns or reset the per-thread budget.
3. Report the reviewed head, tests, thread IDs and verdict on the PR even if clean.
   Verify the report before releasing only the assigned working lock. A recheck
   keeps its own stage and attempt, not a new phase. For a post-repair review also
   post the shared procedure's issue receipt on success. Report failed writes or
   unresolved owner decisions explicitly; never infer delivery from an empty read.
