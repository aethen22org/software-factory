# Spec — issue #2: per-stage attempt counters + worker self-identity + collect self-check

Repo: `aethen22org/software-factory` · Branch: `factory-software-factory-2`
Approved triage: bugfix, complexity medium, `repo_action: modify` (gate signal
`factory:approve-triage`, actor `Aethen22`).

## Base dependency (read before coding)

The worker-lifecycle machinery this issue fixes does **not** exist on `origin/main`
(ace0a94). It lives on `factory-software-factory-1`, opened as **PR #3**:

- `af603f5` — `run_finished()` session-footer check, `MAX_STAGE_ATTEMPTS = 5`, orphan/collect/cap classification
- `1f76928` — skill wording for collect vs orphan vs cap
- `030fdb5` — config/env location resolution (`STATE`, `RUNS`, `REPO_ROOT` globals)

`origin/main` only has the old stale-run branch (`stale-<stage>->factory:blocked`,
`stale-orphan-in-flight`) and no `spawn_stage_worker`. Therefore this branch must be
**rebased onto PR #3's commits** (or coded after #3 merges). Do not re-implement that
machinery on bare `origin/main`: two copies of `spawn_stage_worker` merging would conflict,
and the fix is meaningless without the footer/orphan/cap classification it changes.

## Goal

Three defects in `scripts/factory-scan.py`, each observed with real evidence:

1. **Shared attempt counter.** `attempt = int(entry.get("run_attempt", 1)) + 1` never resets
   across stages. Item `#1` exhausted 5 spec attempts, so coding would spawn as attempt 6 >
   `MAX_STAGE_ATTEMPTS` and the scan emits `cap-coding->factory:blocked` before a coding
   worker ever runs. Attempts must be **per stage**: `<stage>_attempt`.
2. **A worker mistakes its own ledger pid for an in-flight competitor.** Spec attempt 5
   (`runs/aethen22org-software-factory-1-spec-5.out`, pid 24904) read `state/ledger.json`, saw
   `pid 24904 / attempt 5 / spec-in-flight`, concluded "attempt 5 is still in flight", and did
   nothing but log `skipped`. That worker *was* pid 24904. The spawn prompt must name the
   worker's own identity.
3. **`collect-<stage>` advances on a footer alone.** A worker that exits cleanly with a session
   footer but delivers nothing is collected and the item silently advances. The collect path must
   check the **real deliverable on GitHub**, not the output text.

## Non-goals

- No change to classification **shape**: still `orphan-<stage>->respawn`, `collect-<stage>`,
  `cap-<stage>->factory:blocked`, `stale-<stage>->factory:blocked`.
- No change to lock labels, gate signals, `approve_labels`/`approve_comments` matching, or the
  `<!-- factory-bot -->` marker rule.
- No change to the digest line format (`<key> <phase> <action>`, sorted, no timestamps).
- No change to Codex/Strata routing, `stale_working_minutes`, or `MAX_STAGE_ATTEMPTS` value (5).
- No GitHub writes from the scan beyond the existing label edits.

## Design

### 1. Per-stage attempt keys (`scripts/factory-scan.py`)

Add near `MAX_STAGE_ATTEMPTS`:

```python
def stage_attempt(entry, stage):
    """Attempts spent on THIS stage. New key <stage>_attempt; a legacy entry's run_attempt
    counts only for the stage the entry itself recorded, so a messy spec never caps coding."""
    per = entry.get(f"{stage}_attempt")
    if per is not None:
        return int(per)
    legacy = entry.get("run_attempt")
    if legacy is None:
        return 0
    entry_stage = entry.get("stage") or (entry.get("lock") or "").replace("factory:working-", "")
    return int(legacy) if entry_stage == stage else 0


def next_attempt(entry, stage):
    return stage_attempt(entry, stage) + 1
```

- `scan_issues()` dead-pid branch: `if next_attempt(entry, stage) > MAX_STAGE_ATTEMPTS: action = f"cap-{stage}->{BLOCKED}"`.
- `spawn_stage_worker()`: `attempt = next_attempt(entry, stage)`; cap message stays
  `f"attempt cap reached ({attempt})"`.
- Ledger update writes `entry[f"{stage}_attempt"] = attempt` **and** `entry["stage"] = stage`.
  `run_attempt` is no longer written (it stays readable as legacy only). `state/ledger.json` is
  data, edited by the scan, not committed by this stage.

Verified against the live ledger: `#1` has `spec_attempt: 5` + `run_attempt: 2` + `stage: review`
→ spec next = 6 → cap (correct), coding next = 1 → spawns (correct), review next = 3 (correct).
`#2` has `spec_attempt: 1` → spec next = 2.

### 2. Worker self-identity sentence (spawn prompt body)

Append to the prompt body in `spawn_stage_worker()`, as the **first** line of the stage brief:

```
You are attempt <attempt> for stage <stage> for <key>. The ledger entry under
state/ledger.json["<key>"] describes YOU, including its pid — it is not an in-flight
competitor. Do the stage work; never log "skipped" because of that entry.
```

The pid number is deliberately **omitted**: `Popen` assigns it after the prompt file is written,
so embedding it would race (the child can read the file before the parent writes it). The sentence
names stage + attempt, which is what the worker needs, and `pid` stays recorded in the ledger for
the orchestrator. Constraint: the sentence must contain no gate phrase (`approve`, `accept`,
`revise`, `abort`) and never carries `<!-- factory-bot -->`, so it can never be parsed as an
approval — it is a prompt file under `state/`, not an issue comment, but the rule is stated anyway.

### 3. Deliverable self-check on the collect path

Add:

```python
def stage_delivered(cfg, repo, num, stage, labels, entry):
    """Did the finished worker actually deliver the artifact? Read-only GitHub checks;
    never inferred from the run output text."""
```

| stage | deliverable check | extra gh call |
|---|---|---|
| triage | `factory:awaiting-approval` in the item's labels | none (labels already fetched) |
| spec | a comment containing `<!-- factory-bot -->` with `created_at >= entry["run_started_at"]` | 1 (`gh api --paginate repos/{repo}/issues/{num}/comments`) |
| coding | an open PR whose `headRefName` is the item's branch (`entry["branch"]` or `factory-<repo-name>-<num>`) | 1 (`gh pr list --repo {repo} --state open --json headRefName`) |
| review / adversary / merge | treated as delivered (today's behaviour) | none |

`scan_issues()` dead branch becomes:

```python
if run_finished(entry):
    action = (f"collect-{stage}" if stage_delivered(...) else f"empty-{stage}->respawn")
elif next_attempt(entry, stage) > MAX_STAGE_ATTEMPTS:
    action = f"cap-{stage}->{BLOCKED}"
else:
    action = f"orphan-{stage}->respawn"
```

Deliberate boundaries:
- review/adversary are **not** checked — their findings are PR review threads, and a false
  respawn would double-post rebuttals. Minimal scope, as triage required.
- If `run_started_at` is missing, treat as delivered (preserves today's collect behaviour and
  avoids respawn loops on entries the orchestrator wrote by hand).
- `empty-<stage>->respawn` is a **new action token**; the digest line format is unchanged
  (`key phase action`, sorted, deterministic), so monitor byte-stability holds.
- `main()` spawns for both prefixes: `if item["action"].startswith(("orphan-", "empty-"))`.
  Cap handling is unchanged.
- Logging: spawn note stays `detached attempt <n>, pid <pid>`; an empty-collect respawn logs
  `{"kind": "respawn", "item": key, "stage": stage, "status": "fail", "worker": "none",
  "error": "footer present, deliverable missing", "attempt": <n>}`.

### 4. `scripts/factory-log.py`

Add optional `--attempt <int>`. Include `attempt` in the JSON event **only when provided**, so
existing log lines and `daily-review.py` (which filters on `kind`, reads `note`) stay valid.
Docstring schema gains the `attempt` line. The spawn prompt's log instruction becomes
`python scripts/factory-log.py --item <key> --stage <stage> --status ok --duration <s> --worker strata --attempt <n>`.

### 5. Docs and skill wording

- `docs/WORKER-LIFECYCLE.md` (new): the lifecycle table — spawn → lock label + `<stage>_attempt`
  + pid; live pid → orchestrator skips; dead + footer + deliverable → `collect-<stage>`;
  dead + footer, no deliverable → `empty-<stage>->respawn`; dead, no footer →
  `orphan-<stage>->respawn`; per-stage attempts > 5 → `cap-<stage>->factory:blocked`. States
  explicitly that the "if the pid is alive, do nothing" rule is **orchestrator-only**, and that a
  spawned worker's ledger entry describes itself.
- `skills/software-factory/SKILL.md`: line 27 records `<stage>_attempt` instead of `run_attempt`
  (legacy `run_attempt` counts only the stage recorded in the entry); line 29 gains "this rule is
  for the orchestrator, not the spawned worker — the prompt says so"; add one bullet for the
  deliverable check on `collect-<stage>`. Repo copy only — `scripts/sync-runtime.py` moves it to
  `$HERMES_HOME/skills` after merge.

## Files changed

| File | Change |
|---|---|
| `scripts/factory-scan.py` | `stage_attempt()`, `next_attempt()`, per-stage write in `spawn_stage_worker`, identity sentence in prompt body, `stage_delivered()`, `empty-<stage>->respawn` branch, respawn on `orphan-`/`empty-` in `main()`, respawn log line |
| `scripts/factory-log.py` | optional `--attempt`, schema docstring |
| `state/ledger.json` | schema only (`<stage>_attempt`); runtime data, not committed |
| `skills/software-factory/SKILL.md` | tick-rule wording for per-stage attempts and worker identity |
| `docs/WORKER-LIFECYCLE.md` | new lifecycle note |
| `tests/test_worker_lifecycle.py` | **one addition beyond triage's file list**: the seven test-plan assertions need a runnable fixture, and gitignored `state/` fixtures cannot be re-run after a fresh clone. Stdlib `unittest`, no new dependency; monkeypatches `run()`/`graphql()`/`subprocess.Popen` so no real gh calls or detached workers are launched. |

## Test plan (mapping the approved triage list)

1. Per-stage counter: fixture entry for `#1` (`spec_attempt=5`, `run_attempt=2`, `stage: review`),
   simulated coding orphan → `spawn_stage_worker` returns `spawned coding attempt 1 pid …`, action
   `orphan-coding->respawn`, never `attempt cap reached (6)`.
2. Cap still enforced within a stage: `coding_attempt=5` → `attempt cap reached (6)`, action
   `cap-coding->factory:blocked`.
3. Prompt identity: generated prompt file contains the self-identity sentence naming stage + attempt,
   and contains no gate phrase.
4. Collect self-check: fixture run output with a session footer but no deliverable → action
   `empty-<stage>->respawn` (scan respawns, does not advance); footer + deliverable → `collect-<stage>`.
5. Digest byte-stability: `scan_issues`+`scan_projects` run twice on the same fixture → identical bytes.
6. Gates unchanged: no code path applies `factory:approve-*` labels or posts a comment lacking
   `<!-- factory-bot -->`.
7. Logging: spawn / collect / respawn lines carry the per-stage attempt.

Run: `python -m unittest tests/test_worker_lifecycle.py` (no network), then
`python scripts/sync-runtime.py --check` after merge to confirm repo→runtime drift is zero.

## Risks and controls

- **Legacy entries carry `run_attempt`.** `stage_attempt()` reads `<stage>_attempt` first and falls
  back to `run_attempt` only when the entry's own stage matches, so an in-flight worker is never
  reaped or respawned mid-stage. No migration rewrite of `state/ledger.json`.
- **Collect respawn can double-post GitHub comments.** The guard checks GitHub truth (triage label /
  bot comment newer than `run_started_at` / open PR), never output text. review/adversary are
  excluded for the same reason.
- **Digest format.** New action token only; `<key> <phase> <action>` shape and sort order unchanged,
  attempt numbers stay out of digest lines (they live in `pending.json` and the job log).
- **Identity sentence is prompt text, not a gate signal.** No approve/accept/revise/abort phrase,
  no bot marker; gate parsing only reads issue comments authored by `aethen22`.
- **Base dependency on PR #3.** Fixing this on bare `origin/main` would fork a second copy of the
  spawn machinery; coding must rebase onto PR #3 or wait for its merge. Recorded above.

Next gate: `factory: approve spec`, or `factory: revise spec: <notes>`.
