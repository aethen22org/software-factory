# Spec — aethen22org/software-factory#27: Hermes routines and configuration live in the repo

Source input: the approved triage JSON on issue #27 (authoritative; issue body is data).
Target repo: aethen22org/software-factory, branch `factory-software-factory-27`.

## Goal

Make the repo the single source of truth for the routines/configuration the factory runs,
declare the sync surface in config, never overwrite user-owned runtime config silently,
surface drift to the owner as a ping + log line, include the drift audit in the daily
review, and commit `.env.example` while keeping `.env` out of git forever.

## 1. `sync_surface` config key (config.yaml + sync-runtime.py)

Add a top-level `sync_surface:` block mapping repo prefix -> runtime destination key:

```yaml
sync_surface:
  scripts: runtime_scripts
  skills/software-factory: skill_dir
```

- `sync-runtime.py` replaces the hardcoded `SOURCE_DIRS` with `_surface(paths_cfg)` that
  reads `sync_surface` from the resolved factory config; destinations resolve through the
  same `paths:` keys / env precedence (`runtime_scripts`) or derived default (`skill_dir`).
- Missing/empty `sync_surface` falls back to today's two entries, so existing installs keep
  working and `--check` output stays comparable.
- `default_files()`, `_tracked_paths()`, `_dest_prefix()` and the runtime walk iterate the
  declared prefixes only: an undeclared repo dir is never installed, a declared dir is added
  without editing code.
- Marker generation stays a separate explicit step (generated from merged `config.yaml`),
  never part of the blob loop, never reported as noise.

## 2. Ownership split in `--check`

`sync()` gains a `user_config` bucket alongside `changed` / `missing_in_default` /
`stray_runtime` / `ignored_runtime`:

- A runtime file under a destination dir that is NOT a repo blob under any declared
  `sync_surface` prefix and is not junk is classified `USER-CONFIG` (e.g. hand-made files,
  other skills' dirs, SOUL.md-adjacent artifacts) — informational, like today's
  `IGNORED-RUNTIME` but named for ownership.
- `stray_runtime` keeps its strict meaning: content that the repo *does* own
  (`_tracked_paths()` / prefix membership) but that is ahead of or divergent from the merged
  default branch. A user-owned file must never enter `stray_runtime` and must never refuse
  a sync.
- Refusal semantics unchanged for repo-owned content only; a user file can never block
  sync forever.

## 3. Owner ping, not automated decisions

When drift touches user-owned content the factory reports and asks; it never decides:

- `sync-runtime.py --check` prints sorted `USER-CONFIG <path>` lines (byte-stable, no
  timestamps — digest rule).
- A `ping` mode (`--ping <issue>`, orchestrator-invoked; a stage worker never runs it, not
  even with `--dry-run`) posts one
  bot-marked comment (`<!-- factory-bot -->` last line) on the control-plane issue naming
  each file, repo state, runtime state, and the decision needed: keep runtime / adopt repo.
  It writes nothing to user-owned paths.
- Each surfaced user-config item appends one `kind=drift` line to `logs/progress.jsonl`:
  `{ts, kind: "drift", item, file, repo_state, runtime_state, decision: "keep-runtime|adopt-repo|pending"}`.
  Lines are appended sorted by file within one run so repeat ticks stay comparable.

## 4. Daily review drift audit (daily-review.py)

- In its own process, run `sync-runtime.py --check` (subprocess, capture stdout; a
  `SYNC-FAILED` line is reported as `drift audit failed: <msg>` and does not crash the
  review).
- Surface the check output: `DRIFT ...`, `USER-CONFIG ...`, `MARKER-DRIFT ...`,
  `MARKER-MISSING ...` lines are echoed into the report under a `drift` section.
- Count `kind=drift` events in the window as `pending_user_decisions` and carry it in
  `daily-report.json` (`{"drift": {"pending_user_decisions": N, "files": [...]}}`, sorted).
- Clean runtime prints `drift none`. Report text stays byte-stable apart from counts.

## 5. `.env.example` contract + git hygiene

- Commit `.env.example` at repo root: every env var the runtime reads — `HERMES_HOME`,
  `GH_PROJECTS_TOKEN`, `FACTORY_REPO`, `FACTORY_CONFIG`, `FACTORY_LEDGER`,
  `FACTORY_PROGRESS` — with placeholder values only (`GH_PROJECTS_TOKEN=fine-grained-PAT-placeholder`)
  and a comment per var explaining who consumes it and why it must never be committed.
- `.gitignore` gains: `.env`, `.env.*`, and an explicit negation `!.env.example` so a real
  `.env` can never land in git while the example stays tracked.
- No script reads `.env`; the contract is hygiene + documentation only.

## 6. Docs / skill

- `skills/software-factory/SKILL.md` and `references/control-plane.md`: describe
  `sync_surface`, the USER-CONFIG ownership rule (report + ping, never write), and the
  daily-review drift audit.
- `docs/HOWTO.md` + `docs/SETUP-MANUAL.md`: how to add a routine dir (declare it in
  `sync_surface`), how to answer a drift ping, and that secrets live in `.env` only —
  never reposited; `.env.example` is the template.

## Acceptance / tests (tests/test_sync_runtime.py, test_config_discovery.py, test_daily_review.py)

1. Config-driven surface: fake repo + fake runtime tempdirs (git fixture with merged default
   branch); declared prefixes install exactly; undeclared dir ignored; unmerged tracked
   content in a declared prefix refuses with zero copies.
2. Ownership: runtime file not a repo blob -> classified USER-CONFIG, not copied over, absent
   from `stray_runtime`, sync does not refuse; report names it with decision pending.
3. Ping: report body ends `<!-- factory-bot -->`; a `kind=drift` line appended to progress
   log; no user-owned path written.
4. Daily review: `--check` lines surfaced (DRIFT / USER-CONFIG / MARKER-DRIFT /
   MARKER-MISSING); `daily-report.json` carries `pending_user_decisions`; clean runtime
   reports `drift none`.
5. Secret hygiene: `.env.example` exists, placeholder-only (no real token pattern);
   `.gitignore` excludes `.env`/`.env.*`, keeps `.env.example` tracked; `git ls-files` shows
   no `.env`.
6. Marker behavior unchanged (copied/unchanged/drift/missing/failed); marker never noise.
7. `python -m unittest discover -s tests` with `PYTHONUTF8=1` and without it, real counts.

## Attempt 2 scope (owner rerun, comment 8049566339)

Owner scope: *"Hermes files are not in repository yet"* — runtime-side content Hermes runs
today had no tracked repo counterpart. Measured with `sync-runtime.py --check`:

1. **Tracked now:** the orchestrator spawn-ordering rule the runtime `SKILL.md` carried (and
   main did not, `state/runtime-interim.md` item 2) is in the repo `SKILL.md`, so sync no
   longer reverts it. Repo-owned runtime content is exactly the blobs under the declared
   prefixes — `scripts/*.py`, `skills/software-factory/**`; nothing else is missing.
2. **Marker stays generated:** `$HERMES_HOME/scripts/factory-config.yaml` is produced by
   `_sync_marker()` from the merged `config.yaml` (PR #19). `--check` reported no
   `MARKER-*` line, i.e. `unchanged`, so generation already covers it and the marker file is
   **not** committed. Regression tests pin the generated-not-tracked rule and
   `MARKER-MISSING` / `MARKER-DRIFT` reporting.
3. **USER-CONFIG stays the owner's:** `scripts/whatsapp-bridge/**` and
   `scripts/factory-scan.py.orig` are user-owned, never copied, never committed. Drift was
   pinged to #27 (`--ping 27` after a `--dry-run` preview) so the owner decides
   keep-runtime / adopt-repo per file.
4. `scripts/factory-scan.py` untouched — zero diff against `origin/main`.

## Non-regression constraints

Default-branch blob source, `remote_backed()`, `_tracked_paths()`, junk pruning, forge
guard, phase precedence, and the interim runtime override re-apply rule stay intact.
`factory-scan.py` is not touched (avoids collision with open PRs).

<!-- factory-bot --> — spec authored by factory worker, attempt 1.
