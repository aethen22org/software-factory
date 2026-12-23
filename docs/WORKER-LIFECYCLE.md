# Worker lifecycle (spawn → lock → collect / orphan / cap)

A stage runs detached: `scripts/factory-scan.py::spawn_stage_worker` writes
`state/<key>-<stage>-<n>.prompt`, launches `hermes chat --query-file ... --oneshot` outside
the tick's process group, and records the run in `state/ledger.json`.

| Step | What the scan records / does |
|---|---|
| spawn | lock label `factory:working-<stage>`, `<stage>_attempt`, `stage`, `pid`, `run_out`, `run_started_at` |
| pid alive | orchestrator does nothing — the worker is in flight |
| pid dead + footer + deliverable | `collect-<stage>` — read the output and advance |
| pid dead + footer, deliverable missing | `empty-<stage>->respawn` — respawn the same stage |
| pid dead, no footer | `orphan-<stage>->respawn` — killed mid-tool-call |
| `<stage>_attempt` > 5 | `cap-<stage>->factory:blocked` (orchestrator labels blocked and pings) |
| no `run_started_at`, pid alive | `stale-<stage>->factory:blocked` after `stale_working_minutes` |

## Attempts are per stage

Keys are `<stage>_attempt`, not a single `run_attempt`. A legacy entry's `run_attempt` counts
only for the stage that entry itself recorded (`entry["stage"]`, or the `factory:working-*`
lock), so five wasted spec attempts can never cap coding or review. `run_attempt` is still
read for compatibility and is no longer written.

## The pid rule is orchestrator-only

"If the pid is alive, do nothing" belongs to the tick, never to the spawned worker. The worker's
ledger entry describes *itself*: spec attempt 5 read `pid 24404 / spec-in-flight`, mistook that
for a competitor still running, and exited having logged only `skipped`. The spawn prompt now
opens with `You are attempt <n> for stage <stage> for <key>. The ledger entry under
state/ledger.json["<key>"] describes YOU ... it is not an in-flight competitor.` The pid number
is deliberately left out of the prompt: `Popen` assigns it after the prompt file is written, so
embedding it would race with the child reading the file.

## Collect checks the deliverable on GitHub

A session footer proves the worker exited cleanly, not that it delivered anything. The collect
path verifies the real artifact:

| stage | delivered when |
|---|---|
| triage | `factory:awaiting-approval` is on the item |
| spec | a `<!-- factory-bot -->` comment created at or after `run_started_at` |
| coding | an open PR whose `headRefName` is the item's branch |
| review / adversary / merge | treated as delivered (findings are PR threads; a false respawn would double-post them) |

If the check cannot run (`gh` failure, missing `run_started_at`) it reports delivered, keeping the
previous collect behaviour rather than respawning on an unverifiable state. `empty-<stage>->respawn`
is a new action token only — the digest line format (`<key> <phase> <action>`, sorted, no
timestamps) is unchanged, so monitor byte-stability still holds.

Tests: `python -m unittest tests/test_worker_lifecycle.py` (no network, no detached children).
