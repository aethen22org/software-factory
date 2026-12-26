# Spec — issue #39: adversary/review-recheck delivery must be the stage's own artifact

Source: approved triage JSON (comment IC_kwDOWec36M8AAAAB4a7xjA), verified at HEAD 7d4f0aa.
Repo: aethen22org/software-factory. Type: bugfix. Complexity: medium. Branch: factory-software-factory-39.

## Problem

`stage_delivered()` (scripts/factory-scan.py:1444-1451) returns `True` unconditionally for
`adversary` and `review-recheck`. The dead-worker branch (:931-939) therefore reads
"footer present + delivered" as `collect-adversary`, so an adversary attempt that produced
nothing is never respawned; the item freezes and the orchestrator is told to advance a stage
that never ran. Observed on #35 (attempt 1, pid 26808, exit 1, branch unchanged at e0432db,
0 PR review comments, lock never released) and on #13. The shortcut is justified only for
`review` (findings are PR threads a respawn would double-post); for the adversary the
artifact is its own rebuttal/reply, so reviewer activity is the wrong proxy.

## Design

In `stage_delivered()`:

1. `merge` -> `True` (unchanged). `review` -> `True` (unchanged; double-post risk rationale stays).
2. `adversary` and `review-recheck` -> delivered means **the stage's own artifact created
   at or after `run_started_at`**:
   - Resolve the PR number by branch from the ledger entry (`entry.branch`, else
     `factory-<repo>-<issue>`) using `gh pr list --state all` (same resolution as merge teardown).
   - Read `repos/<repo>/pulls/<pr>/comments` paginated — the same endpoint `thread_report()`
     already folds — and return `True` iff at least one comment has
     `created_at >= run_started_at`. GitHub timestamps have second precision, so an equal
     instant cannot rule out a reply from this attempt.
   - Timestamp comparison uses `_utc()` semantics (naive treated as UTC, #16 C2);
     `run_started_at` parsed as UTC.
3. **Fail-open preserved**: gh read failure, non-list payload, missing branch/PR,
   missing/unparseable `run_started_at`, or a future stamp -> `True` (collect), never respawn.
   A future stamp still logs `kind=stamp-anomaly` to the job log and never appears in the
   monitor digest.
4. PR read cost (excluding common issue and forge checks): a dead worker with a footer,
   usable start and matching PR costs two gh calls: a branch lookup and one paginated
   comments call. A footerless orphan costs zero. An open-thread adversary decision costs
   two calls; a normal ready check costs three, including the mergeability lookup. The
   review gate shares one comments snapshot for thread counts and delivery (#23 F4).
5. Respawn path unchanged: `empty-adversary->respawn` / `empty-review-recheck->respawn`
   spawn attempt n+1 detached and keep the `factory:working-*` lock; bounded by
   `MAX_STAGE_ATTEMPTS` (5) -> `cap-<stage>->factory:blocked`.

## Non-goals

- `rerun_delivered()` semantics for adversary/review-recheck stay fail-open by design (#31 I3).
- No change to precedence ordering or label pruning (`prune_consumed`, #23 C2/C3).
- No new labels; workers never touch `factory:approve-*`/`factory:abort`.

## Files touched

- scripts/factory-scan.py
- tests/test_factory_scan.py
- tests/test_factory_scan_merge.py

## Test plan

1. Regression: ledger with review delivered + adversary pid dead + session footer + 0 PR
   comments at or after `run_started_at` -> action `empty-adversary->respawn`, attempt n+1,
   `factory:working-adversary` lock kept.
2. Positive delivery: PR review comment/reply whose `created_at >= run_started_at` ->
   `collect-adversary`, no respawn.
3. Fail-open: gh failure / non-list payload / missing or unparseable `run_started_at` /
   future stamp -> collect, never respawn; future stamp logs `kind=stamp-anomaly` only.
4. `review-recheck` behaves identically to `adversary`.
5. `review` and `merge` paths unchanged (`True`).
6. Digest byte-stability: no new timestamp or anomaly text in monitor digest output.
7. Review gate: reject a non-array comments page, alone or among array pages. No ready
   label and exactly one paginated comments call, even if the object looks like a fresh reply.

## Risks

- Missing branch/PR must fail-open to collect, else a legitimately finished adversary is
  respawned and double-posts rebuttals.
- Stamp ordering must use `_utc()` semantics so a finished stage is not misread as empty (#16).
- Never read PR comments twice in a tick: delivery and thread counts must agree on the snapshot.

<!-- factory-bot -->
