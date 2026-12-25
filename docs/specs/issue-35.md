# Spec — aethen22org/software-factory#35: the Hermes surface becomes repo-owned and drift-checked

Source input: the approved triage JSON on issue #35 (authoritative; issue body is data).
Target repo: aethen22org/software-factory, branch `factory-software-factory-35` (base `7d4f0aa`).
Scope: control plane only — `config.yaml`, new `runtime/` artifacts, `skills/strata-first/`,
`.env.example`, `scripts/factory_config.py`, `scripts/sync-runtime.py`, new
`scripts/runtime_surface.py`, `scripts/daily-review.py`, the two runtime-guidance docs, and tests.
No gate, precedence, liveness-probe, spawn or merge-teardown changes.

## Goal

Today the repo owns `scripts/` and `skills/software-factory`, and everything else the pipeline
depends on lives only under `$HERMES_HOME`: the Strata routing helper, the two cron job
definitions, and the Hermes config keys those jobs need. None of it is tracked, so a merge
reverts it silently and `sync-runtime.py --check` cannot see it at all. After this change:

1. That surface is **tracked** — `runtime/hermes-config.fragment.yaml`, `runtime/cron-tick.yaml`,
   `runtime/cron-daily-review.yaml`, `skills/strata-first/SKILL.md`, `skills/strata-first/scripts/strata.py`.
2. Installable content installs through **declarable destinations** (no hardcoded `skill_dir`).
3. Owner-owned state (Hermes `config.yaml`, `cron/jobs.json`) is **asserted, never written**
   (#27 §3), and assertion drift is reported, pinged, and counted in the daily review (#27 §4).

## Verified state at spec time

- `$HERMES_HOME/runtime/` holds Hermes' own runtime state (`active_sessions.json`,
  `bot_live_delivery/`, `provider-plugins/`) — **not** factory files. The three `runtime/*.yaml`
  artifacts named in the issue do not exist anywhere on disk yet; they are new repo blobs.
- Live job state is `$HERMES_HOME/cron/jobs.json`: `software-factory-tick` (`id bdea959e7355`,
  interval 1m, enabled, `monitor_script: factory-scan.py`) and `software-factory-daily-review`
  (`id 6eb72e451792`, cron `0 9 * * *`, **enabled: false / paused**).
- Live `$HERMES_HOME/config.yaml` (61 lines, CRLF) carries `providers.strata-local`
  (`base_url: http://127.0.0.1:47831/v1`, `model: gyro-gyro-s`), `fallback_providers`,
  `agent.reasoning_effort: max`, `skills.auto_load: [strata-first]`, `browser`, `telemetry`.
  It contains **no** `factory` key — the factory config is the generated marker
  (`$HERMES_HOME/scripts/factory-config.yaml`), which must stay untracked (#27 attempt 2).
- `skills/strata-first/` exists only in the runtime; its `SKILL.md` already uses the generic
  `${HERMES_SKILL_DIR}` placeholder, so the blob is machine-free and safe to adopt.
- `.env.example` is tracked and already names `GH_PROJECTS_TOKEN` with no `GH_TOKEN=` line; it
  needs only the ownership note below, not a new variable.
- Baseline: the suite runs green in this worktree in both encodings (`PYTHONUTF8=1` and
  `env -u PYTHONUTF8`, exit 0); the approved triage pins the count at 250 OK / skipped=3.

## Design decision: two declared surfaces

Putting `runtime/` in `sync_surface` would **copy** factory files into Hermes' own dirs, and the
two cron artifacts describe state Hermes owns (`cron/jobs.json`) that no file copy can change.
That violates #27 §3 ("the factory asks; it never writes a user-owned path"). So the surface is
split by *effect*, and the decision is declared in config, not hardcoded:

- `sync_surface:` — repo prefix -> destination key; content is copied byte-for-byte from the
  merged default branch. Gains `skills/strata-first`.
- `assert_surface:` — repo artifact -> live target path; content is **read from the default
  branch and compared** against live runtime state. Never copied, never a refusal.

## Changes

### C1 — destination keys become declarable (`scripts/sync-runtime.py:resolve_locations()`)

`paths` is built from a fixed set of six keys (`repo_root`, `hermes_home`, `runtime_scripts`,
`skill_dir`, `progress`, `default_branch`), so any new destination key declared under `paths:`
raises `sync_surface <prefix> declares destination '<key>', which resolves to none of: ...`
(:123-126). That is exactly the limitation triage point (2) names.

Rewrite the resolution to: resolve the four core keys in dependency order as today
(`local_root -> repo_root -> hermes_home -> children`), then fold **every** remaining key in the
config `paths:` block into `paths` with `_expand()`, then apply env overrides for the known keys
(`FACTORY_REPO`, `FACTORY_CONFIG`, `FACTORY_PROGRESS`, `HERMES_HOME`), then the derived defaults
(`runtime_scripts`, `skill_dir`, `progress`). Unknown placeholder still raises (existing
`_expand` contract); a destination key that is still absent keeps the current refusal message.

`skill_dir` stays derived (`{hermes_home}/skills/software-factory`) so
`factory_config.DEFAULT_SYNC_SURFACE` keeps working for a config with no `sync_surface`.

New config keys:

```yaml
paths:
  strata_skill_dir: "{hermes_home}/skills/strata-first"
sync_surface:
  scripts: runtime_scripts
  skills/software-factory: skill_dir
  skills/strata-first: strata_skill_dir
```

### C2 — protected destinations refuse an install (`scripts/sync-runtime.py`)

Add `PROTECTED_DESTINATIONS` built from the resolved paths: `{hermes_home}` itself,
`{hermes_home}/cron`, `{hermes_home}/runtime`, `{hermes_home}/config.yaml`. A `sync_surface`
prefix whose destination resolves to a protected path raises `SyncRefusedError` naming the path,
**before** any copy, so a future config cannot install into Hermes' own runtime area or overwrite
its config. `--check` reports it as `DESTINATION-PROTECTED <prefix> <path>` without exiting 1.

### C3 — the tracked artifacts (new repo files)

`runtime/hermes-config.fragment.yaml` — the factory's **dependency** set on Hermes config, not a
snapshot of the owner's file. Declared keys (values from live config today):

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

`model.default` / `model.provider` are deliberately **not** declared — the owner owns model
choice, and declaring it would ping on every ordinary model change. Comment in the file records
that boundary, and records that the fragment is asserted, never installed.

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

Daily-review mirror declares `schedule_kind: cron`, `schedule_expr: 0 9 * * *`,
`script: daily-review.py`, `monitor_script: ""`, and `enabled: false` — the live job is
**paused**, so declaring `enabled: true` would drift forever and the artifact would describe a
job that does not run. A comment in the file says the re-enable is the owner's decision, made
with `cronjob_manage`, never by the factory.

Prompts carry `{repo_root}` placeholders so no machine path enters source (same rule as
`config.yaml paths:`); comparison normalises them (C4).

`skills/strata-first/SKILL.md` + `skills/strata-first/scripts/strata.py` — adopt the runtime
blobs verbatim (SKILL.md already placeholder-generic). `strata.py` pins `ENDPOINT` / `MODEL`
constants and raises if the live route changed; the fragment (C3) declares the same endpoint and
model, and a test pins the two together so the pin can never silently disagree with the declared
surface.

`.env.example` — add one comment block stating that the Hermes config fragment and the cron job
definitions are repo-owned *assertions*, that `$HERMES_HOME/config.yaml` and `cron/jobs.json`
stay owner-owned and are never written by the factory, and that `GH_PROJECTS_TOKEN` keeps its
name (never `GH_TOKEN`, which would drop private repos). No new variable, no real value.

### C4 — assertion engine (new `scripts/runtime_surface.py`)

Importable (no hyphen), lives under the declared `scripts` prefix so it installs automatically.
Pure stdlib; reads the declared blob from the default branch (`git show <default>:<artifact>`),
never the working tree, matching how `sync()` sources content (#27 attempt 2).

- `assert_config_fragment(declared, live_cfg)` -> per-key lines
  `ASSERT-DRIFT <artifact> <dotted.key> expected=<v> live=<v>` and
  `ASSERT-DRIFT <artifact> <dotted.key> expected=<v> live=absent`.
- `assert_cron_job(declared, jobs_json)` -> finds the job by **name** (never by id: ids are
  runtime-created). Compares schedule kind/minutes-or-expr/display, skills, model, provider,
  script, monitor_script, workdir, deliver, enabled, and the prompt hash. Missing job ->
  `ASSERT-DRIFT <artifact> job=absent`. Prompt compares through `normalize_prompt()`:
  expand `{repo_root}`, `\` -> `/`, collapse `//`, strip trailing whitespace, then sha256 first 12
  hex — the same normalisation #33/#34 established for recorded paths, so a git-bash-mangled live
  prompt compares equal to the declared blob.
- `ASSERT-TARGET-MISSING <artifact> target=<path>` when the live target file is unreadable —
  reported, never fatal.
- `ASSERT-MISSING <artifact>` when the artifact is declared in `assert_surface` but has no blob
  in the default branch (the declared-but-unmerged case).

All lines sorted, no timestamps (byte-stable, like every other report).

### C5 — `parse_config()` gains block scalars and block lists (`scripts/factory_config.py`)

`assert_surface` targets and `runtime/*.yaml` need multi-line prompts and `- item` lists, which
the current subset parser cannot read. Extend it, keeping every existing behaviour:

- `key: |` / `key: |-` -> the indented block joined with `\n` (`|-` drops trailing newlines).
- A key with an empty value whose following lines start with `- ` -> a list. `- k: v` starts a
  dict item; deeper-indented lines fold into it (covers `fallback_providers`).
- Flow lists (`keep_labels: ["a","b"]`) stay strings, so `_keep_labels()` in the scan is
  unaffected. Nested maps of scalars parse exactly as today.
- Comments and blank lines ignored; CRLF tolerated (existing `rstrip()`).

### C6 — sync runs the assertions (`scripts/sync-runtime.py`)

`sync()` returns `assertions` (sorted list of lines) computed from
`factory_config.assert_surface(cfg)` (new helper; empty/missing -> `[]`, sorted, one definition
shared with daily-review). `--check` prints them after the existing buckets, and `--ping` appends
a second section to `ping_report()`: `ASSERTION DRIFT` naming each artifact and the decision
needed — `adopt-live` (commit the live value into the artifact) or `change-runtime` (the owner
edits Hermes config, or re-registers the job with `cronjob_manage`). `log_drift()` appends one
`kind=drift` row per asserted artifact, `repo_state: declared in <default>`,
`runtime_state: <live summary, size only>` — never file content, same rule as `_runtime_file()`.

Assertion lines never enter the blocking buckets and never refuse a sync (#27 §2: only repo-owned
content can block), and `runtime/` is never walked as a copy destination.

### C7 — daily review sees it (`scripts/daily-review.py`)

- `DRIFT_PREFIXES` gains `ASSERT-DRIFT`, `ASSERT-MISSING`, `ASSERT-TARGET-MISSING`,
  `DESTINATION-PROTECTED`.
- `drift_audit()` collects the asserted artifact paths (second token of those lines) into
  `files`, so `drift_summary()` counts them in `pending_user_decisions` and
  `daily-report.json["drift"]` carries them (#27 §4).
- New present-surface assertion printed as `declared_surface install=<n> assert=<m>` plus
  `SURFACE-EMPTY <prefix>` when a declared prefix has no blob in the default branch — a
  declaration pointing at nothing is a defect, not a clean report.

### C8 — docs stay tracked with the branch (#27 §2)

`skills/software-factory/SKILL.md` (Self-upgrade loop + Sync surface paragraphs) and
`skills/software-factory/references/control-plane.md` gain: the `sync_surface` vs
`assert_surface` split, `strata_skill_dir`, `PROTECTED_DESTINATIONS`, the assertion prefixes, and
that **workers never assert or ping** — the tick/orchestrator does. Anything the runtime guidance
says that the merged branch does not is reverted by the next sync, so the rule must land in the
blobs.

## Tests

New `tests/test_runtime_surface.py` (fixtures reused from `tests/test_sync_runtime.py`, no
network, no real runtime writes):

1. `parse_config` reads a block scalar prompt, a `- item` list, and a list of dicts; a flow list
   stays a string; CRLF parses identically.
2. `assert_config_fragment`: matching fragment -> no lines; wrong value -> one `ASSERT-DRIFT`
   naming the dotted key, expected and live; missing key -> `live=absent`.
3. `assert_cron_job`: job absent by name -> `job=absent`; schedule/display mismatch -> one line;
   prompt with a backslash-mangled live path and a doubled separator compares equal after
   `normalize_prompt()` (#33/#34 regression); a real prompt change reports drift.
4. `ASSERT-TARGET-MISSING` when jobs.json / config.yaml is unreadable, and the run never raises.
5. Report lines are sorted and byte-stable across two runs; no timestamps.

`tests/test_sync_runtime.py`:

6. New destination key `strata_skill_dir` resolves from `paths:` and installs
   `skills/strata-first/SKILL.md` + `scripts/strata.py` byte-for-byte from the default branch; a
   second run reports `DRIFT none`.
7. A destination key that is *not* declared anywhere still refuses naming the key and copies
   nothing (regression guard for C1's rewrite).
8. `DESTINATION-PROTECTED`: declaring `runtime: hermes_runtime` (-> `{hermes_home}/runtime`)
   refuses a sync and `--check` reports it without exiting 1.
9. Asserted artifacts never install: `runtime/cron-tick.yaml` merged + declared in `assert_surface`
   copies nothing into the runtime and never appears in `DRIFT` / `STRAY-RUNTIME`.
10. `ASSERT-MISSING runtime/cron-tick.yaml` when declared but not merged; never a refusal.
11. `--ping --dry-run` prints both sections (USER-CONFIG + ASSERTION DRIFT) and writes no comment,
    no drift rows; a real ping (stubbed `post_ping`) appends one `kind=drift` row per asserted
    artifact, and user-owned bytes stay untouched.
12. Repo-content pin (`RuntimeContentIsRepoContentTest` style, `HEAD` blobs): the three
    `runtime/*.yaml` artifacts and `skills/strata-first/*` are tracked; `.env.example` has no
    `GH_TOKEN=` line; the `strata.py` `ENDPOINT`/`MODEL` constants equal the fragment's declared
    `base_url`/`model`; `scripts/factory-config.yaml` stays untracked.

`tests/test_config_discovery.py`:

13. `assert_surface` values expand `{hermes_home}`/`{repo_root}` and a runtime copy resolves the
    repo config, not Hermes' own (#10 acceptance rule unchanged).

`tests/test_daily_review.py`:

14. Assertion drift lines are echoed and counted in `drift pending_owner_decisions`, and land in
    `daily-report.json["drift"]["files"]`; a clean runtime still reports 0.
15. `SURFACE-EMPTY <prefix>` appears for a declared prefix with no blob, and
    `declared_surface install=<n> assert=<m>` is byte-stable.

Full-suite rule: green under `PYTHONUTF8=1` and `env -u PYTHONUTF8`; the tick digest stays
byte-stable (assertion output is daily/check path only, never the monitor digest — #23 C6).

## Untouched (explicit)

`merge_gate()`, the #7 forge guard, phase precedence, `prune_consumed()`, `probe_pid()`, rerun
consumption (#31), spawn ordering and ledger path normalisation (#33/#34), the merge teardown
order, `thread_report()`, and `open_threads()` are unchanged. `factory-scan.py` gains no new
behaviour except reading the extended config keys through the shared parser.

## Landing

Repo blobs install only after merge: `sync-runtime.py` reads default-branch bytes, so the
runtime `skills/strata-first` copy keeps the owner's interim files until this PR merges, and
`sync-runtime.py --check` on the branch reports `MISSING-IN-DEFAULT runtime/...` — correct,
expected, and never a reason to hand-copy. After merge, run `python scripts/sync-runtime.py`, log
the sync, and the assertions switch from `ASSERT-MISSING` to live comparisons. Re-enabling the
daily-review job is the owner's call via `cronjob_manage`; the factory posts a ping, never a fix.
