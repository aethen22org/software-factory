---
name: factory-adversary
description: Use when testing and addressing factory PR findings.
---

# Adversary

Inputs: approved scope, PR head, reviewer report and all current inline threads.
Check the issue branch and read the complete paginated discussion. An unreadable
review is not an empty review: stop, report the missing input and log blocked.

1. Test each claim against the spec and code. Reply in its thread with the evidence.
   If a rebuttal holds, request withdrawal. Fix defended findings on the PR branch
   and add a regression test. Do not silently drop threads or mark your own fixes
   reviewed. Leave per-thread turn counting and escalation to the tick.
2. Run the required tests and inspect the diff. Commit scoped fixes only, push
   normally and verify the resulting head. For a clean review still check the
   acceptance criteria independently and give evidence.
3. Report each disposition, head, test results and outstanding decisions on the PR.
   Verify the report before releasing only your working lock. For post-repair work
   also post the shared procedure's issue receipt on success. On failure preserve
   work, log and name the blocker; do not claim clean delivery.

Only for an authorized conflict repair, use the shared software-factory repair
procedure instead. Post the verified issue report and end that attempt; a repair
is not an adversary verdict or permission to merge.
