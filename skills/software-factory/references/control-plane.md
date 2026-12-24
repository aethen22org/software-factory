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
| `max_review_turns` | reviewer turns per thread before escalation (3) — read by `factory-scan.py` (#23 C5) |
| `keep_labels` | labels a transition never prunes (#23 C3); `complexity-*` and a live `factory:working-*` are kept by prefix too |
| `stale_working_minutes` | lock age before an item is marked blocked (40) |
| `worker.coding` / `worker.routing` / `worker.small_task` | Codex, GPT-when-tokens-else-Strata, Strata subagent |

## Label inventory (all 28 exist in every watched repo)

Work type: `enhancement`, `bugfix` — complexity: `complexity-low`, `complexity-medium`, `complexity-high`.
Phase: `factory:queued`, `factory:waiting-acceptance`, `factory:triage`, `factory:awaiting-approval`, `factory:spec`, `factory:spec-approval`, `factory:coding`, `factory:review`, `factory:review-recheck`, `factory:escalated`, `factory:ready-to-merge`, `factory:done`, `factory:blocked`.
`factory:ready-to-merge` is added by the **tick only** (#23 C4): adversary delivered + `mergeable=MERGEABLE` + `mergeStateStatus=CLEAN` + `open_threads()==0`. Workers never add it.
Locks: `factory:working-triage`, `factory:working-spec`, `factory:working-coding`, `factory:working-review`, `factory:working-adversary`, `factory:working-review-recheck`.
Gates (you only): `factory:approve-triage`, `factory:approve-spec`, `factory:approve-merge`, `factory:revise-triage`, `factory:revise-spec`, `factory:abort`.

## Normative label precedence (`phase_from_labels`)

The most advanced state present wins, evaluated top-down. `factory:ready-to-merge` outranks
`factory:review` and `factory:coding` (#13): stage labels say where the build has been, never
what the item waits for, and they are never removed — without this order `await-merge`, and
therefore `approve-merge->merge`, was unreachable while `factory:review` stayed on the issue.

1. `factory:working-*` → `<stage>-in-flight` (a lock beats everything, including `ready-to-merge`)
2. `factory:done` / `factory:blocked` → `terminal`
3. `factory:escalated` → `escalated`
4. `factory:ready-to-merge` → `await-merge`
5. `factory:review-recheck` → `review-recheck` (#23 C5 — inserted here, nothing else moves)
6. `factory:review` → `review`, `factory:coding` → `coding`, `factory:spec-approval` →
   `await-spec-approval`, `factory:spec` → `spec`, `factory:awaiting-approval` →
   `await-triage-approval`, `factory:triage` → `triage`, `factory:waiting-acceptance` →
   `await-owner-acceptance`, `factory:queued` → `queued`, none → `untracked`

Only `factory:review-recheck` / `review-recheck-in-flight` and the action
`adversary-delivered->recheck-review` were added (#23 C5); no other name or order changed.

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
| `await-merge` + your `factory:approve-merge` (actor-verified) or the exact comment | `approve-merge->merge` — reachable because `ready-to-merge` outranks `factory:review`/`factory:coding` |
| `review` / `review-recheck` + adversary delivered + 0 open threads + `MERGEABLE`/`CLEAN` | `none`; the tick adds `factory:ready-to-merge` once (#23 C4) |
| `review` / `review-recheck` + adversary delivered + open threads | `adversary-delivered->recheck-review` (stage `review-recheck`); past `max_review_turns` for a thread id → `review-turns->escalated`, no spawn (#23 C5) |
| unreadable mergeability / thread read | `none`, `kind=ready-check status=fail` in the job log + stderr — fails closed, never labels (#23 C4) |
| any phase + your `factory:abort` | `abort` |
| `*-in-flight` (working label) | `none`; `stale-<stage>->factory:blocked` when the run is older than `stale_working_minutes` |
| `terminal` (`factory:done` / `factory:blocked`) | `none` |

Projects cards map Status → phase: `Backlog→queued`, `Triage→triage`, `Approved→approved`, `Building→coding`, `Review→review`, `Done→terminal`. Only `DRAFT_ISSUE` cards created by the gate owner in `Backlog` produce work (`triage-new-repo`); cards linked to issues are handled by the issue pipeline.

## Merge stage rules (`merge_stage`, orchestrator only)

`approve-merge->merge` is never a detached worker: there is no `factory:working-merge` lock and
`spawn_stage_worker()` derives stages only from `orphan-`/`empty-`. A refused write is reported,
never rerouted through a child.

Steps, strictly in order (#13 s3/s5): re-verify the gate → find the PR by branch (`--state all`,
so a merge whose confirmation or teardown failed is retried instead of reporting "no open PR") →
read checks → read unresolved review threads → `gh pr merge --squash` (skipped when the PR is
already `MERGED`) → confirm `state == MERGED` → close the issue → add `factory:done` → **only
then** remove `factory:review`, `factory:ready-to-merge` and the consumed `factory:approve-merge`
(one porcelain `gh issue edit`, `remove_labels()` — the single removal primitive, #23 C1/C2) →
mirror the linked Projects card →
log `kind=merge` with `merged pr=<n> sha=<mergeCommitSha>; checks=<none-reported|pass>;
card=<done|none>` (`sha=none` when the sha is unreadable). The sha also goes into the ledger as
`merge_sha`; it never enters the digest. Swapping the last two would leave a merged item
`untracked` and re-queued into triage; leaving the labels (blocked path) keeps `await-merge`, so
the next tick re-requests the same merge.

Gate re-verification: `factory:approve-merge` present on the issue AND a `labeled` event whose
actor is the gate owner (case-folded), or an exact non-bot owner comment whose first non-empty
line is the approve phrase; newest signal wins; trusted only when **no** bot-marked comment
postdates the signal. The signal must carry a parseable timestamp (`created_at`, falling back to
`updated_at`): with no timestamp the ordering is unverifiable and the gate returns
`approval signal has no timestamp; ordering unverifiable` rather than trusting the approval.
Events and comments are read with `gh api --paginate` through
`gh_json_pages()` (`json.JSONDecoder().raw_decode` per document) — `gh --paginate` concatenates
one JSON document per page, `json.loads` on the whole body fails, `run()` falls back to the raw
string, and the `isinstance(data, list)` guard would silently drop a page-2 approval.

No-CI rule: this repo configures no CI, so `gh pr checks` exits non-zero with "no checks
reported". That counts as green and must be logged as `checks=none-reported`; a real failing
check blocks the merge.

Cron approval mode: `gh pr merge` is refused. The orchestrator performs the reads, posts one
bot-marked (`<!-- factory-bot -->`) evidence comment naming the PR, the gate actor, the checks
result and the intended teardown, logs `kind=merge status=blocked`, and leaves every label
intact. Open review threads → `factory:escalated`, labels kept.

## Files the runtime actually uses

- `$HERMES_HOME/scripts/factory-scan.py` — cron script + monitor
- `$HERMES_HOME/scripts/daily-review.py` — daily job script
- `$HERMES_HOME/skills/software-factory/SKILL.md` — loaded by both jobs
- repo `state/ledger.json`, `state/pending.json`, `state/daily-report.json`, `runs/` — gitignored
- repo `logs/progress.jsonl` — committed by the daily job
