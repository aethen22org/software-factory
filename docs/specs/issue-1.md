# Spec — issue #1: path resolution from config.yaml + env (portability refactor)

Repo: `aethen22org/software-factory` · Branch: `factory-software-factory-1`
Approved triage: enhancement, complexity medium, `repo_action: modify`.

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
- No secrets moved or renamed in this refactor (see open questions for `GH_TOKEN`).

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
defaults table.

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
| factory-scan.py `_projects_token()` | `HERMES_HOME` fallback literal (42) | hermes_home per precedence table; `.env` read from `{hermes_home}/.env`; if neither env var nor `.env` exists, GraphQL fails with "no projects token" (today's behaviour) | report the `.env` path tried in the failure message |
| factory-log.py | `PROGRESS` constant (25) | env → config `paths.progress` → `{repo_root}/logs/progress.jsonl`; add a minimal flat `paths:` reader (stdlib) | `LOG-FAILED config not found: <path tried>` on stderr, exit 1 |
| daily-review.py | `PROGRESS` constant (17); `daily-report.json` = `dirname(PROGRESS)/daily-report.json` (103) | env → config `paths.progress` → derived; report path stays derived from resolved progress (so it lands in `logs/` with progress); alternatively `paths.state` — keep derived to avoid a second key dependency | `REVIEW-FAILED config not found: <path tried>` |
| sync-runtime.py | `REPO`, `HOME` constants (16-17); `PROGRESS` = `REPO/logs/progress.jsonl` (18); `MAP` targets `HOME/scripts`, `HOME/skills` | `REPO` ← env → config `paths.repo_root` → derived; `HOME` ← env → config `paths.hermes_home` → default table; `runtime_scripts` ← config; `PROGRESS` ← env → config `paths.progress` | `SYNC-FAILED config not found: <path tried>` (exit 1) |

Failure must name the exact path(s) tried. Silent machine-specific fallbacks are the bug
this spec removes.

## LOCAL SETUP (required, per the issue)

1. **Cron tick**: the scheduled command must export the five variables before invoking
   `factory-scan.py` (or a wrapper sets them):
   `FACTORY_REPO`, `FACTORY_CONFIG`, `FACTORY_LEDGER`, `FACTORY_PROGRESS`, `HERMES_HOME`.
   Missing exports → loud scan failure, items stuck at `factory:queued` until fixed.
2. **Projects token**: `GH_PROJECTS_TOKEN` must stay in the Hermes `.env` under exactly
   that name — never `GH_TOKEN`. `GH_TOKEN` would make gh use the fine-grained PAT for all
   REST calls and break private repos (`aethen22org/Infra` 403s with it). The `.env`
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

## Acceptance criteria (from approved triage test_plan)

1. `grep` over `scripts/` for `C:\github` and `C:\Users` (and `C:/`) finds **zero** matches
   in source.
2. `factory-scan.py` run twice with identical state produces byte-identical stdout
   (`diff` empty).
3. `factory-scan.py`, `factory-log.py`, `daily-review.py` run with
   `FACTORY_REPO`, `FACTORY_CONFIG`, `FACTORY_LEDGER`, `FACTORY_PROGRESS`, `HERMES_HOME`
   pointed at a scratch copy read/write **only** inside that scratch directory.
4. `sync-runtime.py` followed by `sync-runtime.py --check` reports no drift between repo
   and runtime copies.
5. The scripts import only stdlib modules (no new third-party dependency).
6. `factory-log.py` against a scratch `FACTORY_PROGRESS` path writes the triage/spec line
   to that scratch file.

## Risks (carried from triage)

- Digest instability if a resolved path leaks into scan output → every cron tick looks
  changed and burns tokens. Mitigation: paths only in failure messages, never digest lines.
- Cron ticks fail if the scheduled command doesn't export the new env vars → items stuck
  in `factory:queued`. Mitigation: LOCAL SETUP above; the daily review surfaces tick errors.
- Runtime drift: `$HERMES_HOME/scripts` keeps running old copies until `sync-runtime.py`
  runs after merge. Mitigation: `--check` stays the drift test; skill already mandates sync.
- `.env` lookup moving to a config-derived path could break Projects GraphQL if
  `hermes_home` is wrong. Mitigation: default table + loud failure naming the path tried.

## Open questions

- `_projects_token()` currently accepts `GH_TOKEN=` from `.env` as a fallback
  (factory-scan.py:47). Restricting to `GH_PROJECTS_TOKEN` only would be safer but is a
  behaviour change outside triage scope; flagged for the reviewer, not changed here.
- Whether `daily-report.json` should move to `paths.state` or stay derived from
  `dirname(progress)`; spec keeps the current derivation to preserve behaviour.
