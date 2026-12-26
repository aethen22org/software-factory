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
| `<stage>_attempt` > `max_stage_attempts` (default 5) | `cap-<stage>->factory:blocked` (orchestrator labels blocked and pings) |
| no `run_started_at`, pid alive | `stale-<stage>->factory:blocked` after `stale_working_minutes` |

## One launcher for every attempt

`stage_skills` in `config.yaml` maps triage, spec, coding, review and adversary to
`factory-triage`, `factory-spec`, `factory-coding`, `factory-review` and `factory-adversary`.
`review-recheck` also loads `factory-review` but has its own lock, attempts and thread budget.
Add a specialty after `factory-coding` in its sequence, with a tracked `skills/<name>/SKILL.md`,
one `sync_surface` prefix and its own `paths` destination. Never install the whole skills tree.

The scan handles transitions, rechecks, forced reruns and orphan/empty retries. For a handoff
in `state/pending.json` not already in `spawned`, the orchestrator calls
`python scripts/factory-scan.py --launch-pending '<key>' '<action>'` with the exact pair.
This rechecks the request before taking a lock. Never compose another prompt or start a
second child. Every launch verifies installed bytes against the merged factory default,
renders the shared `factory-worker` template with run data and passes `-s software-factory`
then separate `-s <role>` arguments in order. Only successful launches record role names on
`kind=spawn` and spend an attempt. A failed launch rolls back only a newly acquired lock;
existing retry locks stay. Report missing or stale skills to the orchestrator; never self-install.

An attempt count is not a handoff. After verifying the PR artifact, coding, review and
adversary post an issue receipt: `Factory <stage>: N=<full oid>` on line one,
`Attempt <attempt>: PR #<number>` on line two, then the evidence link and final bot marker.
The scan checks the author, creation time against that stage's `review_runs` start, attempt,
PR and head again at pending launch and before landing. Review and adversary also need a
matching `COMMENTED` PR report with those first two lines, submitted on that commit during
the run and before the issue receipt. Pending handoffs use `reviews` on the PR listing.
Readiness and landing reuse the paginated REST reviews read for verdicts, without a second
thread read. A new coding run resets downstream
clocks, not attempt budgets. A follow-up push requires both verdicts on the new tip.

`repair-required` is not a launch action. Request an authorized coding/adversary rerun and
follow [conflict repair](../skills/software-factory/references/repair.md). The worker ends
after a verified leased push and marked report. Review and adversary must report on the new
head before fresh readiness and owner approval. Only the orchestrator can land a PR by rebase.

The orchestrator checkpoints `landing` before the merge can auto-close the issue. Subsequent
ticks revisit that exact issue even when absent from the open listing. `resume-landing` may
only confirm the recorded PR and finish teardown, never issue a merge. Failed confirmation
or teardown keeps the record out of the closed-issue purge until completion.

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
| review | avoid duplicate reports; handoff separately requires run- and head-specific evidence |
| review-recheck / adversary | one fresh bot-marked verdict report covers all IDs (including inline), with pushed descendant proof for fixes, or explicitly declares no findings |

If the check cannot run (`gh` failure, missing `run_started_at`) it reports delivered, keeping the
previous collect behaviour rather than respawning on an unverifiable state. `empty-<stage>->respawn`
is a new action token only — the digest line format (`<key> <phase> <action>`, sorted, no
timestamps) is unchanged, so monitor byte-stability still holds.

Tests: `python -m unittest tests/test_worker_lifecycle.py` (no network, no detached children).
