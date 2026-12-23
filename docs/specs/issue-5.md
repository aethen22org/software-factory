# Spec — issue #5: platform-safe worker liveness probe

Baseline: worktree `C:/github/wt-fsf-5`, branch `factory-software-factory-5`, base `af82744` (merged main).
Every line number below was read from that worktree, not from the unmerged PR #4 checkout.

## 1. Defect as it exists in merged main

`scripts/factory-scan.py` in-flight branch, `scan_issues()` lines 445-469:

- 447 `pid = entry.get("pid")`
- 449-453 `try: os.kill(int(pid), 0) except (OSError, ValueError): dead = True`

On Windows signal 0 is not a harmless existence check: it terminates processes we own (observed exit 3221225794), and raises `OSError` for the packaged `hermes.exe` while that process is still running. Both paths set `dead = True`, so lines 455-461 emit `collect-` / `cap-` / `orphan-<stage>->respawn`, and `main()` lines 639-642 call `spawn_stage_worker()` — a second worker into the same clone holding the same lock. Ledger evidence: `#2 duplicate_note` (pid 32412 exited, pid 7208 survived the probe and delivered PR #4).

`ValueError` also maps to `dead`, so a corrupt ledger value respawns on its own.

## 2. New API: `probe_pid()`

Insert immediately after `gate_comment()` (line 387), before `scan_issues()`, so both `scan_issues()` and `spawn_stage_worker()` use one probe. Stdlib only — `ctypes` is stdlib, matching the no-third-party-import rule in this file.

Module constants, next to the label constants (lines 139-146):

```
PROBE_ALIVE, PROBE_DEAD, PROBE_UNKNOWN = "alive", "dead", "unknown"
STILL_ACTIVE_RUNNING     = 259     # winnt.h STILL_ACTIVE: running-process value AND a real exit code
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_SYNCHRONIZE              = 0x0010
WAIT_OBJECT_0, WAIT_TIMEOUT, WAIT_FAILED = 0, 258, 0xFFFFFFFF
ERROR_INVALID_PARAMETER, ERROR_ACCESS_DENIED = 87, 5
```

`probe_pid(pid) -> (state: str, reason: str)`:

- Input hygiene first. `int(pid)` failure -> `(PROBE_UNKNOWN, "malformed pid")`; `pid <= 0` -> `(PROBE_UNKNOWN, "non-positive pid")`. No signal is ever sent for these.
- Windows (`sys.platform.startswith("win")`): `import ctypes` inside this branch only, so POSIX runs never touch kernel32.
  1. `handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_SYNCHRONIZE, False, pid)`.
     `handle == 0` -> read `GetLastError()`: `87` -> `(PROBE_DEAD, "no such process")`; `5` or anything else -> `(PROBE_UNKNOWN, "OpenProcess failed: winerr N")`.
  2. `WaitForSingleObject(handle, 0)` — this is the decision, not the exit code (see §3).
     `WAIT_TIMEOUT` -> `(PROBE_ALIVE, "wait timeout")`.
     `WAIT_OBJECT_0` -> terminated: `GetExitCodeProcess(handle, byref(code))` for diagnostics, `(PROBE_DEAD, f"exited code {code}")`; if `GetExitCodeProcess` itself fails -> `(PROBE_UNKNOWN, "exit code unreadable")`.
     `WAIT_FAILED` -> retry `OpenProcess(PROCESS_SYNCHRONIZE)` once; if that wait also fails (observed on this host: winerr 5 ERROR_ACCESS_DENIED for both masks), there is no wait-state. Then `GetExitCodeProcess` is the only evidence: exit code **259** -> `(PROBE_UNKNOWN, ...ambiguous...)`, never `PROBE_ALIVE`; any other code -> `(PROBE_DEAD, f"exited code {code}")`; if that call fails -> `(PROBE_UNKNOWN, "WaitForSingleObject failed: winerr N")`.
  3. `CloseHandle(handle)` in a `finally` for every path.
- POSIX: `os.kill(pid, 0)` success -> `(PROBE_ALIVE, "signal 0 ok")`; `OSError` with `errno == ESRCH` -> `(PROBE_DEAD, "no such process")`; `errno == EPERM` -> `(PROBE_UNKNOWN, "operation not permitted")`; any other `OSError` -> `(PROBE_UNKNOWN, f"{type(e).__name__}")`.

Hard rule: a probe failure is never `PROBE_DEAD`. Only an explicit not-found (`ESRCH` / winerr 87) or an explicit terminated state counts as dead.

## 3. "Still running" vs "exited with code 1"

`GetExitCodeProcess` alone cannot decide, because `STILL_ACTIVE` (1) is the value returned for a running process *and* a plausible legitimate exit code 1. So the state of the process object decides:

- `PROCESS_SYNCHRONIZE` handle + `WaitForSingleObject(handle, 0)`: `WAIT_TIMEOUT` means the handle is unsignalled, i.e. the process is running; `WAIT_OBJECT_0` means it terminated.
- The exit code is read *after* `WAIT_OBJECT_0` and only ever goes into the reason string for diagnostics — never into the alive/dead verdict.
- For the child we just spawned in `spawn_stage_worker()` (lines 610-614), `proc.poll() is None` is authoritative in-process; `probe_pid()` exists for the cross-tick case where only a pid survives in the ledger.

## 4. Scan integration

- Lines 449-453 become `state, reason = probe_pid(pid)` and `dead = (state == PROBE_DEAD)`.
- `PROBE_ALIVE` and `PROBE_UNKNOWN` fall through to the existing else-branch, lines 462-469: no `run_started_at` -> `stale-orphan-<stage>`; age > `stale_working_minutes` (40, `config.yaml:64`) -> `stale-<stage>->factory:blocked`. So UNKNOWN is bounded by the age backstop and can never respawn.
- UNKNOWN + a run output carrying the session footer -> `collect-<stage>`: on a host where no wait-state is obtainable, `run_finished()` is the evidence the worker completed, so the run is collected instead of blocking at 40 minutes. ALIVE never collects (a live worker holding the lock is left alone).
- The in-flight branch probes `_candidate_pids(entry, stage)` — the current pid plus every recorded per-attempt pid for that stage — so a duplicate live worker from an earlier attempt is visible while in flight, not only on the respawn path. `dead` requires every candidate to be dead.
- Digest stays byte-stable: line 470 keeps `{key} {phase} {action}` verbatim. Probe detail goes to `stderr` only (same convention as `PATH-INFO` at line 514), and to the ledger as `pid_state` — written only when the value changes, so the ledger never churns the digest.
- Liveness log, once per change: `log_progress({"kind": "liveness", "item": key, "stage": stage, "pid": pid, "state": state, "reason": reason})` when `state != entry.get("pid_state")`.

## 5. Re-verify before spawn + duplicate detection

New `reverify_before_spawn(cfg, key, led) -> (ok, msg)`, called at `main()` lines 639-642 immediately before `spawn_stage_worker(cfg, item, led)`, and again inside `spawn_stage_worker()` just before the `Popen` at line 610 (scan->spawn is not atomic; a concurrent tick or agent can rewrite the ledger between them).

- Candidates: `entry.get("pid")` plus every value in `entry.get("attempt_pids", {})` for that stage.
- If any candidate probes `PROBE_ALIVE` or `PROBE_UNKNOWN` -> return `(False, f"worker pid {p} live/unknown; spawn suppressed")`. `run_attempt` is not incremented, labels are untouched, nothing is spawned.
- If two or more candidates for one key survive the probe (`PROBE_ALIVE` or `PROBE_UNKNOWN`; dead candidates are excluded, so this cannot invent a duplicate): keep the newest (`attempt_pids[f"{stage}-{attempt}"]`), set `entry["duplicate_pid"] = older_survivor` and `entry["duplicate_stage"] = stage`, log `{"kind": "duplicate", "item": key, "stage": stage, "pid": newest, "duplicate_pid": older, "count": n}`, and suppress the spawn. The scan must never kill the duplicate — killing from the scan is exactly how the current probe destroys live children. The first occurrence is logged to `progress.jsonl` for the daily review; a repeat applies `factory:escalated` (labels only, never approve tags) for a gate-owner decision, not resolved here.
- `spawn_stage_worker()` records `entry["attempt_pids"][f"{stage}-{attempt}"] = proc.pid` alongside the existing update at lines 617-619 (additive keys only). Suppressed spawns still appear in `pending["spawned"]` with `ok=False` and the suppression message, so the orchestrator reads "suppressed", not "spawned".

## 6. Tests — new `tests/test_liveness_probe.py`

The repo has no tests directory and no manifest in merged main, so this adds an empty `tests/__init__.py` plus the file; stdlib `unittest`, run as `python -m unittest tests.test_liveness_probe` from the repo root. Win32-specific assertions are `@unittest.skipUnless(sys.platform.startswith("win"), ...)`.

1. `test_live_child_survives_the_probe` — `Popen([sys.executable, "-c", "import time; time.sleep(30)"])`; assert `probe_pid(pid)` state is `alive` or `unknown`, and assert `proc.poll() is None` after the probe (the child was not killed). `proc.terminate()` in `finally`. This is the regression the current `os.kill(pid, 0)` fails.
2. `test_exited_pid_is_dead` — short-lived child, `proc.wait()`, assert `dead`.
3. `test_exit_code_1_is_dead_not_alive` — child `sys.exit(1)`; assert `dead` and reason reports `exited code 1`. Pins the `STILL_ACTIVE` ambiguity: a wait-state verdict, not an exit-code verdict.
4. `test_packaged_worker_failsafe` — on win32, discover a running packaged `hermes.exe` pid (`tasklist` / `ps -W`) and probe it; assert state is not `dead`; `skip` when none is running. Today this returns a false dead.
5. `test_malformed_pid_is_unknown` — `probe_pid("not-a-pid")`, `probe_pid(0)`, `probe_pid(-1)` all return `unknown` and raise nothing.
6. `test_scan_live_pid_is_not_orphan` — monkeypatch `factory_scan.run` to return an item carrying `factory:working-spec`, ledger entry with the live pid; assert the emitted action is `none`, not `orphan-spec->respawn`.
7. `test_scan_unknown_never_respawns` — monkeypatch `probe_pid` to return `unknown`; assert no `orphan-*->respawn` action and `spawn_stage_worker` is never called; assert the age backstop (`stale-spec->factory:blocked`) is the only escalation path once `run_started_at` is older than 40 minutes.
8. `test_pre_spawn_reverify_suppresses` — ledger entry with a live pid; `reverify_before_spawn` returns `ok=False` and names the pid; `run_attempt` unchanged.
9. `test_duplicate_pid_recorded` — two live pids recorded for one key (`attempt_pids`); assert `duplicate_pid` holds the older pid and exactly one `kind=duplicate` progress line is written.
10. `test_run_finished_still_reads_mixed_separators` — legacy ledger `run_out` with backslashes still resolves via `run_finished()` unchanged (test_plan item 5).

## 7. What stays unchanged

- `run_finished()` lines 552-565 — session-footer rule and `\` -> `/` normalization.
- `MAX_STAGE_ATTEMPTS = 5` (line 568) and the cap path in `main()` lines 643-651.
- `stale_working_minutes: 40` (`config.yaml:64`) stays the only escalation for an UNKNOWN probe.
- Location resolution and `config.yaml` paths (lines 37-136) — nothing new.
- Spawn command form lines 610-614 (`hermes chat --query-file ... --oneshot -s software-factory --run-budget 420`, `start_new_session=True`, `cwd=REPO_ROOT`) and prompt building lines 592-608.
- Gate verification (`issue_events_actor_label` 320-332, `gate_comment` 351-386) and `scan_projects` 487-538.
- `scripts/sync-runtime.py` and `scripts/factory-log.py`.
- Docs in the same commit: `skills/software-factory/SKILL.md` line 29 names `os.kill(pid, 0)`; reword to "the platform-safe `probe_pid()`; a probe failure is UNKNOWN and treated as alive; `stale_working_minutes` (40) is the backstop". `sync-runtime.py` copies the skill to the runtime after merge.

## 8. Interaction with PR #4 (unmerged branch)

- Per-stage attempt keys are NOT in merged main. `stage_attempt()` does not exist in this worktree; the scan reads `run_attempt` at line 584 (spawn) and line 458 (cap). Workers already write `spec_attempt` / `coding_attempt` keys (see `state/ledger.json` #1, #2, #5) and merged main ignores them. Issue #5 keeps the cap on `run_attempt` and does not adopt per-stage attempt keys — that is PR #4's scope. If #4 merges first, `reverify_before_spawn()` attaches to its `stage_attempt()` path; if #5 merges first, #4 must call `probe_pid()` instead of `os.kill(pid, 0)`.
- `os.path.join`-built prompt/run paths (test_plan item 5) are already in merged main at lines 588-589, from `af82744`. No PR #4 dependency there.
- test_plan item 7 (`python scripts/sync-runtime.py --check`) must be run against merged main after this branch merges. Syncing while PR #4's branch is checked out installs unmerged code, which is why `--check` currently reports drift "none" while the runtime differs from main.

## 9. Acceptance criteria for the coding stage

1. No `os.kill(pid, 0)` remains anywhere in `scripts/factory-scan.py`.
2. `probe_pid()` returns `alive`/`dead`/`unknown` with the exact error mapping in §2; `unknown` never produces `orphan-*->respawn`.
3. The Windows verdict comes from `WaitForSingleObject` whenever a synchronizable handle can be obtained; on a host where it cannot (winerr 5 for both masks), exit code 259 is `unknown` and never `alive`. A child that exits 1 is reported dead.
4. `reverify_before_spawn()` runs at `main()` and again before the `Popen`; a live worker holding `factory:working-*` is never double-spawned.
5. `attempt_pids` is recorded on spawn; a second live pid for one key sets `duplicate_pid` and logs `kind=duplicate`; the scan never kills a process.
6. `tests/test_liveness_probe.py` passes on Windows (all 10 cases) and on POSIX (cases 1, 2, 5, 6, 7, 8, 9, 10; 3 and 4 skipped).
7. Digest for a live in-flight item is unchanged in shape: `{key} {phase} none`.
8. `python scripts/sync-runtime.py --check` reports no drift after merge.

<!-- factory-bot -->
