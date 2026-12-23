# software-factory

Control plane for the Software Factory: the workflow definition, the scripts Hermes runs, the job log, and the self-review loop. This repo is the **source of truth** — Hermes runs copies installed in `$HERMES_HOME/scripts` and `$HERMES_HOME/skills`, and `scripts/sync-runtime.py` is what moves repo → runtime.

## Layout

| Path | Role |
|---|---|
| `config.yaml` | watch scope (owners `aethen22` + `aethen22org`), tag names, exact approval phrases, limits, Projects board |
| `skills/software-factory/SKILL.md` | the pipeline a tick loads: stages, gate rules, worker routing, guardrails |
| `scripts/factory-scan.py` | the 10-minute tick. No LLM. Writes queue labels, reads gates, prints a deterministic digest |
| `scripts/factory-log.py` | appends one JSON line per job event to `logs/progress.jsonl` |
| `scripts/daily-review.py` | reads the log, reports stage health, stalls, repeated errors, proposals already filed |
| `scripts/sync-runtime.py` | repo → `$HERMES_HOME/scripts` + `$HERMES_HOME/skills`; `--check` reports drift |
| `logs/progress.jsonl` | append-only job log, committed daily. Everything the factory did, including ticks that found nothing |
| `docs/HOWTO.md`, `docs/SETUP-MANUAL.md` | design + what only a human can configure |
| `state/`, `runs/` | gitignored runtime scratch (ledger cache, pending items, stage run output) |

## Job log schema

One JSON object per line: `ts`, `kind` (`tick`/`stage`/`proposal`/`sync`/`merge`), `item`, `stage`, `status` (`ok`/`fail`/`escalated`/`blocked`/`skipped`), `duration_s`, `worker`, `error`, `note`.

Every stage run must log itself — the daily review is the only thing that tells us where the factory is slow or failing. A stage that runs without logging is invisible and counts as a defect.

## Self-upgrade loop

1. Daily job runs `daily-review.py`, reads `logs/progress.jsonl` and `state/daily-report.json`.
2. It files at most three improvements **in this repo** as issues (or Projects cards when a new component needs its own repo), each describing the evidence, using the same tags the pipeline expects.
3. Those issues go through the ordinary pipeline: triage → your `factory:approve-triage` → spec → your `factory:approve-spec` → coding → PR → review/adversary → your `factory:approve-merge`.
4. After merge, the tick runs `python scripts/sync-runtime.py` so the runtime picks up the change, and logs a `sync` event.
5. `scripts/sync-runtime.py --check` is the drift test: repo and runtime must match.

Proposals never change the factory without your approval, and never change this loop to auto-approve anything.

## Rules that live here

- Watch scope comes from owners, never a hand-maintained repo list; new repos under `aethen22`/`aethen22org` are picked up automatically.
- Everything cloned or created lands in `C:\github`.
- GitHub labels are the authoritative pipeline state; `state/ledger.json` is a cache and may be deleted.
- Gate tags count only when the labeling actor is `Aethen22` (verified via issue events), and gate comments must match the config exactly.
- Projects go through GraphQL with `GH_PROJECTS_TOKEN` in Hermes `.env`. Never name that token `GH_TOKEN` — gh would use it for every REST call and lose private repos.
- Merges require your approval signal plus green `gh pr checks`. No push to a default branch, ever.
