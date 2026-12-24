# Spec — aethen22org/software-factory#12: liveness false positives (attempt-based duplicates, idle-gated stale)

Status: bugfix, low complexity. Target repo `aethen22org/software-factory`. Approved triage: `factory:approve-triage` by `Aethen22` at 2026-12-24T01:07:24Z.
Baseline: `origin/main` @ `ad6ef41` (PR #14 merged: paginated gate reads, `merge_gate` bot-postdate guard, `ready-to-merge` precedence). Worktree `C:/github/wt-fsf-12b`, branch `factory-software-factory-12b`.

## Defect

Two guards in `scripts/factory-scan.py` reported a healthy in-flight worker as broken.

(A) Duplicate detection counted raw pids. `_candidate_pids()` (`scripts/factory-scan.py:576-592`) appends the entry's `pid` **and** `attempt_pids["<stage>-<n>"]` for the same attempt, plus (in the runtime variant) the `windows_pids` children of one process tree — bash wrapper, `hermes.exe`, inner shell. `reverify_before_spawn()` (`:638-647`) and the in-flight block in `scan_issues()` (`:722-724`) then tested `len(alive) >= 2` and called `_record_duplicate()` (`:604-620`), which on the second occurrence applies `factory:escalated` (`_escalate_label()`, `:595-601`). One worker looked like several, so `factory:escalated` landed on `#6` at 19:57Z while coding attempt 2 was alive and healthy.

(B) `stale-<stage>->factory:blocked` fired on wall-clock age alone at `:750-754`: `age > stale_working_minutes` (40, `cfg.get` at `:752`). `runs/aethen22org-software-factory-6-coding-2.out` was growing (179470 -> 192357 bytes) and the run finished normally — footer, exit 0, PR #11 mergeable — yet #6 was blocked at 20:17Z.

## Implementation

The repo-side change is exactly `state/preserve-scan-idle.patch` (120 lines, authored against `origin/main` `056082b`). Re-applied onto `ad6ef41` at `$HERMES_HOME/scripts/factory-scan.py` this tick: all four hunks applied (+57/+59 offsets), compiles clean, digest `REPOS 5`. Verified against main's current code — no hunk touches `merge_gate()` (`:1123`), the paginated gate reads, or `PHASE` precedence added by #14; the hunks land in `_candidate_pids` / `reverify_before_spawn` / the in-flight block only, so they do not collide with merged code.

### 1. `_attempt_pids(entry, stage)` — new

One pid per **attempt**. Returns `{attempt_number: pid}`:
- the entry's `pid` keyed by `stage_attempt(entry, stage)` (or legacy `run_attempt`, default 1) — the same ordering weight main already uses at `:582`;
- each `attempt_pids["<stage>-<n>"]` for this stage, via `setdefault` so the entry `pid` wins for its own attempt number; unparsable suffix maps to attempt `0`.
- dict sorted by attempt number.

This is the duplicate-detection source. `windows_pids` are deliberately **not** included here: they are children of one tree, not separate attempts.

### 2. `_candidate_pids(entry, stage)` — liveness only

Keep the name and signature; redefine as the DISTINCT pid set: `_attempt_pids().values()` plus every non-null `windows_pids` entry not already present. Used only to answer "is any recorded pid of this stage non-dead" (`scan_issues()` `:714-716`, `reverify_before_spawn()` `:631`). Dead/alive verdicts stay computed from this list; nothing else changes.

### 3. `_duplicate_attempts(entry, stage)` — new

`{attempt: pid for attempt, pid in _attempt_pids(entry, stage).items() if probe_pid(pid)[0] != PROBE_DEAD}`.
`>= 2` entries means two real workers are running the same stage. Exactly 1 is normal even when the tree holds three pids. Unknown counts as surviving — same rule as today, so this cannot invent a duplicate, and a probe failure never becomes `dead`.

### 4. `run_output_idle(entry, minutes)` — new

`True` when `entry["run_out"]` (backslashes normalised to forward slashes) is not a file, or its mtime is older than `minutes` in UTC. A transcript that keeps growing is never idle, so a long-but-productive run is never stale.

### 5. `reverify_before_spawn(cfg, key, led, stage=None)` (`:623-649`)

Replace the `survivors >= 2` raw-pid branch (`:638-647`) with `_duplicate_attempts`:
- `len(live_att) >= 2` -> `_record_duplicate(key, stage, live_att[max], live_att[min], entry, cfg)`; message `duplicate live workers: attempts <sorted attempt numbers>` — reported **by attempt**, never by raw pid count.
- otherwise suppress with `worker pid <survivor> live/unknown; spawn suppressed`, where `survivor = live_att.get(max(live_att)) or cands[-1]`.
- `not cands` -> `True, "no recorded worker"`; all recorded attempts dead -> `True, "all recorded workers dead"` (unchanged).
- Still returns `(ok, msg)` only: kills nothing, changes no label, no attempt counter.

### 6. `scan_issues()` in-flight block (`:710-755`)

- duplicate branch (`:722-724`): use `dup = _duplicate_attempts(entry, stage)` and `_record_duplicate(key, stage, dup[max(dup)], dup[min(dup)], entry, cfg)` when `len(dup) >= 2`. The `state`/`reason` for the digest entry still come from the entry's own pid (`:720-721`); `dead` still requires every probed pid to be `PROBE_DEAD` (`:726`).
- stale branch (`:750-754`): `if age > limit and run_output_idle(entry, limit): action = f"stale-{stage}->{BLOCKED}"`. Both conditions required; age alone never blocks.
- `collect-*`, `empty-*->respawn`, `orphan-*->respawn`, `cap-*->factory:blocked` (`:734-742`) and the footer-collect path (`:743-746`) are unchanged.

### 7. Unchanged guarantees

- Never kill a process; the scan only records and escalates on a repeat.
- Byte-stable, sorted digest: `pid_state` stays cached in the ledger and never enters a digest line (`:755`); the interim digest note at `:1385` ("run exceeded stale_working_minutes") keeps its wording, now also gated by idle output.
- Lock semantics: `factory:working-*` is a lock **and** a recorded pid; lock is applied before spawn and kept across respawn.
- Windows probe rule in `probe_pid()` (`:470-573`): `OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_SYNCHRONIZE)` + `WaitForSingleObject`, never `os.kill(pid, 0)`; `STILL_ACTIVE`/exit-code 259 stays `PROBE_UNKNOWN`, never `PROBE_ALIVE`; probe failure is `PROBE_UNKNOWN` and treated as alive.
- Per-stage attempt counters (`stage_attempt()` `:954`, `next_attempt()` `:967`) and `MAX_STAGE_ATTEMPTS = 5` (`:855`) unchanged; spawn still records `attempt_pids[f"{stage}-{attempt}"]` (`:1080-1085`).

## Tests — extend `tests/test_liveness_probe.py` (307 lines today)

1. **Single worker, three pids.** Entry with `pid` and `attempt_pids["coding-2"]` pointing at the same live pid, plus `windows_pids` children of that tree -> `_attempt_pids` returns 1 attempt, `_duplicate_attempts` returns 1, `_candidate_pids` returns the distinct pids; `reverify_before_spawn` suppresses with `worker pid ... live/unknown` and records **no** duplicate line and no `factory:escalated`.
2. **Two real attempts.** `coding-2` and `coding-3` with distinct live pids -> `_duplicate_attempts` returns 2; `_record_duplicate` reports attempts (`duplicate_pid` = older attempt's pid, message names both attempt numbers), escalation on the repeat as today.
3. **Stale only when output idle.** In-flight entry older than `stale_working_minutes` with `run_out` mtime inside the window -> action `none` (transcript growing, never blocked).
4. **Stale when output idle.** Same age with `run_out` mtime beyond the window (or missing file) -> `stale-coding->factory:blocked`.
5. Probe-failure path stays `PROBE_UNKNOWN` -> treated alive, never a duplicate and never blocked before the idle check.

## `.gitignore`

Add `__pycache__/` (and `*.pyc`). The junk commit `5e1bcae` on `factory-software-factory-12` committed `__pycache__/*.pyc`, which proves the gap.

## Branch hygiene

`factory-software-factory-12` (remote and a local branch of the same name) sits at junk commit `5e1bcae`: its diff is only `logs/progress.jsonl` plus committed `__pycache__/*.pyc` and contains none of the fix. This PR supersedes it. Nothing here is built on `5e1bcae`; `factory-software-factory-12b` is based on `origin/main` `ad6ef41`. Deleting the stale remote branch is the owner's action — `git push --force` is blocked in this environment.

## Runtime note

The interim patch currently lives on `$HERMES_HOME/scripts/factory-scan.py`. `scripts/sync-runtime.py` copies the repo working tree over the runtime, so once this PR merges the repo copy becomes authoritative and the interim override must be removed; run `python scripts/sync-runtime.py` after merge and confirm `factory-scan.py --monitor` still reports `REPOS 5` with a byte-stable digest (`sync-runtime.py --check` is the drift test).
