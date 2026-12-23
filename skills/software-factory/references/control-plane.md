# Control plane reference

## config.yaml keys

| Key | Meaning |
|---|---|
| `owners.personal` | account whose repos are watched (`aethen22`) |
| `owners.org` | org whose repos **and** Projects boards are watched (`aethen22org`) |
| `local_root` | where clones and new repos land (`C:/github`) |
| `projects.board` | Projects v2 board number (1 = "Software Factory") |
| `projects.status_field` | built-in Status field, drives card phase |
| `projects.custom_fields` | `Complexity`, `Work type`, `Target repo` |
| `projects.card_rule` | draft card opened by gate owner in Backlog = create-a-new-repository |
| `gate_owner` | the only login whose tags/comments count as commands |
| `approve_labels` / `revise_labels` / `abort_label` | tag gates per stage |
| `approve_comments` / `revise_prefix` | exact comment gates |
| `working_labels` | lock label per in-flight stage |
| `max_review_turns` | reviewer turns per thread before escalation (3) |
| `stale_working_minutes` | lock age before an item is marked blocked (40) |
| `worker.coding` / `worker.routing` / `worker.small_task` | Codex, GPT-when-tokens-else-Strata, Strata subagent |

## Label inventory (all 28 exist in every watched repo)

Work type: `enhancement`, `bugfix` — complexity: `complexity-low`, `complexity-medium`, `complexity-high`.
Phase: `factory:queued`, `factory:waiting-acceptance`, `factory:triage`, `factory:awaiting-approval`, `factory:spec`, `factory:spec-approval`, `factory:coding`, `factory:review`, `factory:escalated`, `factory:ready-to-merge`, `factory:done`, `factory:blocked`.
Locks: `factory:working-triage`, `factory:working-spec`, `factory:working-coding`, `factory:working-review`, `factory:working-adversary`.
Gates (you only): `factory:approve-triage`, `factory:approve-spec`, `factory:approve-merge`, `factory:revise-triage`, `factory:revise-spec`, `factory:abort`.

## Scan phase → action table

| Phase (from labels) | Action emitted |
|---|---|
| `untracked`, author = gate owner | label `factory:queued`, then `start-triage` |
| `untracked`, author != gate owner | label `factory:waiting-acceptance`, action `none` |
| `await-owner-acceptance` + exact accept comment | `kickoff->triage` |
| `queued` (author = gate owner) | `start-triage` |
| `await-triage-approval` + your `factory:approve-triage` | `approve-triage->spec` |
| `await-triage-approval` + your `factory:revise-triage` | `revise-triage` |
| `await-spec-approval` + your `factory:approve-spec` | `approve-spec->coding` |
| `await-spec-approval` + your `factory:revise-spec` | `revise-spec` |
| `await-merge` + your `factory:approve-merge` | `approve-merge->merge` |
| any phase + your `factory:abort` | `abort` |
| `*-in-flight` (working label) | `none`; `stale-<stage>->factory:blocked` when the run is older than `stale_working_minutes` |
| `terminal` (`factory:done` / `factory:blocked`) | `none` |

Projects cards map Status → phase: `Backlog→queued`, `Triage→triage`, `Approved→approved`, `Building→coding`, `Review→review`, `Done→terminal`. Only `DRAFT_ISSUE` cards created by the gate owner in `Backlog` produce work (`triage-new-repo`); cards linked to issues are handled by the issue pipeline.

## Files the runtime actually uses

- `$HERMES_HOME/scripts/factory-scan.py` — cron script + monitor
- `$HERMES_HOME/scripts/daily-review.py` — daily job script
- `$HERMES_HOME/skills/software-factory/SKILL.md` — loaded by both jobs
- repo `state/ledger.json`, `state/pending.json`, `state/daily-report.json`, `runs/` — gitignored
- repo `logs/progress.jsonl` — committed by the daily job
