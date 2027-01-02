# Worker lifecycle

`bin/factory factory-scan` creates a prompt under `state/`, starts a detached
`hermes chat --oneshot` with an explicit provider and model, and records the PID,
attempt number, start time, output file and checkout in `state/ledger.json`.
Each stage owns a `factory:working-<stage>` lock. No elapsed time, idle period,
attempt count or review round count ends a job.

| What the scanner sees | Action |
|---|---|
| A live process or no recorded PID | Keep the lock, even with a quoted session footer |
| Uncertain process state and no live processes | Require a complete terminal footer and positive stage evidence to report collection. Keep the checkout and prohibit a replacement while liveness is uncertain. |
| All processes exited, no footer | Retry the orphaned stage |
| All exited, complete footer | Check delivery. Retry missing work and avoid duplicating a report when evidence is unavailable. |
| Fresh triage or spec report fails validation after exit | Escalate for correction. Keep the report and approval gate. Use a fresh `factory: rerun triage: <correction>` or `factory: rerun spec: <correction>` after review. |
| Two distinct surviving attempts | Escalate for investigation and suppress another launch |

A retry rechecks all known process IDs, including Windows children. On success
the launcher replaces the dead process list with the new PID. Counters stay per
stage. A legacy `run_attempt` applies only to its recorded stage. After a
confirmed exit, lock release and collection of the same complete output, a
later process reusing the old PID cannot block the next assignment.

An operator's `factory:abort` blocks launches, handoffs and merges, even if a
worker posts a later report. The scanner shows `abort-wait` while a process
is live or uncertain. It rechecks the operator and processes before closing
as not planned with `factory:done` and releasing the lock. The PR and checkout
stay intact. Only daily review can dispose of verified finished work.

## One launcher for every attempt

`stage_skills` in `config.yaml` maps triage, spec, coding, review and adversary to
`factory-triage`, `factory-spec`, `factory-coding`, `factory-review` and `factory-adversary`.
`review-recheck` also loads `factory-review` but has its own lock and attempt counter.
Add a specialty after `factory-coding` in its sequence, with a tracked `skills/<name>/SKILL.md`,
one `sync_surface` prefix and its own `paths` destination. Never install the whole skills tree.

The scan handles transitions, rechecks, forced reruns and orphan/empty retries. It reports
each outstanding handoff in the digest as `<key> handoff <action> hold` while any recorded
process is alive or its state is unknown. The line ends in `ready` when all have exited or
no PID was recorded. The installed `factory-scan --monitor` launches ready handoffs
under the scan lock after saving the pending queue. The scheduled job runs the
script directly, without a model turn. Routine scans write no stdout. Hermes
keeps notices and failures in local job history. Run the plain CLI for the full digest.

The scanner gives each issue attempt its own scratch directory in the checkout.
Workers leave temporary files there and exit immediately after delivery. Once
delivery and process exit are verified, Go removes only the recorded directory
after checking its identity, contents and Git ownership. If any check fails,
the files stay for inspection and the delivered stage can still advance.

For manual recovery of a handoff in `state/pending.json` absent from `spawned`, use
`bin/factory factory-scan --launch-pending '<key>' '<action>'` with the exact pair.
Only this one-shot command waits for the scan lock (`handoff_lock_wait_seconds`, default 10,
maximum 120 seconds). Under that lock it rechecks the request, attempt and process tree before
launching. A cached `ready` never authorizes a launch. Periodic scans do not wait.

The factory runs one Strata triage or spec worker at a time
(`worker.local_parallelism: 1`). Existing workers finish normally. An absent
or zero value leaves concurrency unrestricted. Astra stages run independently.

`bin/factory status` reads the last scan without acquiring a worker lock.
An approved stage waits for `worker-exit` while the previous process finishes
or `local-capacity` when the local model is occupied. These waits spend no attempt.
Each new scan rechecks the operator decision before starting the next stage.

Use `factory factory-scan --verify-triage <number> < proposal.md` for issue
proposals. Keep the first line exactly `## Triage proposal` even on revisions.
Place the revision details in the body. The scanner checks author, ordering and
edits on GitHub separately before consuming the request.

Never compose another prompt or start a second child. Every launch verifies installed
bytes against the merged factory default, renders the shared `factory-worker` template
with run data and passes `-s software-factory`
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
thread read. When a legacy handoff lacks a stage clock, the scanner
can recover the current stage's start from the ledger after checking matching
evidence. A new coding run resets downstream clocks. A follow-up push requires both verdicts on the new tip.

`repair-required` is not a launch action. Request an authorized coding/adversary rerun and
follow [conflict repair](../skills/software-factory/references/repair.md). The worker ends
after a verified leased push and marked report. Review and adversary must report on the new
head before fresh readiness and operator approval. If the original head is
an ancestor of a different, mergeable tip on the same PR, the scanner can retire
the conflict record without a rewrite receipt. A rewritten tip still needs the
explicit repair receipt. Only the orchestrator can land a PR by rebase.

The orchestrator checkpoints `landing` before the merge can auto-close the issue. Subsequent
ticks revisit that exact issue even when absent from the open listing. `resume-landing` may
only confirm the recorded PR and finish teardown, never issue a merge. Failed confirmation
or teardown keeps the record out of the closed-issue purge until completion.

## Delivery evidence

A worker's own ledger record describes its current assignment. Only the scanner
uses it to suppress competing launches. The scanner accepts a complete Hermes
summary at the end of the output. Quoted strings such as `Session:` do not count.

- The issue worker cleans up temporary probes, validates the report locally,
  posts once and exits. Go verifies the report after exit, sets the approval
  request labels, releases the working lock and records success.
- A scoped triage revision or rerun receives the previous
  verified proposal comment when available. Start the replacement with `## Triage proposal`
  and include the complete JSON object. The scanner can then recognize the revision
  even when an approval request label was already present.
- A spec requires a complete, unedited worker comment matching the local draft.
  Coding receives the approved comment reference.
- Coding must open the expected branch's PR. Review handoffs must match the
  current commit and run as described above.
- Adversary and reviewer rechecks account for the full set of findings and
  provide evidence of any pushes.

An operator can run `bin/factory factory-scan --critique-spec <number>`
inside the draft's worktree. Astra receives the local draft, identified by its
SHA-256 digest, and returns suggestions. Use the normal revision and approval
process for changes. A critique never advances the item.
