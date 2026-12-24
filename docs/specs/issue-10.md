# Spec — aethen22org/software-factory#10: runtime config discovery

Approved triage: `state/issue-10-triage.md` (bugfix, complexity medium, target repo
`aethen22org/software-factory`, gate owner applied `factory:approve-triage`).
Branch: `factory-software-factory-10`.

## 1. Defect, with the exact lines

Every factory script derives its repo root from its own location, and its discovery loop
accepts **any existing file** — it never validates that the parsed mapping is a factory config.

| module | derivation | acceptance |
|---|---|---|
| `scripts/factory-scan.py` | `_derived_repo_root()` `factory-scan.py:48-50` = `dirname(dirname(realpath(__file__)))` | `_find_config()` `factory-scan.py:106-123`; line 121 `if os.path.isfile(cand): return cand, parse_config(cand)` |
| `scripts/sync-runtime.py` | `_derived_repo_root()` `sync-runtime.py:41-43` | `resolve_locations()` `sync-runtime.py:99-144`; lines 115-117 accept on `isfile` alone |
| `scripts/factory-log.py` | `_derived_repo_root()` `factory-log.py:30-32` | `resolve_progress()` `factory-log.py:78-114`; lines 90-96 accept on `isfile` alone |
| `scripts/daily-review.py` | `_derived_repo_root()` `daily-review.py:25-27` | `resolve_progress()` `daily-review.py:73-109`; lines 85-91 accept on `isfile` alone |

A runtime copy under `$HERMES_HOME/scripts` therefore derives `$HERMES_HOME`, and Hermes' own
`$HERMES_HOME/config.yaml` exists and parses, so it wins the candidate list
(`factory-scan.py:115`). Consequences on a tick:

- `repo_list(cfg)` `factory-scan.py:319-336`: `cfg.get("owners") or {}` → `{}`; `owners.get("org")`
  is falsy at `factory-scan.py:328`, so the org block is skipped → digest `REPOS 2`, zero items
  (repo copy resolves `REPOS 5` from `config.yaml:2-4`).
- `approve_labels` / `approve_comments` / `working_labels` default empty (`factory-scan.py:655`,
  `678`, `681`): no gate signal can ever match.
- `_resolve_paths(cfg)` `factory-scan.py:76-103`: the absent `paths:` block means every key falls
  back to the derived root — `ledger` `98`, `progress` `99`, `state` `100`, `runs` `101` land in
  `$HERMES_HOME`, so `state/pending.json` and `logs/progress.jsonl` are outside the control plane
  and the daily review sees no ticks.
- `sync-runtime.py` resolves through the same bug, so its `repo_root` / `runtime_scripts` /
  `progress` (`sync-runtime.py:134-141`) can point at `$HERMES_HOME` too.

## 2. Shared acceptance rule

One predicate, used by all four modules:

```python
def is_factory_config(cfg) -> bool:
    """A parsed mapping is the factory control plane only if it declares owners or gate_owner."""
    return isinstance(cfg, dict) and ("owners" in cfg or "gate_owner" in cfg)
```

Discovery semantics:

- A candidate that exists but fails the predicate is **rejected and the search continues**.
- A candidate that exists but cannot be parsed (decode error, OSError) is rejected too and is
  recorded as `<path> (unreadable: <type>)`; discovery must not crash on a broken file.
- Nothing qualifies → raise `FileNotFoundError("factory config not found: " + "; ".join(tried))`,
  naming every path tried in order, including the marker. Rejected-but-present paths appear in
  that message with the reason, so a tick failure is diagnosable without reading the code.

Implementation: a new stdlib-only module `scripts/factory_config.py` holding
`script_dir()`, `derived_repo_root()`, `default_hermes_home()`, `parse_config()`,
`is_factory_config()`, `find_config()` and the constant `MARKER_NAME = "factory-config.yaml"`.
Each script does `sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))` then
`import factory_config` — hyphenated filenames (`factory-scan.py`) are not importable, and the
scripts directory contains this module in both the repo copy and the runtime copy.
`parse_config()` moves verbatim from `factory-scan.py:267-295` (the duplicated bodies at
`sync-runtime.py:69-96`, `factory-log.py:48-75`, `daily-review.py:43-70` become imports).
`_expand()` (`factory-scan.py:63-73`) moves likewise; the placeholder/dependency order is
unchanged.

## 3. Candidate order — identical in all four modules

1. `FACTORY_CONFIG` env — an explicit operator override. If it exists but fails the predicate,
   discovery **raises** naming that path rather than falling through: a hand-set override pointing
   at Hermes' config is an operator error, and silently ignoring it would re-create this defect.
2. `FACTORY_REPO/config.yaml` (`FACTORY_REPO` env).
3. `<script dir>/factory-config.yaml` — the new runtime marker (`MARKER_NAME` beside the scripts).
4. `<derived repo root>/config.yaml` = `dirname(dirname(realpath(__file__)))` — the repo copy case,
   unchanged behaviour for a script run from the checkout.

Duplicates are skipped as today (`factory-scan.py:118-120`), so an env override equal to the
derived path is tried once. The marker is inserted **after** env overrides and **before** the
derived root, so the checkout case never prefers a stray marker.

Env overrides keep the existing precedence inside `_resolve_paths()` (`factory-scan.py:87`) and
`pick()` (`sync-runtime.py:128-132`): `FACTORY_REPO`, `FACTORY_CONFIG`, `FACTORY_LEDGER`,
`FACTORY_PROGRESS`, `HERMES_HOME` still beat the config `paths:` block, which still beats the
derived default. Nothing in this spec removes an override.

## 4. sync-runtime.py: generate the marker

`SOURCE_DIRS` (`sync-runtime.py:26-29`) stays exactly `{scripts -> runtime_scripts,
skills/software-factory -> skill_dir}`. The marker is **not** a new `SOURCE_DIRS` entry, because
repo `config.yaml` is not under either prefix and `_dest_prefix()` (`sync-runtime.py:227-232`)
would return `None` for it.

Instead, one small step after the blob loop (`sync-runtime.py:319-334`), only on the write path:

- read the merged blob `git show <default>:config.yaml` through the existing `_git()`
  (`sync-runtime.py:147-156`, bytes, no decode);
- write it byte-for-byte to `os.path.join(paths["runtime_scripts"], MARKER_NAME)`;
- report it in the result dict as a separate key `marker` =
  `"copied" | "unchanged" | "drift" | "missing" | "failed: <msg>"`, so `changed` keeps its current
  meaning (blob paths under `SOURCE_DIRS`) and the note built at `sync-runtime.py:363-366` stays
  accurate; `drift` and `missing` appear **only** on the `--check` path (`sync-runtime.py:310`,
  `:323`, `:326`) and drive the `MARKER-DRIFT` / `MARKER-MISSING` reports in `main()` (`:356-360`);
- a marker write failure never aborts a sync that already installed scripts — it is reported and
  logged (`kind=sync`, note names it), because the tick has the repo-copy fallback.

Drift check (`--check`): compare the marker bytes against `<default>:config.yaml` and print
`MARKER-DRIFT` when they differ and `MARKER-MISSING` when the file is absent. It is a **report**,
not a refusal: `sync()`'s refusal rules (`sync-runtime.py:284-289`, `313-316`) are untouched.
The marker is excluded by name from `ignored_runtime` (`_runtime_only()`, `sync-runtime.py:260-267`
already treats a non-`.py`/`.md` runtime file as informational) so it never shows up as noise.

Refusal-before-write is preserved: every refusal (`head` off-default, no remote counterpart,
`missing_in_default`/`stray_runtime`) happens at `sync-runtime.py:285-316`, before the blob loop
and therefore before the marker copy — a refused sync still touches zero files.

## 5. Ownership split with issue #9

#9's parallel PR owns **recursion**: the walk that installs nested paths such as
`skills/software-factory/references/` (`default_files()` `sync-runtime.py:209-215`,
`_walk_paths()` `235-241`, `_runtime_only()` `260-267`). This PR owns **only** the acceptance
rule, the marker candidate, and the single generated runtime marker file. #10 changes no
`SOURCE_DIRS` entry and no listing/walk logic. Merge in either order: #9's recursive inventory
must keep ignoring `runtime_scripts/factory-config.yaml` (generated, not a repo blob), and #10's
marker step must stay outside #9's recursive copy loop. Expected overlap is limited to the result
dict and `main()` note text in `sync-runtime.py`; the conflict resolution keeps #9's walk and
#10's `marker` key.

## 6. state/logs follow the accepted config

Because `paths:` (`config.yaml:14-22`) is read from the accepted config, resolution lands on the
repo once discovery is correct: `ledger` → `{repo_root}/state/ledger.json` (`config.yaml:18`,
`factory-scan.py:98`), `progress` → `{repo_root}/logs/progress.jsonl` (`config.yaml:19`,
`factory-scan.py:99`), `state`/`runs` → `{repo_root}/state`, `{repo_root}/runs`
(`config.yaml:21-22`, `factory-scan.py:100-101`). `log_progress()` (`factory-scan.py:828-836`),
`factory-log.py:142-145` and `daily-review.py:128` then write the repo's files, no second path
key. `daily-report.json` stays derived from `dirname(progress)`.

No machine-specific absolute path is added to any source file; the only machine path in the
control plane remains `local_root` (`config.yaml:5`), which is the documented edit point for a new
host and never appears in the digest (`factory-scan.py:1351` prints sorted lines; the tick line's
paths stay on stderr via `ENV_PATHS_TRIED`, `factory-scan.py:37`, `799-801`).

## 7. Regression tests — `tests/test_config_discovery.py`

Reuse the existing fake-repo / fake-runtime fixture style in `tests/test_sync_runtime.py` and the
package wiring in `tests/__init__.py`; the coding stage reads that file and binds the exact helper
names rather than re-implementing fixtures. `tests/__init__.py` is the import path that lets these
tests load `scripts/*.py`.

Assertions:

1. **Runtime copy with a non-factory config.** Build a fake hermes home whose `config.yaml` carries
   only Hermes keys (`model:`, `config_version:` — no `owners:`, no `gate_owner:`), and a copy of
   `factory-scan.py` at `<fake_home>/scripts/factory-scan.py`, plus a repo copy whose `config.yaml`
   declares `owners:`. Run with `__file__` under the fake home. Assert scope resolves from the repo
   config: `owners` yields the personal + org repos, `REPOS` matches the repo-copy digest,
   `approve_labels` and `working_labels` non-empty, and `state/pending.json` +
   `logs/progress.jsonl` are written under the repo tmpdir, not the fake home.
2. **Genuinely missing config.** Fake home with no `config.yaml`, no marker, no env vars: the scan
   raises `FileNotFoundError` and the message names every candidate tried in order, including
   `<script dir>/factory-config.yaml`. Same assertion for `factory-log.py` and `daily-review.py`
   (`resolve_progress`) and `sync-runtime.py` (`resolve_locations`).
3. **Marker wins with no env vars.** Repo copy absent (script alone in `<dir>/`), marker beside the
   scripts pointing at a valid config: discovery succeeds via the marker and `CONFIG == <script
   dir>/factory-config.yaml`.
4. **Env precedence.** `FACTORY_CONFIG` pointing at the repo config wins over the marker;
   `FACTORY_CONFIG` pointing at a non-factory config raises naming that path (rule §3 item 1);
   `FACTORY_REPO` still resolves `{FACTORY_REPO}/config.yaml`.
5. **Sync marker.** After `sync()`, `<runtime_scripts>/factory-config.yaml` exists and byte-equals
   the merged `config.yaml` blob; `result["marker"] == "copied"` on first run, `"unchanged"` on a
   second run over an unchanged tree (zero files copied); `sync-runtime.py --check` on a synced
   tree prints neither `MARKER-DRIFT` nor `MARKER-MISSING` and lists no `STRAY-RUNTIME` entry for
   the marker.
6. **Digest stability.** The scan's stdout digest gains no path or timestamp lines: the byte-stable
   sorted digest is unchanged by discovery fixes (compare two runs over the same fixture).
7. **Broken config file.** A candidate that exists but is unreadable is rejected and reported in
   the raise message as `unreadable`, and discovery continues to the next candidate.

## 8. What stays unchanged

- Byte-stable sorted digest: `factory-scan.py:1351` (`sorted(lines + issue_lines + proj_lines)`),
  tick `digest_sha` `factory-scan.py:1432-1438`; resolved paths never enter the digest.
- Stdlib-only YAML subset parser (`parse_config`, `factory-scan.py:267-295`) — moved verbatim into
  `scripts/factory_config.py`, no `yaml` import, nested scalar maps, comments ignored.
- Label and gate semantics: `phase_from_labels` (`348-384`, precedence incl. `ready-to-merge`
  outranking stage labels), `issue_events_actor_label` (`387-401`, paginated actor check),
  `gate_comment` (`420-467`, first non-empty line, bot marker), `merge_gate` (`1123-1183`),
  `BOT_MARKER` (`149`). `config.yaml` keys — `owners`, `gate_owner`, `approve_labels`,
  `approve_comments`, `working_labels`, `projects`, `accept_phrase` — are unchanged.
- Windows liveness rule: `probe_pid()` (`470-573`) untouched — `OpenProcess` +
  `WaitForSingleObject`, never `os.kill(pid, 0)` on Windows; any probe failure is
  `PROBE_UNKNOWN`, treated as alive, bounded by `stale_working_minutes` (`752`).
- Merge orchestration, worktree isolation (`904-951`), attempt accounting (`954-968`).

## 9. Migration note

An interim runtime override exists right now: the acceptance rule was hand-applied to the runtime
scripts plus a hand-copied `$HERMES_HOME/scripts/factory-config.yaml`. Any `sync-runtime.py` run
from the merged default branch **reverts the hand-patched scripts**, because `sync()` copies
`scripts/*` blobs over the runtime (`sync-runtime.py:319-334`) — until this PR merges, the tick
keeps running the wrong scope.

After merge: the marker becomes **generated by `sync-runtime.py`** (§4) rather than hand-copied,
and `--check` verifies its bytes against the merged blob. The hand-copied marker survives the sync
(byte-identical content; sync never deletes runtime files), so no manual cleanup is needed; edit
the repo `config.yaml` only, never the marker. Until merge, keep re-applying the runtime override
and confirm the tick reports `REPOS 5`.

## 10. Files touched

`scripts/factory_config.py` (new shared discovery helper), `scripts/factory-scan.py`,
`scripts/sync-runtime.py`, `scripts/factory-log.py`, `scripts/daily-review.py`,
`tests/test_config_discovery.py`, `docs/HOWTO.md` (override env vars stay the way to point the
factory at another host; the marker is generated, never hand-edited).

<!-- factory-bot -->
