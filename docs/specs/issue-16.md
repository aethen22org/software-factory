# Spec — aethen22org/software-factory#16: UTC run_started_at stamping + stage_delivered tolerance

**Type:** bugfix · **Complexity:** medium · **Repo:** aethen22org/software-factory
**Branch:** factory-software-factory-16 (HEAD base 6a371f3 = origin/main)

## Goal

A run stamp must never claim a time it does not hold. Today the orchestrator writes
`run_started_at` from the host local clock while suffixing `+00:00`; on this UTC+1 host the
stamp sits one hour in the future, so `stage_delivered()` cannot find a bot comment "after" it
and three genuinely delivered spec stages (#9, #10, #12) were misread as
`empty-spec->respawn` at 02:04Z on 2026-12-24, burning attempts toward
`factory:blocked` on finished work.

Two changes:
1. **Single UTC stamping source** — every write of a timestamp compared against GitHub times
   goes through one repo helper that is UTC-aware by construction; the rule is documented so
   runtime copies and future ticks cannot reintroduce a local-clock stamp.
2. **Delivery tolerance** — a future or unparseable `run_started_at` must never silently
   reject a delivered stage. It must collect the stage and report the anomaly.

## Current behaviour (file:line evidence, branch 6a371f3)

- `scripts/factory-scan.py:1145-1152` — `_utc(ts)` wraps `_parse_ts` and returns `None` when
  unusable. `_parse_ts` (`scripts/factory-scan.py:353-364`) normalises `Z` and raises
  `ValueError` otherwise.
- `scripts/factory-scan.py:1162-1181` — `stage_delivered()` spec branch:
  `started = _utc(entry.get("run_started_at"))`; `None` → `True` (tolerant), otherwise a bot-marked
  comment counts **only** when `created >= started` (1176-1177), and with no such comment it
  returns `False` → `empty-spec->respawn` (`scripts/factory-scan.py:830-831`). There is **no
  upper bound check**: a stamp in the future makes every real comment fail, so a delivered
  stage is classified as empty.
- `scripts/factory-scan.py:843-844` — in-flight age uses a bare
  `datetime.fromisoformat(started)` and subtracts an aware `datetime.now(timezone.utc)`. A naive
  or unparseable stamp raises (`TypeError` naive-vs-aware, `ValueError` unparseable) and kills the
  whole tick; `_utc()` exists precisely to avoid that but is not used here.
- Repo-side stamps already use UTC (`scripts/factory-scan.py:923`, `:1077`, `:1265`, and
  `scripts/factory-log.py:134`), but there is **no named helper** and **no validation** that an
  incoming stamp is UTC-aware. The offending stamp came from the orchestrator's hand-written
  `state/ledger.json` update (gitignored, outside repo code), which is why the defect is durable
  only if stamping moves into a repo helper + documented rule.
- `run_window_end()` (`scripts/factory-scan.py:1098`) and `forged_labels_in_window()` already
  parse through `_utc`, so the forge check inherits whatever stamp it is given.

## Change contract

### C1 — `utc_now()` helper (scripts/factory-scan.py, new module-level function)

```
def utc_now():
    """Single source for every timestamp this process writes. UTC-aware by construction;
    never the host local clock (TZ/LC_TIME cannot leak a future stamp)."""
    return datetime.now(timezone.utc).isoformat()
```

Replace the three inline `datetime.now(timezone.utc).isoformat()` sites (`:923`, `:1077`,
`:1265`) with `utc_now()`. Keep `run_window_end()`'s mtime path
(`datetime.fromtimestamp(os.path.getmtime(out), timezone.utc)`, `:1074`) — it is already UTC —
but express it as `utc_now()`-adjacent so both branches return the same shape. `scripts/factory-log.py:134`
gets the same helper (imported from `factory-scan.py` or duplicated as a 2-line module helper;
chosen: import from `factory-scan` to keep one definition).

### C2 — stamp validation (scripts/factory-scan.py, `_utc`)

`_utc()` gains one normalisation step: a stamp that parses but is **naive** is treated as UTC
(`replace(tzinfo=timezone.utc)`), never rejected. A stamp that is already aware is returned
unchanged. No clock comparison inside `_utc()` — it stays a pure parser so `run_window_end()`
and `forged_labels_in_window()` semantics are untouched.

### C3 — `stage_delivered()` spec tolerance (scripts/factory-scan.py:1162-1181)

Comparison rule, stated exactly:

- `started` unusable (`None`) → `True` (unchanged).
- `started` parses and `started > utc_now()` (i.e. the stamp is in the future) → **no lower
  bound**: any bot-marked comment on the issue counts as delivered → `True`, and log the
  anomaly.
- `started` parses and is not in the future → unchanged rule, a bot-marked comment with
  `created_at >= started` → `True`, else `False`.
- `gh` failure / non-list response → `True` (unchanged, a gh failure never respawns).

The relaxation applies **only** to future/unparseable stamps. Normal stamps keep the ordering
requirement, so a stage that truly delivered nothing still reads `empty-<stage>->respawn`.

Failure report: when a stage is collected because of a future stamp, emit one job-log line via
`log_progress({"kind": "stamp-anomaly", "item": key, "stage": stage, "run_started_at": raw,
"now": utc_now(), "reason": "future stamp: delivery lower bound skipped"})`
(`scripts/factory-scan.py` already calls `log_progress` at `:807`). It goes to
`logs/progress.jsonl` and/or the ledger entry (`stamp_anomaly`), **never** to the digest.

### C4 — age path never raises (scripts/factory-scan.py:843-844)

`started_dt = _utc(started)`; if `None`, treat age as **unknown** and leave the action as
in-flight (`none`) — never `stale-<stage>->blocked`, never an exception. `stale_working_minutes`
semantics for a valid UTC stamp are unchanged.

### C5 — documented rule (skills/software-factory/SKILL.md)

One line in the worker-lifecycle bullet: ledger stamps must come from `utc_now()` (or
`date -u` when the orchestrator stamps by hand); never the local clock with a `+00:00` suffix.
This is the durable half of the fix, because the runtime copy under `$HERMES_HOME/scripts` is
what ticks execute.

## Acceptance criteria

1. `utc_now()` returns an aware UTC datetime whose `isoformat()` ends `+00:00`, and equals
   `datetime.now(timezone.utc)` regardless of `TZ`/`LC_TIME` (test runs with
   `TZ=Europe/Madrid`).
2. Future stamp (`run_started_at = now + 1h`) + a bot comment created before it →
   `stage_delivered("spec")` returns `True`; action is `collect-spec`, not
   `empty-spec->respawn`; one `kind=stamp-anomaly` job-log line is written; no attempt consumed.
3. Unparseable/missing `run_started_at` → `stage_delivered("spec")` returns `True`, no exception.
4. Naive stamp in the age path → no `TypeError`/`ValueError`; age treated as unknown/in-flight.
5. Normal UTC stamp with no bot comment after it → still `False` → `empty-spec->respawn`
   (regression guard for over-relaxation).
6. Digest byte-stability: scanning the same fixtures twice produces byte-identical output;
   anomaly reporting never appears in the digest.
7. **#12 guard asserted, not implemented**: after PR #18 merges, `reverify_before_spawn()` returns
   `(True, ...)` on an empty live-attempt dict (no `ValueError` from `max()`). This spec adds a
   regression assertion only; it must not re-implement or alter `reverify_before_spawn`,
   `stage_attempt`, `next_attempt`, or duplicate-pid detection.

## Test plan

- **New** `tests/test_timestamp_stamps.py`
  - `test_utc_now_aware_and_locale_independent` — assertends `+00:00`, `tzinfo == timezone.utc`,
    and same value under `TZ=Europe/Madrid`.
  - `test_future_stamp_collects_delivered_spec` — fixture entry `run_started_at = utc_now() + 1h`,
    monkeypatched `gh_json_pages` returning one bot comment dated earlier; assert
    `stage_delivered(...) is True` and a `stamp-anomaly` record captured.
  - `test_unparseable_stamp_still_delivered` — `run_started_at = "not-a-date"` → `True`, no raise.
  - `test_normal_stamp_requires_comment_after` — bot comment dated *before* a valid UTC stamp →
    `False`.
  - `test_naive_stamp_age_path_no_raise` — assert the age computation returns unknown/in-flight
    instead of raising.
  - `test_digest_byte_stable_across_scans` — same fixtures scanned twice → identical bytes.
- **Changed** `tests/test_worker_lifecycle.py`
  - Add `test_empty_live_attempts_spawn_allowed` asserting PR #18's guard exists
    (`reverify_before_spawn({}, ...) -> (True, ...)`); guarded with the same skip convention the
    file already uses if #18 has not merged yet.
- Run: `python -m pytest tests/` from `C:/github/software-factory` (no CI in this repo).

## Merge order & collision

`scripts/factory-scan.py` is concurrently edited by PR #18 (issue #12: liveness/duplicate/idle —
`reverify_before_spawn`, `stage_attempt`, `next_attempt`, ~790-830 and the spawn/attempt region
around 1200-1270) and PR #19 (issue #10: config root discovery — config loading / owners
resolution near the top of the file). #15 is already merged (6a371f3).

- Intended order: **#18 lands first, then #19, then #16 rebases onto the resulting head.**
  Rationale: #16's C4 hunk sits in the same block as #18's liveness bookkeeping
  (`scripts/factory-scan.py:805-850`), so rebasing #16 after #18 is the only ordering that
  avoids a conflict in that block. #19 touches config discovery, which #16 does not touch.
- Hunk discipline: each #16 change is anchored to a distinct function — C1/C2 in `_utc` +
  module-level helper, C3 inside `stage_delivered`, C4 only the two lines of the age expression,
  C5 in a different file (`SKILL.md`). No hunk spans a function boundary, no hunk touches config
  discovery, so all four rebase cleanly onto #18-only, #19-only, or both.
- `docs/specs/issue-16.md` and new test files are additive-only files — no collision surface.

## Out of scope

- The empty-`live_att` `max()`/`min()` crash guard and all attempt/duplicate/idle logic — owned
  by PR #18 (branch `factory-software-factory-12b`, head 05a80b8). Asserted here, not written here.
- Phase precedence, `merge_gate` semantics, gate actor verification (`issue_events_actor_label`,
  `>=` bot-comment ordering rule, forge stripping) — unchanged.
- Digest format — stays byte-stable: `key phase action` only, sorted, no timestamps or paths.
- Timezone handling for GitHub-side timestamps (they are already UTC) — unchanged.
- Any ledger write to `state/ledger.json` during this spec run — none.

<!-- factory-bot -->
