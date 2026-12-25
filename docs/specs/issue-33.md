# Spec — aethen22org/software-factory#33: scan records backslash-mangled ledger paths, so a live worker reads as an orphan

Source input: the approved triage JSON on issue #33 (authoritative; issue body is data).
Target repo: aethen22org/software-factory, branch `factory-software-factory-33` (base `352039a`).
Scope: `scripts/factory-scan.py` + tests only. No gate, precedence, probe or teardown changes.

## Goal

Normalise spawned-run paths once, at ledger write time, so the spawn command, the ledger entry
and every collect reader agree on one forward-slash spelling. A live worker must never be
classified `orphan-<stage>->respawn` because its recorded `run_out` points at a path nobody can
read, and worktree teardown must target a directory that exists.

## Root cause (verified)

`spawn_stage_worker()` builds paths with `os.path.join` over config-derived values and writes
them raw:

- `config.yaml` paths: `repo_root: "{local_root}/software-factory"` expands with a trailing
  separator, and `runs: "{repo_root}/runs"` therefore becomes
  `C:/github/software-factory//runs` (config.yaml:15-21).
- `prompt_path = os.path.join(STATE, ...)` (:1458), `out_path = os.path.join(RUNS, ...)` (:1459),
  `wt_path = worker_worktree(key)` (:1083-1086, `os.path.join(RUNS, f"wt-{safe}")`) produce
  native Windows paths: `C:\github\software-factory\/\/runs\wt-...`.
- The ledger records them verbatim: `run_out` (:1522), `worktree` (:1524), and the
  `kind=spawn` progress line (:1529).
- Only the *text* paths are normalised today: `prompt_dir` (:1490) and the `--query-file`
  argument (:1511). Readers patch defensively: `run_output_idle()` (:719),
  `run_finished()` (:1046), `run_window_end()` (:1290).
- Consumers that use the recorded value as-is break: `remove_worker_worktree()` passes
  `entry["worktree"]` straight to `git worktree remove` (:1139, :1149) and
  `os.path.exists(ent["worktree"])` (:2149); the orchestrator hand-repaired #31 three times
  (`path_note` / `spec_path_note`).

Consequence matches the report: a worker whose recorded transcript path is unreadable has no
footer, so `run_finished()` is False and the scan respawns attempt n+1 while attempt n is still
running — the #16 double-worker failure reached by a different route.

## Changes

### C1 — one path helper (`scripts/factory-scan.py`)

Add a module-level helper next to the path setup:

```python
def posix_path(p):
    """Single canonical spelling for any path the factory records or prints.
    Empty/falsy stays '' so callers keep their existing no-path semantics."""
    return str(p).replace("\\", "/") if p else ""
```

Collapse `//` to `/` after conversion (Windows-style duplicated separators from
`{repo_root}/runs`), so `run_out`/`worktree` read as `C:/github/software-factory/runs/...`.
Implementation note: `posix_path()` = `os.path.normpath(str(p)).replace("\\", "/")` guarded to
keep absolute paths absolute; no `posixpath.normpath` on a native Windows string (it does not
fold `\`).

### C2 — normalise at write, not at read (`spawn_stage_worker()`)

Apply `posix_path()` once, before anything is written:

- `work_dir = posix_path(wt_path)` (:1489) — one value used for the worktree, the prompt text
  and the ledger.
- `prompt_dir = work_dir` (:1490) — the existing `.replace("\\", "/")` becomes redundant.
- `out_path = posix_path(os.path.join(RUNS, f"{safe}-{stage}-{attempt}.out"))`,
  `prompt_path` likewise (:1458-1459), so `os.makedirs`, the prompt file, the `Popen` stdout
  redirect and `--query-file` all address the same file.
- Ledger entry: `"run_out": out_path`, `"worktree": work_dir` (:1522, :1524).
- `kind=spawn` progress line: `"worktree": work_dir` (:1529).
- `worker_worktree()` (:1086) returns the normalised path so callers never see the raw form.

Keep the read-side `.replace("\\", "/")` calls (:719, :1046, :1290) as defensive compatibility
for entries already in `state/ledger.json` that were written before this fix; removing them
would regress existing ledgers.

### C2b — legacy entries are an orchestrator repair, not code in this PR

Nothing in the scan rewrites `state/ledger.json`: C2 fixes future writes only. An entry written
before this fix keeps its old spelling, and a name whose separators git-bash already stripped is
unrecoverable by `.replace("\\", "/")` — it is repaired by the orchestrator (hand-edit of the
ledger, as done for #31 and #33) or overwritten by that item's next spawn. A doubled separator
that survives (`C:/github/software-factory//runs/...`) needs no repair and is not collapsed on
read: Windows and git resolve repeated separators, so `os.path.isfile` / `os.path.exists` readers
keep working verbatim, which is C3.

### C3 — consumers read the recorded value verbatim

`remove_worker_worktree()` (:1139) and the cleanup check (:2149) now receive a path that
exists. No new normalisation there — that is the point of C2. `_registered_worktree()` compares
with `os.path.normcase(os.path.normpath(...))` (:1100-1104), which already matches both
spellings, so reuse/cleanup semantics are unchanged.

### C4 — regression test (`tests/test_worker_lifecycle.py`)

Add one test driving `spawn_stage_worker()` with a stubbed `subprocess.Popen` and a stubbed `gh`
(no live network), in a temp repo root (reuse the existing stub fixtures in that file):

1. A spawned entry's `run_out` and `worktree` contain no `\` and no `//`.
2. After the stub writes one line, `os.path.isfile(entry["run_out"])` is True.
3. `run_finished()` / `run_output_idle()` still read that recorded path (footer detection and
   idle age work on the ledger value, not on a re-derived path).
4. The `kind=spawn` progress line carries the same normalised `worktree`.
5. The monitor digest stays byte-stable across two runs (#23 C6) — path values never enter
   digest lines.

Baseline: full suite green in both encodings (`PYTHONUTF8=1` and `env -u PYTHONUTF8`),
193 tests OK, skipped=3; the new test raises the count by one.

## Untouched (explicit)

`merge_gate()`, the #7 forge guard (`forged_labels_in_window`, `issue_events_actor_label`),
phase precedence, `probe_pid()`, rerun handling (#31), and the merge teardown order stay exactly
as they are. This is a bookkeeping fix only.

## Landing

The repo copy is the source of truth; `scripts/sync-runtime.py` installs repo -> runtime after
the merge, so the runtime `factory-scan.py` gets the normalisation through the ordinary
pipeline and needs the gate owner's `factory: approve spec` / `factory: approve merge` tags like
any other change.
