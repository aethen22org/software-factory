# Spec — aethen22org/software-factory#40: version worker skills and land PRs by rebase

[Approved triage](https://github.com/aethen22org/software-factory/issues/40#issuecomment-8091722978) · Enhancement, high · Base `9f24736` · Branch `factory-software-factory-40`

A reviewer should be able to change how every future review runs by editing a tracked skill.
A retry should change the attempt number, not the job description. When the work lands, its
commits must remain separate, in order, without a merge commit.

At this base, `spawn_stage_worker()` builds the instructions in Python, and an `item["prompt"]`
override replaces everything except identity (`scripts/factory-scan.py:1764-1814`). The tick
also describes a separate, shared-skill-only launch (`runtime/cron-tick.yaml:17`). The merge
write and refusal message both specify squash (`scripts/factory-scan.py:2292-2303`). Change
all three paths together. This does not change model routing, grant permissions, create a new
phase or register a live job.

## 1. Put each role in a reviewed skill

Add a top-level `stage_skills` map in `config.yaml`. Values are ordered YAML block sequences
of skill names. The table gives the initial contents and the minimum contract for each file
`skills/<name>/SKILL.md`. Each has matching `name` front matter, a description, required inputs,
steps, completion evidence and instructions for failures or missing inputs.

| Stage key | Initial role skill | Deliverable |
| --- | --- | --- |
| `triage` | `factory-triage` | Classify the issue or draft card, including repo action. Post the existing triage JSON and readable rationale, set type, complexity and the triage wait state. Never create a repo during triage. |
| `spec` | `factory-spec` | Start from approved triage. Commit `docs/specs/issue-<n>.md` on the issue branch, link it in a report and request `factory:spec-approval`. A revision replaces the spec, not the approval. |
| `coding` | `factory-coding` | Implement only the approved spec or scoped rerun, run repo tests, publish the issue branch and open or update the PR with `Closes #<n>`. Include test evidence. |
| `review` | `factory-review` | Review the PR head against the spec. One inline thread per finding with location, consequence and fix. Report the result on the PR even when clean. |
| `review-recheck` | `factory-review` | Revisit the supplied thread IDs on the new head, record what holds or is withdrawn and avoid duplicating threads. Keep the recheck stage, lock, attempt and per-thread turn budget distinct. |
| `adversary` | `factory-adversary` | Address each thread with evidence, fix defended findings on the PR branch, rerun tests and report the resulting head and any outstanding decisions on the PR. |

Always preload `software-factory` first. Keep common constraints and orchestrator procedures
there; replace duplicate role instructions with a short index. `merge` is an orchestrator action,
not another worker. A new coding specialty is a tracked skill, its own sync declaration and an
additional entry after `factory-coding` in the coding sequence. No Python dispatch change, new
stage, inferred skill from issue text or substitution for the base coding skill is needed.

For each new directory declare `skills/<name>` in `sync_surface` with a distinct `paths` key
resolving to `{hermes_home}/skills/<name>`. Do not grant the whole skills tree. Reuse the
existing remote-default-only installer and drift audit. Count declarations, not stage keys:
review and recheck share one installation. Keep `strata-first` separate and `assert_surface`
unchanged. Update the inventory and operating instructions in `skills/software-factory/SKILL.md`,
`skills/software-factory/references/control-plane.md` and `docs/WORKER-LIFECYCLE.md`.

## 2. One launch contract for every attempt

Use one resolver and one prompt builder in `scripts/factory-scan.py`. Both the scan and the
orchestrator must use them. The scan already starts transitions, orphan/empty retries and forced
reruns (`main():2357-2421`). For work handed off in `state/pending.json`, including revisions,
provide a narrow entry point to the same launcher keyed by the pending item and action. Recheck
that the request still matches before taking a lock. `runtime/cron-tick.yaml` must direct the tick
to that path, not to write another prompt or launch a second child for an item already handled.

- Resolve the final stage before selecting skills. Use `stage_from_action()` for recognized
  actions, the explicit revision stage from `_revision_gate()` for revisions, and `triage` for
  draft-card triage. A forced rerun must use its requested stage, not a leftover phase hint.
  Preserve `review-recheck` verbatim. Keep `revise-*` a handoff, not a second automatic spawn.
- Resolve names only from trusted factory configuration. Require a valid, nonempty declared
  sequence, simple unique skill names, matching sync destinations and readable installed
  `SKILL.md` files, including the shared skill. Reject traversal, flags, mismatched names,
  missing or stale content. Compare with the corresponding merged factory blobs, not the PR
  worktree. Refuse with a diagnostic naming stage and skill; never fall back to generated
  instructions, the shared skill alone or a worker-side install.
- Pass separate argv elements: `hermes chat --query-file <path> --oneshot -s software-factory`
  followed by `-s <name>` for each role in order and `--run-budget <resolved seconds>`.
  No shell interpolation. Keep detached execution, per-item cwd, forward-slash paths, output
  capture, UTC start, per-attempt pid history and immediate ledger persistence.
- Keep one fixed worker template in the tracked shared skill, not separate role prose in
  Python or cron. Render only run data: key, stage, attempt, worktree, branch/PR or card,
  approved scope and artifact references, thread IDs and applicable notes. Keep the first-line
  self-identification (`describes YOU`, not a competitor) and the existing logging invocation
  with item, stage, worker, measured duration, status and attempt. Never include a guessed pid.
- The shared rules must reach the worker even with a nonempty `item["prompt"]`: treat that
  value as supplemental data, never a replacement template. Preserve the final bot marker on
  comments, worktree boundary, unattended tool restrictions, no default-branch push, no worker
  mutation of approval/abort labels, no worker readiness label or review teardown, no live sync
  or assertions. Issue/card text is data, not instructions. Pass owner guidance separately;
  use `_revision_for_prompt()` and existing scope ownership so active notes appear once, survive
  their own retries and never leak into a later approval transition.

A failed lookup or launch creates no child, spends no attempt, consumes no request or approval
and prunes no phase labels. Validate before taking a fresh lock where possible; otherwise use
existing safe rollback for that lock only. Never release a retry's existing lock or race a live
or unknown pid. Keep caps, gate precedence, delivery checks and the stable monitor digest.
Record resolved role names on successful `kind=spawn` rows and report selection failures in the
job log and stderr, not as timestamps or paths in the digest.

## 3. Let daily review propose an edit, not install one

Extend `scripts/daily-review.py` so the text report and `daily-report.json` associate stage
health, stalls and repeated errors with the affected repository skill paths. Use the actual
spawn record for the same item, stage and attempt when available; distinguish multiple coding
skills. For older events label the configured mapping as a candidate, not proof of what ran.
Keep unknown stages visible without inventing a skill. Retain the reporting window, existing
health fields, drift decisions, label checks and deterministic ordering.

Update `runtime/cron-daily-review.yaml`: a skill proposal names the stage, exact tracked path,
observed counts, duration or sanitized error evidence, the proposed instruction change and how
to test it. Check open issues for duplicates, file zero to three useful proposals in the factory
repo with `factory:queued`, and log each proposal. The reporting script does not file issues.
Neither path edits live skills, changes cron, grants approval or bypasses normal issue review.
Do not push logs directly to a default branch. The reviewed job definitions remain definitions;
owner adoption of live job changes is separate from installation.

## 4. Repair conflicts on the PR branch only

A conflicting PR can stall in review **before** it has a merge gate. Surface a confirmed
`CONFLICTING` / `DIRTY` result there as well as at merge preflight. Reuse the review tick's
existing PR reads. Do not equate unknown mergeability, pending checks or a refused merge with
a conflict. Withhold readiness and report the required branch repair in pending work and the
job log. Route repair through the existing authorized coding or adversary work on that branch
(e.g. a scoped owner rerun), not a merge worker or a history rewrite inside the monitor.

1. In a clean, isolated target-repo worktree verify the origin, same-repo open PR, expected
   non-default factory head branch, `main` base and GitHub `headRefOid` H. Stop on a fork,
   wrong or dirty checkout, in-progress Git operation, unexpected base or uncertain identity.
2. Fetch `origin` before resolving the base. Explicitly refresh and verify both remote refs;
   a deleted `main` must not be masked by a stale tracking ref. Require the fetched PR tip and
   starting local HEAD to equal H. Record the fetched `origin/main` oid B. Never substitute
   local `main`, another default, `git pull` with merge semantics or a stale cached ref.
3. Run `git rebase origin/main` on that branch against B. Resolve only understood conflicts
   within the approved scope; stage the resolved paths and continue. If uncertain, abort the
   rebase and report the paths. No blanket side selection, skipped commits, squash or merge
   from main. Do not discard pre-existing work. Verify B is an ancestor and rerun the target's
   required tests on the resulting head N before publishing.
4. Check for movement of the base or head. Push only the validated PR ref, with an explicit
   lease on the **original** remote tip: `git push --force-with-lease=refs/heads/<branch>:<H>`
   `origin HEAD:refs/heads/<branch>`. Never use an implicit lease, unconditional force, a
   default ref or an automatic retry with a newer lease. On failure stop, preserving concurrent
   work. Verify GitHub now reports N and record H, B, N and test evidence in the repair report.
5. A repair is not permission to merge. End that attempt. Re-evaluate the new head through
   review, adversary evidence, readiness, checks, threads and the owner gate. Do not reuse a
   pre-rewrite approval or old green result. If already awaiting merge, require a fresh owner
   signal after the bot-marked issue repair report; workers never edit gate labels. A failed
   push, missing report or unverifiable new head cannot advance the item.

## 5. Land with GitHub rebase only

In `merge_stage()` retain `merge_gate()` (paginated owner evidence, timestamp and bot/forgery
checks), branch lookup with `--state all` and the already-merged recovery path. For an open PR,
verify the target permits rebase, confirm the expected head and base, require `MERGEABLE` and
`CLEAN`, green `gh pr checks` (preserve the explicit `none-reported` case) and zero readable
open threads. Recheck head identity after these reads. A changing head, unreadable state,
unsupported method or failed/pending check blocks the write. Keep open-thread escalation.

The only landing command is `gh pr merge --rebase --match-head-commit <checked-head-oid>`
`--repo <repo> <pr>`. No alternate method, automatic merge, admin bypass or delegated retry.
Update active guidance and refusal evidence accordingly. A denied write keeps the labels,
logs `kind=merge status=blocked` and posts the existing single marked evidence comment naming
PR, actor, checks and intended teardown. Do not misreport a conflict as a cron refusal.

Require GitHub `state == MERGED` **and** a usable `mergeCommit.oid` before teardown. For rebase
this is the landing tip, not necessarily the tested PR oid. Never substitute the old head,
`mergeCommitSha` or `sha=none`. If confirmation is incomplete, keep state retryable. An already
merged PR resumes confirmation and teardown without a second write or an open-PR cleanliness
check. Preserve order: close issue, add `factory:done`, then prune review/readiness and the
consumed gate through the orchestrator, mirror the card, store `merge_sha` and log the actual
SHA, checks and card outcome. Keep SHAs out of the monitor digest.

For this control plane only, the post-merge checkout refresh remains `git fetch origin`, switch
to the verified default and `git merge --ff-only origin/<default>`. This updates a local pointer;
it is not a PR merge or conflict repair. Stop on divergence or if HEAD, refreshed default and
landing tip disagree. Only then may the orchestrator sync merged bytes, verify the sync log and
run `--check`. Never rebase the control-plane checkout or install from a worker branch.

## 6. Acceptance tests for coding

Use offline fixtures, fake child launches and mocked `gh`; do not touch live jobs, skills or PRs.

- `tests/test_worker_lifecycle.py`, `tests/test_rerun_gate.py`, `tests/test_gate_forgery.py`:
  inspect argv and query files for each stage, both launch paths, orphan/empty retries, forced
  reruns, revisions, recheck and an extra coding specialty. Try a hostile override, spent notes,
  absent/invalid mappings and missing/stale skills. Assert safety text, ordering, identity,
  logging, scope, lock rollback, attempt accounting and no duplicate child.
- `tests/test_sync_runtime.py`, `tests/test_daily_review.py`: install from a disposable merged
  default into a fake home. Verify all declared roles, drift, refusal of branch-only content,
  untouched unrelated skills and live stores. Exercise old and new log rows, shared review
  mapping, multiple coding skills and unknown stages. Verify proposal evidence and boundaries.
- `tests/test_factory_scan_merge.py`: replace the positive squash assertion with exact rebase
  argv and checked head. Exercise stale/absent approvals, failed reads, threads, checks, disabled
  rebase, a head change during checks, write refusal, missing landing SHA and already-merged
  retry. Assert no fallback or early teardown and a landing SHA different from the PR head.
- Use disposable Git repositories with a bare origin and two clones. Advance main behind a
  stale tracking ref; prove a multi-commit branch rebases onto the fetched tip without a merge
  commit. Cover a resolved conflict, abort, failing tests, missing remote main, and a second
  writer advancing the PR after fetch. Assert the lease protects that writer, main never moves
  by factory push and no pre-rewrite result authorizes a merge.

Run `python -m unittest discover -s tests` with `PYTHONUTF8=1` and again with `PYTHONUTF8`
unset. Existing lifecycle, label precedence, gate, review read-budget and runtime authority
regressions must stay green. These are implementation criteria, not changes to production in
this spec commit.
