Coding attempt 1 — PARTIAL: budget exhausted before the scanner work landed.

Implemented and pushed on branch `factory-software-factory-43` (remote head `5e20ba24151c742dfb8077c54910aac6f0a8a0d5`, descendant of the spec commit `60039ad`):

- C5 config: `run_budget_overrides` raised (coding 1500 -> 1800, review 600 -> 900, adversary 1500 -> 2400) and new flat `max_stage_attempts: 8` (`config.yaml:114-127`).
- C5 code: `max_attempts(cfg)` added (`scripts/factory-scan.py:1146-1160`) — config wins, absent/non-numeric/non-positive falls back to `MAX_STAGE_ATTEMPTS = 5`. Both former hardcoded reads now go through it: the in-flight cap action (`:968`) and the spawn refusal (`:1793`), so `next_attempt()` stays pure and the legacy `run_attempt` rule is untouched.
- C4 prompt: the scope sentence no longer authorises deferral (`scripts/factory-scan.py:1812-1816`) — "Deliver every finding in that scope in this attempt. Deferring part of it is a FAILED delivery: post `Factory verdict: <id> deferred` only when you are blocked, and the tick will respawn rather than collect it." `Scope this attempt to exactly:` is preserved, and the revise/approve suppression guard is unchanged.

NOT implemented in this attempt (the root cause of #40 remains open):

- C1 verdict contract — `Factory verdict: <id> fixed|withdrawn|deferred` parsing, zero-deferred delivery, `spawn_head` recorded at spawn and descendant/push-proof checks against `git ls-remote`.
- C2 readiness bound to terminal verdicts (`ready_to_merge()` still passes on a fresh rebuttal comment alone).
- C3 finding fold (inline ids plus bot-marked `Factory findings:` ids, minus terminal verdicts).
- Regression cases 1-7, 11, 12 from spec §10.

No PR opened, so this attempt is not a delivery: the tick should read `empty-coding->respawn` and re-spawn attempt 2 (cap is now 8). Recommended owner signal to split the remainder: `factory: rerun coding: C1+C2+C3 verdict contract, readiness and finding fold`.

Untouched as required: the #7 forge guard, `prune_consumed` ordering, `probe_pid` UNKNOWN-is-alive, phase precedence, digest byte-stability, merge teardown order, UTC stamping, forward-slash paths, and `rerun_delivered()` fail-open. No `factory:approve-*`, no `factory:abort`, no `factory:ready-to-merge` was added or removed.

<!-- factory-bot -->
