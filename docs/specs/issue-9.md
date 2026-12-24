# Spec — aethen22org/software-factory#9: sync recursion (nested files)

Attempt 1, stage spec. Written in the dedicated worktree `C:/github/wt-fsf-9`
(branch `factory-software-factory-9`, based on `origin/main` `ad6ef41`). Line numbers
below were read from that checkout, not quoted from the triage.

## 1. What the code actually does today

`scripts/sync-runtime.py` (main `ad6ef41`):

- `SOURCE_DIRS` — `sync-runtime.py:26-29`: `("scripts", "runtime_scripts")`,
  `("skills/software-factory", "skill_dir")`.
- `default_files(repo_root, default)` — `:209-215`: `git ls-tree -r --name-only <default>
  -- scripts skills/software-factory`. That is a **recursive** blob inventory from the
  merged commit, so nested paths such as
  `skills/software-factory/references/control-plane.md` are already in `names`.
- The copy loop — `:318-334`: for each blob it computes
  `rel = name[len(prefix) + 1:]` (`:326`), `dst = os.path.join(dest_of[prefix], rel)`
  (`:327`), compares bytes with `open(dst, "rb").read() == blob` (`:328`), and when it
  differs records `changed.append(name)` and, on a real sync,
  `os.makedirs(os.path.dirname(dst), exist_ok=True)` + write (`:332-334`).
  **Nested copy and nested byte comparison already work.**
- `_tracked_paths(repo_root)` — `:244-257`: `git ls-files -- <prefix>` (recursive), so a
  nested tracked file not in `<default>` is reported `MISSING-IN-DEFAULT`.
- `_walk_paths(base)` — `:235-241`: `os.walk` over the **runtime destination**, used only
  to find runtime files that are not in the installed inventory.

Empirical confirmation (`python scripts/sync-runtime.py --check` from this worktree,
read-only, exit 0):

```
DRIFT scripts/factory-scan.py skills/software-factory/SKILL.md
IGNORED-RUNTIME scripts/__pycache__/factory-scan.cpython-314.pyc
IGNORED-RUNTIME scripts/factory-config.yaml
IGNORED-RUNTIME scripts/factory-scan.py.orig
IGNORED-RUNTIME scripts/whatsapp-bridge/...   (30 entries)
```

Only two blobs drift, and `references/control-plane.md` is absent from the report because
the runtime copy matches the merged blob — i.e. nested comparison is functioning. So the
triage's literal claim ("iterates `os.listdir(src)` and skips non-files") describes the
pre-#11 version (`1a84c85` replaced the working-tree listing with default-branch blobs).
The false-negative defect that still exists is narrower, and is on the runtime side.

## 2. The real defect: unfiltered runtime walk

`_walk_paths` (`:235-241`) walks every directory under the runtime destinations with no
pruning. Consequences at `sync()` `:300-312`:

- Junk byte-code caches show up as `IGNORED-RUNTIME` noise in `--check` (31 lines today).
- A `.py` or `.md` inside a junk directory passes `_runtime_only(path, default_dirs)`
  (`:260-267`) as **not** runtime-only whenever its directory happens to be one the default
  branch has — so `scripts/__pycache__/ghost.py`, or a stray `.md` under a copied
  subdirectory, becomes `STRAY-RUNTIME` and `sync()` raises at `:313-316`, refusing forever.
  That is the same failure mode #11 fixed for the *checkout* side (`git ls-files`), left open
  for the *runtime* side.
- `os.walk(base)` with the default `followlinks=False` never follows symlinked directories,
  but a **broken symlink appears in `files`**; the current code never touches its bytes, so
  it is only a naming hazard — it must be skipped explicitly, not read.

## 3. Design (small, ~10 lines, one helper)

In `scripts/sync-runtime.py`:

```python
JUNK_DIRS = {"__pycache__", ".git"}          # module constant, next to SOURCE_DIRS

def _walk_paths(base):
    """Regular files under base, forward-slash relative paths. Junk dirs (__pycache__,
    .git) are pruned and never reported; broken/non-regular links are skipped."""
    out = []
    for root, dirs, files in os.walk(base):
        dirs[:] = [d for d in dirs if d not in JUNK_DIRS]
        for f in files:
            full = os.path.join(root, f)
            if not os.path.isfile(full):
                continue
            out.append(os.path.relpath(full, base).replace("\\", "/"))
    return out
```

Notes on the exact shape:

- Pruning mutates `dirs[:]` so `os.walk` never descends into `__pycache__`/`.git`; that also
  removes the noise lines in `--check`.
- `os.path.isfile(full)` excludes broken symlinks, FIFOs and other non-regular entries.
- Relative names stay POSIX-separated (`replace("\\", "/")`) so the report is stable across
  platforms and matches the blob paths.
- `.git` inside a runtime dir is never installed and never reported; `skill_dir` is not a
  repo, but a hand-placed `.git` there must not leak into the report.
- No change to `_runtime_only` (`:260-267`): other skills' subdirectories
  (`scripts/whatsapp-bridge/`) remain informational `IGNORED-RUNTIME`, never a blocker. That
  is deliberate — they are real runtime content, unlike caches.

## 4. Report / path contract

Keep `changed`, `missing_in_default` and `stray_runtime` entries as **repo-relative blob
paths from the source prefix** (`skills/software-factory/references/control-plane.md`,
`scripts/sub/deep.py`), exactly as `sync()` produces them today (`changed.append(name)`,
`:330`) and as `--check` prints them (`main()` `:349-355`).

Do **not** switch to source-relative names (`references/control-plane.md`) as the triage
proposed: that would break the assertions already merged in `tests/test_sync_runtime.py:126`
(`DRIFT scripts/alpha.py scripts/beta.py skills/software-factory/SKILL.md`) and `:210-211`
(the progress note lists full repo-relative names + sha). Nested depth is already visible
in those paths; no renaming is needed.

## 5. What must stay unchanged

- `sync()` signature and return dict (`changed, missing_in_default, stray_runtime,
  ignored_runtime, sha, default, head, refused, local_ref`) — `:335-338`.
- Refusal order: off-default HEAD, local-only default, `MISSING-IN-DEFAULT` /
  `STRAY-RUNTIME` all raise **before** any copy (`:284-289`, `:313-316`), zero files, zero
  progress lines.
- Byte-for-byte comparison at every depth (`:328`); copy adds/overwrites only — **no
  deletion** of runtime-only files (`factory-config.yaml`, `whatsapp-bridge/`, `*.orig`)
  stays untouched.
- The progress line shape: `{"kind": "sync", "item": "runtime", "stage": "sync",
  "status": "ok", "note": "copied … from <sha>" | "unchanged from <sha>"}` (`:363-367`).
- stdlib-only (`json`, `os`, `subprocess`, `sys`, `datetime`); no new dependency.
- No gate, label, approval, scan, digest or ledger semantics. The digest stays byte-stable.
- `--check` never exits 1 for a non-default HEAD (`:358-359`, test `:134-141`).

## 6. Regression tests to add — `tests/test_sync_runtime.py`

Reuse the existing helpers unchanged: `_load` (`tests/test_sync_runtime.py:20-24`),
`git()` (`:37-42`), `make_repo()` (`:45-67`), `sync_env()` (`:70-73`), `run_sync()`
(`:76-79`), `dec()` (`:82-83`). Extend `make_repo()` with nested blobs so the fixture
mirrors the real repo depth:

- `skills/software-factory/references/control-plane.md`
- `scripts/sub/deep.py`

(`make_repo` is shared with `WorkerWorktreeTest`; adding blobs is additive and does not
change the top-level assertions except the `DRIFT`/note lists — those two assertions at
`:126` and `:210` must be updated to include the nested names.)

New `class NestedRuntimeWalkTest(unittest.TestCase)` with the same `setUp` shape
(`tempfile.mkdtemp(prefix="fsf-sync9-")`, fixture repo, `rt`/`skill` under a throwaway
`HERMES_HOME`):

1. `test_nested_blob_is_drift_before_any_copy` — runtime empty:
   `run_sync(repo, tmp, ["--check"])` exits 0 and stdout contains
   `DRIFT` followed by `skills/software-factory/references/control-plane.md` and
   `scripts/sub/deep.py`; `os.path.isfile(os.path.join(skill, "references",
   "control-plane.md"))` is `False` (check writes nothing).
2. `test_nested_copy_mirrors_path_and_bytes` — run sync, then assert the destination
   mirrors the relative path (`skill/references/control-plane.md`, `rt/sub/deep.py`) and
   the bytes equal the merged blobs (`git show origin/main:<path>`); a second
   `--check` prints exactly `DRIFT none`.
3. `test_junk_dirs_in_runtime_are_neither_copied_nor_reported` — create
   `rt/__pycache__/alpha.pyc`, `rt/__pycache__/ghost.py` and `rt/.git/HEAD`; sync exits 0;
   `--check` output contains no `__pycache__` and no `.git` line, and **no**
   `STRAY-RUNTIME` (the `ghost.py` must not block sync); `rt/alpha.py` still installed.
4. `test_non_files_are_skipped_not_read` — create a broken symlink in `rt` pointing at a
   missing target; `--check` exits 0 and reports nothing for it. Guard with
   `unittest.skipUnless` on symlink capability (Windows needs privileges) so the suite stays
   green on the host.
5. `test_progress_note_lists_repo_relative_names` — first sync's `kind=sync` note contains
   the nested names and the `origin/main` sha, and the second sync's note is
   `unchanged from <sha>`; `FACTORY_PROGRESS` from `sync_env()` keeps the real
   `logs/progress.jsonl` untouched.
6. Keep `test_runtime_only_files_are_ignored_not_blocking` (`:178-198`) passing — it already
   asserts `IGNORED-RUNTIME scripts/whatsapp-bridge/bridge.py`; that behaviour is unchanged.

Run: `python -m unittest discover -s tests` (must keep
`tests/test_worker_lifecycle.py`, `tests/test_liveness_probe.py`,
`tests/test_phase_precedence.py` green), then
`python scripts/sync-runtime.py --check` on the control plane after merge → `DRIFT none`.

## 7. Interaction with #10

#10 wants `sync-runtime.py` to install repo `config.yaml` at
`<runtime_scripts>/factory-config.yaml`. Repo-root `config.yaml` is **not** under either
`SOURCE_DIRS` prefix (`:26-29`), and `default_files()` restricts `ls-tree` to those two
prefixes (`:211-212`), so **#9's recursion does not cover it**. #10 must add an explicit
single-file copy (its own blob fetch + write, or a third entry in a copy list), not rely on
this walk. Conversely #9 must not install `config.yaml`: today the runtime's own
`scripts/factory-config.yaml` is reported `IGNORED-RUNTIME` and preserved, and the interim
runtime fix (the owners/gate_owner marker check) lives there — a recursive copy of repo
`config.yaml` from #9 would clobber it.

Both issues edit `sync-runtime.py`, but they touch different functions: #9 changes
`_walk_paths` (`:235-241`) plus a module constant at `:26-29`; #10 adds a copy step in
`sync()` (`:318-338`) and/or `main()`. Keep #9 minimal and confined to `_walk_paths` so the
two branches don't conflict in the same hunk; whichever merges first, run
`python scripts/sync-runtime.py` then `--check` afterwards (`sync-runtime.py` reads the
default branch, so the control-plane checkout must stay on `main`).

## 8. Scope summary for coding

Files: `scripts/sync-runtime.py` (one helper + one constant, ~10 lines),
`tests/test_sync_runtime.py` (nested fixture blobs, one new test class, two assertion
updates). Branch `factory-software-factory-9`, PR with `Closes #9`. No change to
`factory-scan.py`, no label/gate semantics, no deletion of runtime files.
