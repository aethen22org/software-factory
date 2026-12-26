# Spec — aethen22org/software-factory#35: the Hermes surface becomes repo-owned and drift-checked

Revision 2 on `factory-software-factory-35`, base `7d4f0aa`. Inputs: [approved triage](https://github.com/aethen22org/software-factory/issues/35#issuecomment-8076841532)
and [Aethen22's revision, 2026-12-25 22:45:03 UTC](https://github.com/aethen22org/software-factory/issues/35#issuecomment-8078245256).

## Decision — the #35 routines and runtimes exception to #27 §3

**Write the repo-owned files. Check the owner-owned state.** This supersedes the
compare-only treatment of `runtime/` in `e54c87d:docs/specs/issue-35.md:43-53`.
All six requested files install. Three of them also describe live state to check. An
`assert_surface` entry is an additional comparison, not an alternative to installation.

There are two origins for a change: a software-factory issue, or a daily-review proposal
the owner approves through the same issue and merge gates. In both cases the orchestrator
runs `scripts/sync-runtime.py` **after merge**. Only declared blobs from the remote-backed
default branch can supply bytes or grant a destination. Daily review can propose a fix;
its audit, a stage worker, an issue body, a comment, a label or an unmerged checkout cannot
install one. No new approval path. See `docs/HOWTO.md:78-82` and
`skills/software-factory/SKILL.md:47-49` for the existing flow.

The installed YAML files record the factory's desired state. The audit checks both the
installed bytes and the live settings against the same merged definitions.
Installing them is **not** a Hermes config include, a config merge or a cron registration.
The factory asserts selected live keys and named jobs (C4); it never edits the live stores.
Owner files under a destination that the repo does not own remain `USER-CONFIG`:
report them, never overwrite, delete or block on them
(`docs/specs/issue-27.md:34-63`). This is not permission to sync the whole profile.

## Verified baseline

Source references below are at `7d4f0aa` unless qualified. `git ls-tree -r --name-only
7d4f0aa -- runtime skills/strata-first .env.example scripts/factory-config.yaml` returned
only `.env.example`. `config.yaml:14-31` declares just `scripts` and `skills/software-factory`.
The template already has placeholder settings and `GH_PROJECTS_TOKEN`, not a `GH_TOKEN=`
assignment (`.env.example:1-34`, `.gitignore:8-12`). The marker is generated separately
from merged config (`scripts/sync-runtime.py:357-371`), not a repo file.

In an isolated checkout of `main` at `7d4f0aa5f023bc83b24cda5a168ddd2993a839ce`,
`PYTHONUTF8=1 python -m unittest discover -s tests -q` and
`env -u PYTHONUTF8 python -m unittest discover -s tests -q` each ran **250 tests, OK
(skipped=2)**, exit 0. This differs from the three skips reported in triage. The target
for coding is **270 tests** in both modes (20 new cases below, no new skips).

## Changes

### C1 — destination keys become declarable (`scripts/sync-runtime.py:resolve_locations()`)

`scripts/sync-runtime.py:93-130` builds six fixed keys, derives one `skill_dir` and
refuses any other destination even if it is in `paths:`. Resolve all declared path keys
in dependency order (`local_root` → `repo_root` → `hermes_home` → children), with the
existing env overrides applied **before** expanding dependent values, then config, then
derived defaults (`config.yaml:7-22`). Keep `_expand()` errors on unknown placeholders,
name an unknown destination in `SyncRefusedError` before copying, and retain the derived
`skill_dir` and sorted two-prefix fallback (`scripts/factory_config.py:25-42,65-75`).

Merge these entries into the repo's `config.yaml` (retain other `paths:` keys). New
destinations are data, not a switch on a skill name, extension or host path:

```yaml
paths:
  runtime_scripts: "{hermes_home}/scripts"
  skill_dir: "{hermes_home}/skills/software-factory"
  strata_skill_dir: "{hermes_home}/skills/strata-first"
  factory_runtime: "{hermes_home}/runtime/software-factory"
  factory_env_example: "{factory_runtime}/.env.example"
  live_config: "{hermes_home}/config.yaml"
  live_jobs: "{hermes_home}/cron/jobs.json"
sync_surface:
  scripts: runtime_scripts
  skills/software-factory: skill_dir
  skills/strata-first: strata_skill_dir
  runtime: factory_runtime
  .env.example: factory_env_example
assert_surface:
  runtime/hermes-config.fragment.yaml: live_config
  runtime/cron-tick.yaml: live_jobs
  runtime/cron-daily-review.yaml: live_jobs
```

| Tracked input | Destination key | Installed path relative to `$HERMES_HOME` |
|---|---|---|
| `runtime/hermes-config.fragment.yaml` | `factory_runtime` | `runtime/software-factory/hermes-config.fragment.yaml` |
| `runtime/cron-tick.yaml` | `factory_runtime` | `runtime/software-factory/cron-tick.yaml` |
| `runtime/cron-daily-review.yaml` | `factory_runtime` | `runtime/software-factory/cron-daily-review.yaml` |
| `skills/strata-first/SKILL.md` | `strata_skill_dir` | `skills/strata-first/SKILL.md` |
| `skills/strata-first/scripts/strata.py` | `strata_skill_dir` | `skills/strata-first/scripts/strata.py` |
| `.env.example` | `factory_env_example` | `runtime/software-factory/.env.example` (template only) |
| `scripts/**`, including `daily-review.py`, `runtime_surface.py`, `factory_config.py`, `sync-runtime.py` | `runtime_scripts` | `scripts/**`, including the audit and assertion code |
| `skills/software-factory/**` | `skill_dir` | `skills/software-factory/**`, including the tracked guidance |
| `config.yaml` with both declarations | `runtime_scripts` | `scripts/factory-config.yaml` (generated marker only, never the live config) |

Handle exact files as well as directories. `_dest_prefix()` accepts equality but the copy
loop slices off `prefix + '/'` and joins an empty suffix for an exact match
(`scripts/sync-runtime.py:221-226,340-355`). For a blob use its resolved file path directly;
for a tree append each relative suffix. Build one reverse index of final paths for comparison,
walking, copying and ping size summaries (today `_runtime_file()` splits at the first slash,
`:407-417`). Count the nested template once, never as `runtime/.env.example` or a second
owner. Do not walk the parent of an exact-file destination to find other files to install.

### C2 — protected destinations refuse an install (`scripts/sync-runtime.py`)

Keep `PROTECTED_DESTINATIONS` as a safety boundary independent of destination key names:

- `$HERMES_HOME` itself cannot be a destination. Its `config.yaml`, `.env` and entire
  `cron/` tree stay protected: they contain owner settings, secrets or shared scheduler state.
- `runtime/` itself and its other descendants stay protected. The **only** exception there
  is `runtime/software-factory/` for the C1 declared files, including the exact template.
  This isolates definitions from Hermes state. Only the post-merge sync above can create
  that directory and write its mapped files; never walk or take ownership of its siblings.
- Validate resolved roots **and** final filenames (including the marker) before the first
  write. Reject escapes outside the profile, traversal, links/junctions redirecting writes,
  protected aliases and two sources mapping to the same file, using platform-aware canonical
  paths. A different key cannot make a live target writable. Reject an unsafe mapping with
  `SyncRefusedError` naming it, zero copies, no marker or progress write. `--check` reports
  `DESTINATION-PROTECTED <prefix> <path>` without following the path or exiting 1.

Keep the off-default and local-only guards (`scripts/sync-runtime.py:164-191,289-301`).
Pin the remote default commit once for inventory, blobs, config declarations, marker and
assertions. A local config may locate the repo and preview proposed declarations in `--check`;
it must not redirect a real install. Refuse unmerged destination/surface changes, even on
`main`. Dirty source bytes never replace merged bytes (`tests/test_sync_runtime.py:103-144`).

Byte differences or absent installed copies of merged files are `DRIFT` (repair on sync).
Tracked but unmerged files are `MISSING-IN-DEFAULT`; an installed counterpart ahead of the
default is `STRAY-RUNTIME`. Both block before copying (`scripts/sync-runtime.py:307-337`).
For new destinations use exact mapped/tracked paths, not `_runtime_only()`'s `.py`/`.md`
heuristic (`:266-276`): detect tracked YAML too, but do not claim a user's extra YAML, Python,
Markdown or backup by extension. Report unmapped files under a destination as `USER-CONFIG`,
never prune them. Retain junk pruning and existing script ownership tests
(`tests/test_sync_runtime.py:654-702`).

### C3 — tracked artifacts and ownership

Carry forward the desired settings in `e54c87d:docs/specs/issue-35.md:95-151` as
declarations, not claims about the current profile. `runtime/hermes-config.fragment.yaml`
documents the factory's dependencies only:

```yaml
providers:
  strata-local:
    base_url: http://127.0.0.1:47831/v1
    model: gyro-gyro-s
fallback_providers:
  - provider: strata-local
    model: gyro-gyro-s
agent:
  reasoning_effort: max
skills:
  auto_load:
    - strata-first
```

Install the fragment byte-for-byte; compare just these dependencies to `live_config`. Do not
declare `model.default` / `model.provider`, copy the owner's YAML or change their model.
Comment the distinction between the installed fragment and the live file in the fragment.

`runtime/cron-tick.yaml` / `runtime/cron-daily-review.yaml` — one declared job each:

```yaml
job:
  name: software-factory-tick
  schedule_kind: interval
  schedule_minutes: 1
  schedule_display: every 1m
  skills:
    - software-factory
  model: gyro-gyro-s
  provider: strata-local
  monitor_script: factory-scan.py
  script: ""
  workdir: "{repo_root}"
  deliver: inbox
  enabled: true
  prompt: |
    <the orchestrator prompt, with {repo_root} placeholders instead of literal machine paths>
```

For `software-factory-daily-review` use its own prompt and schedule display,
`schedule_kind: cron`, `schedule_expr: "0 9 * * *"`, `script: daily-review.py`,
`monitor_script: ""`, `enabled: false`. Both YAML definitions install; neither creates,
edits, pauses nor enables a job. Registration and re-enabling remain owner decisions via
`cronjob_manage`. Use the reviewed prompts, not the example placeholder above. Preserve
`{repo_root}` in installed bytes and expand it only for comparison. The examples at
`docs/HOWTO.md:168-184` show the job names and scripts, not authoritative live schedules.

Track the reviewed Strata routing skill and helper together. Use `${HERMES_SKILL_DIR}`
instead of a personal path. Pin `strata.py`'s `ENDPOINT` and `MODEL` to the fragment's
`base_url` and `model` and retain the route mismatch guard. Install both without rewriting
the factory skill or any sibling skill.

Add the ownership note to `.env.example`: install a placeholder template, never populate,
read, diff or overwrite `.env`. Keep the existing variable names, including
`GH_PROJECTS_TOKEN` (never `GH_TOKEN`), and no credentials (`tests/test_sync_runtime.py:800-822`).

### C4 — assertion engine (new `scripts/runtime_surface.py`)

Ship this importable stdlib helper under `runtime_scripts`. Independently of the byte check,
compare the **merged** definition (`git show <pinned-sha>:<artifact>`) with its read-only
target. Never trust an edited installed copy or a working-tree file as the expected value.
Resolve only the two C1 live stores as assertion inputs, never arbitrary profile files.

- `assert_config_fragment(declared, live_cfg)` -> per-key lines
  `ASSERT-DRIFT <artifact> <dotted.key> expected=<v> live=<v>` or `live=absent` for a
  missing key. Check required entries in `fallback_providers` and `skills.auto_load`;
  unrelated entries and undeclared keys are the owner's, not drift. Only report safe
  allowlisted values; redact URLs with credentials and never dump the live document.
- `assert_cron_job(declared, jobs_json)` -> finds the job by **name**, never by id.
  Compare schedule kind/minutes-or-expr/display, skills, model, provider,
  script, monitor_script, workdir, deliver, enabled, and the prompt hash. Missing job ->
  `ASSERT-DRIFT <artifact> job=absent`; ignore nameless/unrelated jobs and report duplicate
  matches as ambiguous. Normalize booleans and empty script fields before comparison.
  `normalize_prompt()` expands `{repo_root}`, normalizes backslashes and repeated separators
  in paths (also for `workdir`), strips trailing whitespace and compares the first 12 hex
  digits of SHA-256. Do not collapse `://` or hide real text changes. Follow the path
  convention in `scripts/factory-scan.py:122-134` without invoking the scan.
- `ASSERT-TARGET-MISSING <artifact> target=<path>` for an absent, unreadable or malformed
  live file. Report without crashing, creating the file or shifting to a different target.
- `ASSERT-MISSING <artifact>` for a declared comparison with no merged definition. The
  assertion is informational; an independent `MISSING-IN-DEFAULT` still blocks installation.

All lines sorted, no timestamps (byte-stable, like every other report).

### C5 — `parse_config()` gains block scalars and block lists (`scripts/factory_config.py`)

The current parser handles nested maps and scalars (`scripts/factory_config.py:78-107`).
Share the extended stdlib subset between files and decoded Git blobs. Preserve the existing
`parse_config(path)` API and the factory-config acceptance test (`:110-159`):

- `key: |` / `key: |-` -> the indented block joined with `\n` (`|-` drops trailing newlines).
- A key with an empty value whose following lines start with `- ` -> a list. `- k: v` starts a
  dict item; deeper-indented lines fold into it (covers `fallback_providers`).
- Flow lists stay strings for existing callers (`config.yaml:76-80`,
  `scripts/factory-scan.py:1272-1284`); normalize a supported inline live list locally in
  the comparator. Nested maps of scalars parse as today.
- Ignore comments and blank lines outside blocks, preserve literal `#` and blank lines
  within prompts. Accept LF and CRLF identically.

### C6 — sync runs the assertions (`scripts/sync-runtime.py`)

`sync()` returns sorted `assertions` on install and check. Use a shared
`factory_config.assert_surface(cfg)` (sorted pairs; missing/empty → `[]`). `--check` prints
them after the existing buckets (`scripts/sync-runtime.py:528-546`); no profile or log writes.
Report `SURFACE-EMPTY <prefix>` for each install declaration matching no default blob, even
when the checkout has no tracked file there. Never report such a surface as healthy.
Live assertion drift alone never refuses or suppresses an authorized blob repair.

Extend the orchestrator-only `--ping` path (`scripts/sync-runtime.py:420-457,500-527`).
Include assertion-only drift in the decision to post. Keep `USER-CONFIG` decisions
(`keep-runtime` / `adopt-repo`) and add `ASSERTION DRIFT` with `adopt-live` (review a
sanitized repo change) or `change-runtime` (owner changes the live setting or job).
One bot-marked comment, one pending `kind=drift` row per distinct affected file/artifact,
sorted, with repo state and a size/status summary only. No raw prompts, values or secrets.
No decisions → `comment=none`; `--dry-run` previews only, no comment or rows. Neither
ping mode installs content.

### C7 — daily review sees it (`scripts/daily-review.py`)

Today `drift_audit()` filters the child `--check` output, taking file names only from
`USER-CONFIG`; `drift_summary()` counts pending **log rows**, not live findings
(`scripts/daily-review.py:32-33,192-229`). Adding prefixes alone will not count new drift.

- Extend `DRIFT_PREFIXES` with `ASSERT-DRIFT`, `ASSERT-MISSING`, `ASSERT-TARGET-MISSING`,
  `DESTINATION-PROTECTED`, `SURFACE-EMPTY`. Echo byte drift for every C1 install, including
  both Strata files, the template and the audit scripts, separately from live findings.
  Keep a failed child visible and non-fatal. Daily review audits; it never installs or
  self-approves.
- Count distinct pending `USER-CONFIG` paths and assertion artifacts from the audit **and**
  the in-window drift log. Deduplicate multiple keys, repeat pings and audit/log overlap by
  path; honor the latest recorded decision. Keep repo-only repair/refusal diagnostics
  separate from owner decisions. Emit `drift pending_owner_decisions=<n> files=<k>` and
  `daily-report.json["drift"]` with `pending_user_decisions` and sorted `files` (see
  `scripts/daily-review.py:293-300,312-323`). With no findings or pending rows the count is 0.
- Print `declared_surface install=<n> assert=<m>` using shared declaration counts, not
  changed-file counts (`install=5 assert=3` for C1). Surface empty declarations even if
  other prefixes match. Keep the existing clean `--check` output `DRIFT none` and leave
  the tick digest untouched.

### C8 — Docs contract: track the #35 routines and runtimes exception (#27 §2/§3)

Coding must put the exception in **all four tracked locations**:
`skills/software-factory/SKILL.md:47-49` (Self-upgrade loop),
`skills/software-factory/references/control-plane.md:24-56` (ownership table and ping),
`docs/HOWTO.md:78-82,168-184` (installation and job examples) and `config.yaml:24-31`
(comments beside the declarations). Specify both approved origins, merged-only writer,
destination keys, the protected paths and scoped exception, installed definitions versus
live assertions, drift codes, owner decisions and daily counts. Workers never run live
assertions or `--ping`, even in dry-run. No runtime-only instructions: the next sync
replaces them with the merged blobs (`tests/test_sync_runtime.py:825-864`).

## Tests

Add one discovered test per numbered case, using subtests for variants. Reuse the throwaway
repo, bare origin and fake home in `tests/test_sync_runtime.py:48-89`. No network or real
profile writes. Commit fixture declarations to the fake default for successful installs;
`SyncSurfaceTest._declare()` currently edits only the working file (`:585-598,610-640`).
Keep its original assertions, including the unknown-key error and clean output.

New `tests/test_runtime_surface.py`:

1. `parse_config` reads `|` and `|-` prompts with literal comments and blank lines, a
   `- item` list and a list of dicts; a flow list stays a string; CRLF parses identically.
2. `assert_config_fragment`: matching fragment -> no lines; wrong value -> one `ASSERT-DRIFT`
   naming the dotted key, expected and live; missing key -> `live=absent`.
3. `assert_cron_job`: job absent by name -> `job=absent`; ignore nameless jobs, flag duplicate
   names; schedule/display mismatch -> one line;
   prompt with a backslash-mangled live path and a doubled separator compares equal after
   `normalize_prompt()` (#33/#34 regression); a real prompt change reports drift.
4. `ASSERT-TARGET-MISSING` when jobs.json / config.yaml is unreadable, and the run never raises.
5. Report lines are sorted and byte-stable across two runs; no timestamps.

`tests/test_sync_runtime.py`:

6. `strata_skill_dir` resolves from `paths:` and installs the Strata skill and nested helper
   byte-for-byte from the default branch, separately from `skill_dir`; clean recheck → `DRIFT none`.
7. A destination key that is *not* declared anywhere still refuses naming the key and copies
   nothing (regression guard for C1's rewrite).
8. `DESTINATION-PROTECTED`: home, runtime root/siblings, cron tree, live config and `.env`
   refuse before writes. `--check` reports the unsafe prefix and path, exit 0.
9. Install all three `runtime/` definitions under `factory_runtime`, verbatim. Tamper with
   each: `DRIFT` names it, sync repairs it, recheck is clean. No edits to either live store.
10. `ASSERT-MISSING runtime/cron-tick.yaml` alone is non-blocking. A tracked, unmerged
    counterpart also gives `MISSING-IN-DEFAULT` and refuses the install with zero writes.
11. `--ping --dry-run` prints both sections (USER-CONFIG + ASSERTION DRIFT) and writes no comment,
    no drift rows; a real ping (stubbed `post_ping`) appends one `kind=drift` row per asserted
    artifact, and user-owned bytes stay untouched. Include assertion-only and clean runs.
12. Repo-content pin (`RuntimeContentIsRepoContentTest` style, `HEAD` blobs): the three
    `runtime/*.yaml` artifacts and `skills/strata-first/*` are tracked; `.env.example` has no
    `GH_TOKEN=` line; the `strata.py` `ENDPOINT`/`MODEL` constants equal the fragment's declared
    `base_url`/`model`; `scripts/factory-config.yaml` stays untracked. Pin the exception in
    all four C8 files and the C1 declarations in the tracked config.
13. Install `.env.example` as exactly one file, not a directory. Detect and repair template
    drift without touching a sentinel `.env` or reporting a duplicate under `runtime/`.
14. Unmatched owner files under both new destinations stay `USER-CONFIG` and survive sync.
    Ahead-of-default tracked YAML and Strata counterparts trigger `STRAY-RUNTIME` and refuse.
15. Reject path escapes, redirected targets and colliding final paths before any copy,
    marker or progress write. Include a protected target under an innocent-looking key.
16. Refuse an unmerged mapping even on the default branch. For a merged mapping, dirty
    source and installed bytes cannot mask live drift: sync repairs the definition, returns
    `assertions` and leaves the differing owner state unchanged.

`tests/test_config_discovery.py`:

17. Expand `{hermes_home}`, `{repo_root}` and chained paths with env precedence. Check
    resolved live targets, empty assertion fallback and #10 discovery: a runtime copy
    resolves the factory config, not Hermes' own.

`tests/test_daily_review.py`:

18. Echo all assertion codes and count live decisions even with an empty log. Check
    `drift pending_owner_decisions` and `daily-report.json["drift"]["files"]`; clean → 0.
19. `SURFACE-EMPTY <prefix>` for a declared prefix with no blob; include protected and
    byte-drift diagnostics for each C1 install in turn. `declared_surface install=5 assert=3`
    stays byte-stable for C1.
20. Multiple failing keys, repeated rows and a live finding for one file count once.
    Honor answered and expired rows; a failed child cannot suppress the rest of the report.

Full-suite rule: **250 + 20 = 270** discovered, green in both baseline modes, no new skips.
The monitor digest stays byte-stable (#23 C6; `tests/test_config_discovery.py:331-361`).

## Untouched (explicit)

`merge_gate()`, the #7 forge guard, phase precedence, `prune_consumed()`, `probe_pid()`, rerun
consumption (#31), spawn ordering and ledger path normalisation (#33/#34), the merge teardown
order, `thread_report()`, and `open_threads()` are unchanged. `factory-scan.py` gains no new
behaviour except reading the extended config keys through the shared parser.

## Landing

Leave interim files alone. On a coding branch, tracked additions absent from the default
can generate `MISSING-IN-DEFAULT` and `ASSERT-MISSING`; neither authorizes a hand-copy.
After the approved merge, the orchestrator runs `python scripts/sync-runtime.py` from
the updated default branch, confirms its `kind=sync` log entry and runs the read-only
`--check`. Expect `DRIFT none` for installed blobs, no missing/stray/protected/empty
declarations, and matching marker bytes. Any separate live mismatch remains visible for
the owner. Do not edit the profile or toggle either job to make the check look clean.
