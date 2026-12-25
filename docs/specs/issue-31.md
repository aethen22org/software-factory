# Spec — aethen22org/software-factory#31: rerun gate command never spawns and blocks the merge transition

Attempt 1, stage spec. Worktree `C:/github/software-factory/runs/wt-aethen22org-software-factory-31`,
branch `factory-software-factory-31`, base `origin/main` `5b0b3c7`. Line numbers below were read
from that checkout (`scripts/factory-scan.py`, 2185 lines), not quoted from the triage.

Bugfix, complexity medium, patch on the control plane itself. No gate loosening: `factory: rerun
<stage>` keeps requiring an owner-authored, unbot-marked, first-line comment whose stage is in
`STAGE_NAMES`.

## 1. What the code does today (verified)

`scripts/factory-scan.py`:

- `stage_from_action()` is defined **twice**: `:140-146` (prefixes `orphan-`/`empty-`/`rerun-`,
  splits on `->` and `:`) and `:1188-1196` (`ACTION_STAGE` lookup `:179-185`, prefixes
  `stale-orphan-`/`orphan-`/`empty-`/`collect-`/`cap-`/`stale-`, splits only on `->`). The later
  definition wins at import and omits `rerun-`, so `rerun-coding` resolves to `""` and
  `spawn_stage_worker()` (`:1441`, guard `:1446-1448`) returns `False, "no stage"`. The scan's
  own spawn path for reruns is dead; reruns only ran when the orchestrator spawned by hand.
- `main()` dispatch treats `rerun-*` as a spawn action (`:2044`) and logs
  `kind=rerun status=requested` (`:2051-2053`) before calling the failing spawn — so the job log
  records a request that never launched (`state/pending.json` 2026-12-25 00:06Z:
  `{"key": "#27", "ok": false, "msg": "no stage"}`).
- The rerun override in `scan_issues()` (`:947-957`) replaces **any** non-in-flight phase action,
  including `approve-merge->merge` set at `:855-857`. `entry["rerun_signal_id"]` (`:956`) is
  written but compared nowhere else in the file — a standing rerun comment re-emits
  `rerun-<stage>` every tick forever, so a genuine actor-verified `factory:approve-merge` can
  never reach `merge_stage()` (`:2108-2112`).
- `gate_comment()` rerun parsing (`:558-568`) is correct and stays untouched: owner-authored,
  non-bot, first non-empty line only, `STAGE_NAMES` (`:137`) validated, scope carried; newest
  signal wins (`:575`).
- Consumption bookkeeping today: none. `stage_attempt()` (`:1158`), `next_attempt()` (`:1175`);
  `spawn_stage_worker()` records `<stage>_attempt` + `<stage_underscore>_attempt` (`:1523-1533`).
- `stage_delivered()` (`:1396-1450+`) is deliberately **fail-open** for respawn decisions
  ("a gh failure never respawns"). Consumption needs the opposite direction — an unreadable
  delivery must not count as consumed — so this helper cannot be reused as-is (see §2.2).
- `tests/` has zero rerun coverage (`grep -n rerun tests/*.py` → no hits).

## 2. Design

### 2.1 C1 — one `stage_from_action()`, rerun-capable

Delete the `:140-146` definition; keep the `:1188` multi-word-safe version and add `"rerun-"` to
its prefix tuple (`:1193`). Tuple order only matters for `stale-orphan-` before `orphan-`;
`rerun-` collides with no other prefix. Dropping the old def loses nothing: actions are built as
`f"rerun-{stage}"` (`:954`) and never contain `:`, so the old `split(":")` was dead weight.

Post-fix resolution table (all via one function):

| action | stage |
|---|---|
| `rerun-coding` | `coding` |
| `rerun-review-recheck` | `review-recheck` |
| `collect-coding` | `coding` |
| `cap-spec->factory:blocked` | `spec` |
| `stale-orphan-spec` | `spec` |
| `approve-triage->spec` | `spec` (via `ACTION_STAGE`) |
| `none` / `revise-triage` | `""` |

`main()` dispatch (`:2044`) needs no change: with C1, `stage_from_action("rerun-coding")` is
`"coding"` and `spawn_stage_worker()` launches attempt `n+1` with the recorded scope.

### 2.2 C2 — a rerun signal is consumed once its forced attempt delivers

New helper next to `stage_delivered()`:

```python
def rerun_delivered(cfg, repo, num, stage, labels, entry):
    """Strict delivery probe for rerun consumption: True only when the artifact is positively
    observed, None when the read is unusable. stage_delivered() is fail-open for respawn; here
    fail-closed — an unreadable delivery never counts as consumed (#31)."""
```

- `review` / `adversary` / `review-recheck` → `True` (findings live on PR threads, same rationale
  as `stage_delivered` `:1400-1403`).
- `triage` → `"factory:awaiting-approval" in labels` (labels are already in hand, no gh read).
- `spec` → paginated bot-marked comments read **ok**; any with `created_at >= run_started_at`;
  gh failure or non-list → `None`; unparseable `run_started_at` → `None` (verdict unverifiable,
  not consumed — the attempt cap is the backstop, unlike `stage_delivered`'s respawn-safe `True`).
- `coding` → `gh pr list --state open --json headRefName` read ok and `entry["branch"] or
  factory-<repo>-<num>` present; gh failure → `None`.

Consumption test (new helper `rerun_consumed(entry, signal_id, stage)` wrapping the above):

```python
def rerun_consumed(cfg, repo, num, stage, labels, entry, signal_id):
    if entry.get("rerun_signal_id") != signal_id:
        return False                       # a newer rerun comment is not spent
    rec = entry.get("rerun_attempt")
    if rec is None or stage_attempt(entry, stage) < int(rec):
        return False                       # the forced attempt hasn't run/spawned yet
    return rerun_delivered(cfg, repo, num, stage, labels, entry) is True
```

Rewrite the override block (`:947-957`) as three branches:

```python
if sig and str(sig[0]).startswith("rerun:"):
    _rest = str(sig[0])[6:]
    _rstage, _sep, _scope = _rest.partition(":")
    if _rstage in STAGE_NAMES and not phase.endswith("-in-flight"):
        if action == "approve-merge->merge":
            ...C3 conflict path, merge action stays...
        elif rerun_consumed(cfg, repo, num, _rstage, labels, entry, sig[1]):
            entry["scope"] = ""            # drop stale scope before the phase action spawns
            led[key] = entry               # rerun spent: phase action stands
        else:
            action = f"rerun-{_rstage}"
            entry["scope"] = _scope.strip()
            entry["rerun_signal_id"] = sig[1]
            entry["rerun_attempt"] = next_attempt(entry, _rstage)   # attempt this signal drives
            led[key] = entry
```

`rerun_attempt` is recorded at scan time as `next_attempt(entry, stage)` — the same value
`spawn_stage_worker()` writes into `<stage>_attempt` later in the tick (`:1453`, `:1525`), so
they agree. If the spawn fails or caps, `<stage>_attempt` stays below `rerun_attempt`: the signal
is not consumed and retries next tick (today's retry behavior, preserved).

### 2.3 C3 — rerun never outranks approve-merge; report the conflict

Precedence is "most advanced state wins": an actor-verified merge gate is more advanced than a
forced rerun. When both stand:

- `action` stays `approve-merge->merge`; `merge_stage()` runs as normal and the teardown terminalizes
  the item, after which the standing rerun comment is moot (closed issue never scans again).
- Digest gains a stable line `{key} await-merge rerun-conflict {_rstage}` (same text every tick
  until resolved — byte-stable digest rule holds).
- Job log gains `log_progress(kind="rerun-conflict", item, stage=_rstage, status="conflict",
  worker="none", note="<rerun signal id> vs merge approval <actor>")` while the conflict stands.
- One bot-marked comment names both signals and the owner's options (merge now, `factory: abort`,
  or post a newer comment to override), guarded by `entry["rerun_conflict_reported"] = True` so it
  posts once, not every tick. Comment ends with `<!-- factory-bot -->`, so it can never read as a
  command (`gate_comment` skips markers, `:533`).
- Rerun still wins over every other phase action (`none`, `review`, `revise-*`…) — that is its
  purpose; only the merge gate outranks it. The in-flight guard (`:953`) is unchanged: a rerun
  never double-spawns a live worker.

### 2.4 C4 — regression tests (`tests/test_rerun_gate.py`)

Reuse the stub machinery from `tests/test_worker_lifecycle.py` (`CFG`, `KEY`, `REPO`,
`_StubSubprocess`, `issue_item`) like `tests/test_phase_precedence.py`; no network.

1. **Resolution**: `stage_from_action("rerun-coding") == "coding"`,
   `rerun-review-recheck == "review-recheck"`, `rerun-triage == "triage"`; regressions
   `collect-coding == "coding"`, `cap-spec->factory:blocked == "spec"`,
   `stale-orphan-spec == "spec"`, `approve-triage->spec == "spec"`, `none == ""`. Plus a
   guard that the module defines `stage_from_action` exactly once (count `def stage_from_action`
   occurrences in the source → 1), so the duplication class cannot return.
2. **Spawn path**: item in a non-in-flight phase with a standing owner rerun comment
   (stubbed `gate_comment` → `("rerun:coding:part 2", id)`) → scan emits `rerun-coding` with
   `rerun_attempt = n+1`, and `spawn_stage_worker()` (stubbed `run`/`Popen`) resolves the stage
   instead of returning `"no stage"`.
3. **Consumption**: entry `{rerun_signal_id: id, rerun_attempt: 2, coding_attempt: 2}` + positive
   delivery → action is the phase action (rerun suppressed), `scope` cleared. Gh read fails →
   rerun still fires. `coding_attempt = 1 < rerun_attempt` → rerun fires (retry). Different
   comment id → rerun fires (new signal, new scope).
4. **Merge conflict**: `await-merge` item + actor-verified approve-merge (stubbed
   `issue_events_actor_label` truthy) + standing rerun comment → action stays
   `approve-merge->merge`, digest contains `rerun-conflict`, conflict comment posted once and
   suppressed on the second scan with the same ledger entry.
5. **Whole suite**: `pytest tests/` green (existing 11 files unaffected — C1 changes only the
   surviving definition's prefix tuple, which tests/test_worker_lifecycle and
   tests/test_phase_precedence exercise for collect/cap/stale today).

## 3. Non-goals and invariants

- No gate loosening: rerun parsing (`gate_comment` `:558-568`) and owner/bot/first-line rules are
  untouched; no new labels; nothing touches `factory:approve-*`/`factory:abort` or
  `factory:ready-to-merge`.
- Digest stays byte-stable: the conflict line is state-derived, no timestamps; job-log lines are
  not in the digest.
- Repo copy only; the runtime copy under `$HERMES_HOME/scripts` lands via `sync-runtime.py` after
  the merge, per the control-plane convention.
- Cap behavior on rerun spawns is unchanged (`spawn_stage_worker` `:1454-1456` returns
  "attempt cap reached"); escalation stays on the in-flight cap path — out of scope for #31.
