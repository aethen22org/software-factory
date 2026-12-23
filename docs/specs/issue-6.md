# Spec: aethen22org/software-factory#6 — sync from merged main, workers in per-item worktrees

Design target: **merged default branch as of af82744** (this worktree, `factory-software-factory-6`).
All line numbers below are from `git show origin/main:<path>` / this checkout, not the
`factory-software-factory-2` working tree in `C:/github/software-factory`.

## 1. Defect being fixed

`scripts/sync-runtime.py`:
- `sync()` (lines 125-152) walks the working tree: `os.listdir(repo_root/scripts)` at line 138
  and `repo_root/skills/software-factory` (map_pairs, 127-131), byte-compares on-disk src vs dst
  (144-145) and `shutil.copy2(s, d)` at 151.
- `main()` (159-174) prints `DRIFT none` (163) when runtime equals the **working tree**, so a
  dirty stage branch installs unmerged code and the drift test cannot see it (incident: #1 merge).

## 2. Source = default-branch blobs

New helper in `sync-runtime.py`:

```python
def resolve_default_branch(repo_root):
    # git -C <repo> symbolic-ref refs/remotes/origin/HEAD -> refs/remotes/origin/main -> "origin/main"
    # fallback: config.yaml top-level `default_branch` (new optional key, default "main")
    # if both missing -> error naming the commands tried (same style as line 100)

def default_sha(repo_root, default):
    # git -C <repo> rev-parse <default>  -> 40-hex sha used in the progress note

def default_files(repo_root, default):
    # git -C <repo> ls-tree -r --name-only <default> -- scripts skills/software-factory
    # inventory comes from the merged commit, NOT os.listdir
```

`sync()` replaces the 127-152 loop: for each name in `default_files()`, get bytes with
`git show <default>:<name>` (stdout of `run(...)`, binary-safe), compare against the runtime file,
copy only if different. The map_pairs destinations (128-130) stay as-is.

**Missing-in-default is an error, never a silent skip.** Two cases:
- a path present in the working tree but absent from `<default>`: reported as
  `MISSING-IN-DEFAULT <path>` and counted as drift; sync exits 1 (it would otherwise install
  unmerged content).
- a file present in the runtime but absent from `<default>`: reported as
  `STRAY-RUNTIME <path>` (runtime ahead of what was merged) and counted as drift.
The existing `missing` list (132, 135, 147) becomes these two explicit buckets; nothing is skipped.

## 3. Refuse to sync off the default branch

Before copying anything, `sync()` reads `git -C <repo> symbolic-ref HEAD`:
- if HEAD does not resolve to the default branch, raise
  `SyncRefusedError("HEAD is on <branch>, not <default>; refusing to sync")`.
- `main()`'s existing `except` at 180-182 turns that into `SYNC-FAILED SyncRefusedError: ...`
  and `sys.exit(1)`. **Zero files are copied, zero progress lines written** — the check runs
  before the loop, so the `shutil.copy2` path is never reached.
- `--check` on a non-default HEAD does not exit 1 (it is a report, not a write); it prints the
  blob comparison plus `HEAD <branch> != <default>`.

## 4. `--check` semantics

`--check` compares runtime bytes against **default-branch blobs**, not the working tree.
So `DRIFT none` now means "runtime equals what was merged", even with a dirty checkout on a stage
branch. Conversely real drift surfaces on the first run after this lands — the daily review may
report new drift lines that were previously masked (risk accepted in triage).

## 5. Progress line carries the source revision

`main()` 167-173 becomes one line with `kind=sync` (already present at 171) and a note naming the
source sha:
`"note": "copied <names> from <sha>"` where `<sha>` is `default_sha(repo_root, default)`; when
nothing changed, `note` is `"unchanged from <sha>"`. `json_line` (155-156) keeps sort_keys=True.

## 6. Stage workers in per-item git worktrees

`scripts/factory-scan.py`, `spawn_stage_worker()` (571-623): `cwd=REPO_ROOT` at line 614 makes the
worker edit the control-plane checkout that `sync-runtime.py` reads. Change:

- `wt_path = os.path.join(RUNS, f"wt-{safe}")` (same `safe` slug as line 587; `runs/` is resolved
  at 99 and config.yaml line 21).
- Create before Popen: `git -C <repo_root> worktree add <wt_path> <default>` (detached start from
  the merged commit). For coding stages the worker still creates/pushes its own
  `factory-<repo>-<n>` branch inside that worktree; nothing is checked out in the main checkout.
- `subprocess.Popen(..., cwd=wt_path)` replaces line 614.
- Ledger entry gains `"worktree": wt_path` alongside `pid`/`run_out` (617-619), so the collect step
  knows where the edits live.
- Prompt body (600-606) says "Work only inside <wt_path>" instead of `REPO_ROOT`, and keeps
  "Never push to a default branch" and the execute_code note.

Lifecycle / cleanup:
- Remove only when the worker is finished: `git worktree remove --force <wt_path>` after
  `run_finished(entry)` (552-565, session-footer check) returns True, or after an owner `abort`.
- **Never remove while in flight** — that deletes uncommitted worker edits.
- Windows liveness rule: do **not** reintroduce `os.kill(pid, 0)` semantics (line 451 is the known
  defect from #5: it kills processes we own and raises for packaged `hermes.exe`). Cleanup gating
  uses `run_finished()` plus `ps -W | awk '$4==<pid>'`, never the 451 path. A stale/ orphan lock
  keeps an existing worktree rather than deleting it.
- Cleanup failures are logged (`kind=worktree`, `status=fail`) and never abort the scan.

## 7. Scan digest stays byte-stable

Worktree paths, pids, and shas must not enter the digest lines built at line 470. Anything new
goes to the ledger and `log_progress` (541-549) only, so `monitor` keeps skipping identical ticks.

## 8. Unchanged

- `sync-runtime.py` stays **stdlib-only** (`subprocess` is stdlib; no pyyaml) — `parse_config`
  (50-77) untouched.
- Config-location precedence untouched: env -> config `paths:` -> derived
  (`sync-runtime.py` 80-122; `factory-scan.py` 74-101, 124-135). No machine path in source.
- Gate/label semantics untouched: `phase_from_labels` (289), `issue_events_actor_label` (320),
  `gate_comment` (351), `same_login` (284), working labels + `stale_working_minutes` (467-469),
  `MAX_STAGE_ATTEMPTS` (568). No new or changed `factory:approve-*` / `factory:abort` labels.

## 9. Relationship to PR #4 (`factory-software-factory-2`)

Both branches share base af82744. Any PR #4 edit inside these regions conflicts textually:
`sync-runtime.py` `sync()` 125-152 / `main()` 159-174, and `factory-scan.py`
`spawn_stage_worker()` 571-623 / in-flight block 443-469. Operationally PR #6 must merge **after**
PR #4 (or be rebased onto it) — this spec describes merged main at af82744 only, so its line
numbers move once #4 lands. `state/` and `runs/` are gitignored, so #4 does not affect them.

## 10. Tests (`tests/test_sync_runtime.py`)

Exactly the triage test_plan: HEAD non-default -> exit 1 naming branch, nothing copied; HEAD
default + dirty tree -> runtime == `git show <default>:<path>`; `--check` -> drift vs blobs,
`DRIFT none` when runtime matches merged content despite dirty tree; missing-in-default ->
`MISSING-IN-DEFAULT`; progress line has `kind=sync` and `from <sha>`; `spawn_stage_worker` ->
`cwd` is `runs/wt-<safe>`, control-plane checkout unmodified, digest byte-stable; removal gated on
`run_finished()`.

<!-- factory-bot -->
