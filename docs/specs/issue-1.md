# Spec — issue #1: path resolution from config.yaml + env (portability refactor)

Repo: `aethen22org/software-factory` · Branch: `factory-software-factory-1`
Approved triage: enhancement, complexity medium, `repo_action: modify`.
Revision: revise round 1 applied (gate owner `Aethen22`, 2026-12-23T09:25Z — label
`factory:revise-spec` + comment "Resolve risks as suggested"). See
**Resolved decisions (revise round 1)**.

## Goal

Remove every hardcoded absolute path from the four factory scripts so the control plane
runs on any machine/user without editing source. All locations resolve from two inputs:
the `paths:` block in `config.yaml` (anchored on the existing `local_root`) and the
existing environment-variable overrides.

## Non-goals

- No behaviour change: labels, gate logic, digest format, job-log schema, GraphQL query,
  sync semantics stay exactly as they are today.
- No new third-party dependency (stdlib only, as now).
- No change to cron job definitions in this stage beyond documenting the required exports.
- No secrets moved or renamed in this refactor. The token lookup keeps its documented
  precedence (`GH_PROJECTS_TOKEN` first, `GH_TOKEN` as fallback) — see Resolved decisions.

## Verified literals (source of the change)

| File | Line | Current literal |
|---|---|---|
| scripts/factory-scan.py | 23 | `FACTORY_CONFIG` fallback `C:\github\software-factory\config.yaml` |
| scripts/factory-scan.py | 24 | `FACTORY_LEDGER` fallback `C:\github\software-factory\state\ledger.json` |
| scripts/factory-scan.py | 25 | `FACTORY_PROGRESS` fallback `C:\github\software-factory\logs\progress.jsonl` |
| scripts/factory-scan.py | 42 | `HERMES_HOME` fallback `C:\Users\aethe\AppData\Local\hermes` (`.env` lookup) |
| scripts/factory-log.py | 25 | `FACTORY_PROGRESS` fallback (same absolute path) |
| scripts/daily-review.py | 17 | `FACTORY_PROGRESS` fallback; `state/daily-report.json` derived from `dirname(PROGRESS)` (line 103) |
| scripts/sync-runtime.py | 16 | `FACTORY_REPO` fallback `C:\github\software-factory` |
| scripts/sync-runtime.py | 17 | `HERMES_HOME` fallback `C:\Users\aethe\AppData\Local\hermes`; `PROGRESS` derived from `REPO` (line 18) |

## New `paths:` block in config.yaml

Add a block anchored on the existing `local_root` (`local_root: "C:/github"` stays put):

Concrete shape (flat scalars under `paths:`, parsed by the stdlib YAML subset; `{x}`
placeholders expand from other resolved keys at runtime, they are not YAML syntax):

```yaml
local_root: "C:/github"

paths:
  repo_root:       "{local_root}/software-factory"
  hermes_home:     ""                          # empty = default table below
  config:          "{repo_root}/config.yaml"
  ledger:          "{repo_root}/state/ledger.json"
  progress:        "{repo_root}/logs/progress.jsonl"
  runtime_scripts: "{hermes_home}/scripts"
  runs:            "{repo_root}/runs"
  state:           "{repo_root}/state"
```

Only `repo_root` is required; the derived keys above may be omitted and fall back to the
defaults table. `daily-report.json` is **not** a `paths:` key — it stays derived from the
resolved `progress` path (see Resolved decisions).

Defaults when a key is absent (derived, never machine-specific literals in source):

| key | default if missing from config |
|---|---|
| repo_root | parent of the directory holding the script (`dirname(dirname(realpath(__file__)))`) |
| config | `{repo_root}/config.yaml` |
| ledger | `{repo_root}/state/ledger.json` |
| progress | `{repo_root}/logs/progress.jsonl` |
| state | `{repo_root}/state` |
| runs | `{repo_root}/runs` |
| runtime_scripts | `{hermes_home}/scripts` |
| hermes_home | `HERMES_HOME` env, else `%LOCALAPPDATA%/hermes` on Windows, else `~/.local/share/hermes` |

`{x}` placeholders expand from other resolved keys; expansion order is repo_root → config
→ derived children, so a single edit of `local_root` (plus optionally `hermes_home`)
relocates everything. On a fresh machine or fresh user, `config.yaml` is the only file to
edit; nothing under `scripts/` changes.

## Resolution precedence (stated once, applies to every location)

1. **Environment variable wins** — `FACTORY_REPO`, `FACTORY_CONFIG`, `FACTORY_LEDGER`,
   `FACTORY_PROGRESS`, `HERMES_HOME` (names unchanged; cron and detached workers export them).
2. **config.yaml `paths:` wins** — expanded as above.
3. **Value derived from the repo location** — the defaults table (script-relative), the
   last resort only.

No absolute literal (`C:\...`, `C:/...`, `/home/...`) may remain anywhere in `scripts/`.
`local_root` in config.yaml is data, not source. A placeholder-expansion helper lives in
each script (~10 lines, stdlib) — no shared module, because the touched-file list is fixed
by triage and runtime copies are per-file.

## Per-script changes

| Script | Current constant | Becomes | Missing/unreadable config |
|---|---|---|---|
| factory-scan.py | module constants `CONFIG`, `LEDGER`, `PROGRESS` (23-25) | resolved once at start of `main()` via env → config `paths` → script-relative; `load_config()` gains a nested `paths:` parse (parser already handles nested maps) | exit with `SCAN-FAILED config not found: <path tried>`; never fall back to a machine-specific default |
| factory-scan.py `_projects_token()` | `HERMES_HOME` fallback literal (42); reads `GH_PROJECTS_TOKEN` then `GH_TOKEN` from `.env` (47) | hermes_home per precedence table; `.env` read from `{hermes_home}/.env`; **precedence unchanged** — `GH_PROJECTS_TOKEN` first, `GH_TOKEN` as fallback; if neither env var nor `.env` entry exists, GraphQL fails with "no projects token" (today's behaviour) | report the `.env` path tried in the failure message |
| factory-log.py | `PROGRESS` constant (25) | env → config `paths.progress` → `{repo_root}/logs/progress.jsonl`; add a minimal flat `paths:` reader (stdlib) | `LOG-FAILED config not found: <path tried>` on stderr, exit 1 |
| daily-review.py | `PROGRESS` constant (17); `daily-report.json` = `dirname(PROGRESS)/daily-report.json` (103) | env → config `paths.progress` → derived; report path **stays** `dirname(resolved progress)/daily-report.json`, so it lands in `logs/` beside the job log and adds no second key dependency | `REVIEW-FAILED config not found: <path tried>` |
| sync-runtime.py | `REPO`, `HOME` constants (16-17); `PROGRESS` = `REPO/logs/progress.jsonl` (18); `MAP` targets `HOME/scripts`, `HOME/skills` | `REPO` ← env → config `paths.repo_root` → derived; `HOME` ← env → config `paths.hermes_home` → default table; `runtime_scripts` ← config; `PROGRESS` ← env → config `paths.progress` | `SYNC-FAILED config not found: <path tried>` (exit 1) |

Failure must name the exact path(s) tried. Silent machine-specific fallbacks are the bug
this spec removes.

## LOCAL SETUP (required, per the issue)

1. **Cron tick**: the scheduled command MUST export the five variables before invoking
   `factory-scan.py` (or a wrapper sets them):
   `FACTORY_REPO`, `FACTORY_CONFIG`, `FACTORY_LEDGER`, `FACTORY_PROGRESS`, `HERMES_HOME`.
   Missing exports → loud scan failure, items stuck at `factory:queued` until fixed.
2. **Projects token**: `GH_PROJECTS_TOKEN` must stay in the Hermes `.env` under exactly
   that name — never as `GH_TOKEN`. `GH_TOKEN` is gh's own REST credential: putting a
   fine-grained PAT there makes gh use it for every REST call and breaks private repos
   (`aethen22org/Infra` 403s with it). The lookup still accepts `GH_TOKEN` as a fallback
   value, so this is an operational rule for `.env`, not a code restriction. The `.env`
   location comes from the resolved `hermes_home`.
3. **Fresh machine**: clone into `local_root`, set `local_root` (and `hermes_home` if not
   default) in `config.yaml`, export the five env vars for the cron jobs, keep
   `GH_PROJECTS_TOKEN` in `.env`, then run `sync-runtime.py` once.
4. **Detached workers**: prompt files under `state/`, output under `runs/` — both resolved
   from config, so worker invocations inherit the same exports as the tick.

## Constraints to preserve

- Scan scripts stay **stdlib-only** (no `yaml` import; the existing subset parser extends
  to `paths:`).
- The scan **digest stays byte-stable** for identical state: resolved paths must never
  appear in printed digest lines; path-resolution failures print as a single
  `SCAN-FAILED`/`SCAN-ERROR` line, not per-item noise. `pending.json`, `ledger.json` and
  `progress.jsonl` side files are outside the digest.
- Nothing pushes to a default branch; this stage commits only the spec file.
- `sync-runtime.py --check` remains the repo→runtime drift test, comparing bytes as today.
- The `state/ledger.json` cache and GitHub labels keep their existing authority ordering
  (labels authoritative, ledger cache).

## Risk controls (normative — mitigations adopted as design rules)

- **Digest stability**: resolved paths MUST appear only in failure messages, never in
  digest lines. A path leaking into the digest would make every cron tick look changed and
  burn tokens.
- **Cron exports**: the tick's scheduled command MUST export the five factory variables;
  without them the scan fails loudly rather than silently resolving to a stale literal, and
  items stay at `factory:queued` until fixed. The daily review surfaces tick errors.
- **Runtime drift**: `$HERMES_HOME/scripts` keeps running old copies until
  `sync-runtime.py` runs after merge; `sync-runtime.py --check` MUST remain the drift test
  and the skill already mandates the sync.
- **`.env` lookup**: moving the lookup to a config-derived `hermes_home` MUST keep the
  default table and fail loudly naming the path tried — never a machine-specific silent
  fallback that breaks Projects GraphQL.

## Resolved decisions (revise round 1)

Gate owner `Aethen22`, 2026-12-23T09:25Z, label `factory:revise-spec` plus comment:

> Resolve risks as suggested
>
> _projects_token() should use GH_PROJECTS_TOKEN and GH_TOKEN as fallback
>
> daily-report.json should stay derived from dirname(progress)

1. **`_projects_token()` keeps the documented precedence**: `GH_PROJECTS_TOKEN` first,
   `GH_TOKEN` as fallback. It is NOT restricted to `GH_PROJECTS_TOKEN` only — that would be
   a behaviour change outside triage scope. The operational warning stands: the Hermes
   `.env` must define the Projects token under exactly `GH_PROJECTS_TOKEN` (never as
   `GH_TOKEN`), because gh uses `GH_TOKEN` for REST and a fine-grained PAT there loses
   private repos.
2. **`daily-report.json` stays derived from `dirname(progress)`** (current behaviour). It
   does NOT move into the `paths:` block; no `paths.state` dependency is added.
3. **Risks resolved as suggested**: the four mitigations above are now normative design
   statements (paths only in failure messages; cron tick exports the factory env vars;
   `sync-runtime.py --check` remains the drift test; loud failure naming the path tried,
   never a machine-specific silent fallback).

No open questions remain. Next gate: `factory: approve spec`, or another
`factory: revise spec: <notes>`.

## Implementation record (coding stage)

- `config.yaml` gained the `paths:` block exactly as specified; `local_root` stays the anchor.
- Each script carries its own ~30-line resolution helper (no shared module, per the fixed
  touched-file list): `_derived_repo_root()`, `_default_hermes_home()`, `_expand()`,
  `parse_config()`, and a resolve function applying env -> `paths:` -> derived.
- Parser fix needed to honour `hermes_home: ""`: a quoted scalar is now parsed as a string
  (so `""` means "use the derived default") instead of being mistaken for a nested map.
  Unquoted keys behave as before; no other config semantics changed.
- `factory-scan.py` binds `REPO_ROOT`, `HERMES_HOME`, `CONFIG`, `LEDGER`, `PROGRESS`, `STATE`,
  `RUNS` in `main()`; `spawn_stage_worker` writes prompts under `STATE` and output under
  `RUNS`, and the worker prompt says `Work only inside {REPO_ROOT}` (resolved, from config)
  instead of a literal. `pending.json` goes to `STATE`.
- `_projects_token()`: `GH_PROJECTS_TOKEN` env first, then `GH_PROJECTS_TOKEN` in `.env`,
  then `GH_TOKEN` as fallback (precedence preserved per revise round 1). The `.env` path tried
  is reported on **stderr** as a single `PATH-INFO` line, so no resolved path ever enters the
  digest — the digest line stays today's `SCAN-ERROR projects no projects token ...`.
- `daily-review.py` keeps `daily-report.json` = `dirname(resolved progress)/daily-report.json`.
- `sync-runtime.py` resolves `repo_root`, `hermes_home`, `runtime_scripts`, `progress`; the
  skills target stays derived from `hermes_home`. Byte comparison and copy semantics unchanged.
- Missing config raises `config not found: <every path tried>` and each script prints its own
  `SCAN-FAILED` / `LOG-FAILED` / `REVIEW-FAILED` / `SYNC-FAILED` line with that message.
