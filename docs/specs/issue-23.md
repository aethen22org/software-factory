# Spec — aethen22org/software-factory#23: Label and workflow fixes

Attempt 1, stage spec. Worktree `C:/github/wt-fsf-23`, branch
`factory-software-factory-23`, base `origin/main` `880cb3a`. Line numbers below were read
from that checkout (`scripts/factory-scan.py`, 1689 lines), not quoted from the triage.

Issue #23 is a bugfix on the control plane itself: labels are the state machine, so a label
that outlives the thing it described is a state error, not cosmetic debt.

## 1. What the code does today (verified, with two corrections to the triage)

`scripts/factory-scan.py`:

- `add_label(repo, num, label)` — `:306-308`, `gh issue edit --add-label`. **The only label
  writer.** No removal helper exists.
- Removals today are inline, three sites only: `:1576-1577` (merge teardown,
  `factory:review` + `factory:ready-to-merge`, after `factory:done`), `:1629-1630`
  (`stale-*->blocked`) and `:1637-1638` (`cap-*->blocked`) release the `factory:working-*`
  lock, plus `_forge_escalate()` `:1131-1134` strips forged approve/abort labels.
  Nothing removes `factory:awaiting-approval`, `factory:waiting-acceptance`,
  `factory:queued`, `factory:triage`, `factory:spec`, `factory:spec-approval`,
  `factory:coding`, `factory:review`, or any `factory:approve-*`.
- `scan_issues()` `:717-856` reads approvals via `issue_events_actor_label()` (`:383`) at
  `:745-753`, then emits `approve-triage->spec` (`:762-763`), `approve-spec->coding`
  (`:764-765`), `approve-merge->merge` (`:766-769`). The signal is consumed; the label stays.
  `work.append({...})` at `:852-855` carries `key/repo/number/phase/action/approved/signal/
  approval_meta/labels` — no prune plan.
- `main()` `:1598-1664` consumes the actions: spawns for `orphan-`/`empty-` (`:1603-1617`),
  runs `merge_stage()` inline (`:1618-1623`), releases locks for `stale`/`cap`
  (`:1624-1643`), and cleans worktrees for `collect-*`/`abort` (`:1644-1665`). Only
  `save_ledger(led)` at `:1666-1667` — no label pruning anywhere after a spawn succeeds.
- `phase_from_labels()` `:344-380` orders precedence: lock > terminal > escalated >
  `ready-to-merge` > review > coding > spec-approval > spec > awaiting-approval > triage >
  waiting-acceptance > queued (`:352-379`). `factory:ready-to-merge` outranks the stage
  labels deliberately (#13 s2, comment at `:358-361`).
- **Correction to the triage (C6 evidence):** `scan_issues()` calls
  `gh api --paginate repos/{repo}/issues` at `:722-723` with **no** `state` parameter, and
  GitHub's REST default is `state=open`. Measured on this repo: default listing → 1 open
  issue; `?state=all` → 22 closed + 1 open. So closed issues never re-resolve to a live
  phase today; the defect is not a re-queue but a **ledger entry that outlives a closed
  issue** (`merge_stage()` `:1579` sets `phase=terminal` and never pops the key;
  `C:/github/software-factory/state/ledger.json` holds 12 entries, ~10 terminal/blocked).
  The purge must therefore do its own `state=all` read (C6).
- `factory:ready-to-merge` is **never added by the scan**: defined `:128`, read `:362`,
  removed `:1577`, and named in the refused-write evidence comment `:1562`. Workers add it.
  There is no mergeability read anywhere: `pr_for_issue()` `:1393-1410` returns
  `number,state,headRefName` only; `pr_checks()` `:1425-1435`; `open_threads()` `:1438+`
  (delivered by #20/#22) counts unresolved inline threads via
  `gh api repos/<repo>/pulls/<pr>/comments`; `stage_delivered()` `:1173-1213` returns
  `True` unconditionally for review/adversary/merge (`:1177-1178`). Verified against real
  gh: `gh pr view <pr> --json mergeable,mergeStateStatus` works (PR #22 returns
  `{"mergeable":"UNKNOWN","mergeStateStatus":"UNKNOWN","state":"MERGED"}`) — and
  `reviewThreads` is not a `pr view` field, so it stays unusable (#20).
- `config.yaml:63` declares `max_review_turns: 3`; **no script reads it** (prose-only
  enforcement in `references/control-plane.md` and `docs/HOWTO.md`). Per-stage counters:
  `stage_attempt()` `:1049-1059` / `next_attempt()` `:1062-1063`, recorded by
  `spawn_stage_worker()` `:1287-1292` as `<stage>_attempt`, with `attempt_pids`
  `:1285-1286` and `run_started_at` `:1292`.
- In-flight stage derivation splits on `-`: `scan_issues()` `:784`
  (`stage = phase.split("-")[0]`) and `main()` `:1647` (`item["action"].split("-")[1]`).
  A multi-word stage (`review-recheck`) reads as `review` there — C5 must fix that, not
  just add a label.
- `load_ledger()` `:263-269`, `save_ledger()` `:272-276` (tmp file + `os.replace`, atomic).
  The digest is `sorted(lines + issue_lines + proj_lines)` printed at `:1594-1595`: no
  timestamps, byte-stable, and `digest_sha` (`:1680`) is what the cron tick compares.

## 2. C1 — `remove_label()` helper

Mirror `add_label()` in shape and in approval-gate compatibility (porcelain `gh`, never raw
`gh api` PUT/DELETE, which cron approval mode refuses):

```python
def remove_label(repo, num, label):
    """Porcelain, not raw REST: gh issue edit removes labels. Idempotent — a label that is
    not present is reported as already-gone, never as a failure (#23 C1)."""
    return run(["gh", "issue", "edit", str(num), "--repo", repo, "--remove-label", label])
```

- Same return contract as `add_label()`: `(ok, msg)` from `run()`.
- Callers check the current label set first (`label in labels`); the helper itself never
  swallows a failure.
- Batch variant `remove_labels(repo, num, labels)` issues **one** `gh issue edit` with
  repeated `--remove-label` flags (the shape already used at `:1576-1577`), so a prune costs
  one write. It returns `(ok, msg)` and the caller logs per label.
- Failure path: `log_progress({"kind":"prune","item":key,"stage":stage,"status":"fail",
  "worker":"none","error":"remove <label>: <msg>"})` plus a stderr line. **Never** a digest
  line (C6 byte-stability) and never a silent `except`. A failed prune leaves state intact and
  is retried by the next tick — pruning is idempotent, so retrying is safe.

Acceptance: `remove_label` is the single removal primitive; the three inline `gh ...
--remove-label` calls at `:1576`, `:1629`, `:1637` and `_forge_escalate` `:1132` route
through it. No new `gh api` label write exists anywhere.

## 3. C2 — consumed approval pruning

Prune only **after the consuming stage's write actually succeeded**, and never on a
failed/refused path.

| Signal | Pruned | Only when |
|---|---|---|
| `factory:approve-triage` | after the spec spawn succeeded | `spawn_stage_worker()` returned `True` for `approve-triage->spec` |
| `factory:approve-spec` | after the coding spawn succeeded | `spawn_stage_worker()` returned `True` for `approve-spec->coding` |
| `factory:approve-merge` | after `state == MERGED` is confirmed | `merge_stage()` past `:1568-1571`, i.e. the same point that adds `factory:done` |

Implementation: `scan_issues()` attaches a prune plan to the work item
(`work.append({... "prune": [...]})` at `:852-855`), and `main()` applies it **after** the
spawn/merge returns ok:

```python
def prune_consumed(cfg, item, led):
    """Drop gate labels this tick's successful transition consumed. Truth stays in the
    events: pruning must not weaken the #7 forge guard (#23 C2)."""
    keep = set(cfg.get("keep_labels", []) or [])
    targets = [l for l in (item.get("prune") or []) if l not in keep and l in (item.get("labels") or [])]
    if not targets:
        return True, "nothing to prune"
    ok, msg = remove_labels(item["repo"], item["number"], targets)
    ...
```

- `merge_stage()` prunes `factory:approve-merge` inside the confirmed-MERGED block only
  (`:1568-1571` passed), together with the existing teardown removals; the refused-write path
  (`:1555-1566`) and the not-confirmed path (`:1569-1571`) change **no** labels, exactly as
  today, so `await-merge` stays retryable (#13 s3/s5).
- Gate truth unchanged: `merge_gate()` (`:1330-1390`) and `issue_events_actor_label()`
  (`:383+`) keep reading paginated `labeled` events with case-folded actor
  (`same_login()` `:303`) and the no-bot-comment-at-or-after ordering (`:1387`). Events
  persist after an `unlabeled`, so a pruned approval is still verifiable by history.
- The present-label check at `:1553` (`if approve_label not in labels`) stays as-is: after
  pruning, `merge_gate()` falls back to the exact owner **comment** path, which is the
  intended behaviour for "approval already consumed but merge not yet done". Do not delete
  that guard (explicit non-goal).
- Ordering within a tick: prune happens **after** the forge assertion (`:807-822`), so a
  forged label is stripped by `_forge_escalate()` first and never pruned as if consumed.

Acceptance: with a stub gh, a successful `approve-triage->spec` spawn removes
`factory:approve-triage` and a failed spawn removes nothing; a refused `gh pr merge` leaves
`factory:approve-merge`, `factory:ready-to-merge` and `factory:review` all present; a
confirmed merge removes all three; and in every case `merge_gate()` still verifies the
approval from `events` (assert it returns `True` after the label is gone when the owner
comment exists, `False` when only a bot comment postdates it).

## 4. C3 — superseded label pruning on transition

Drop the label that describes where the item *was* when it moves to where it *is*:

| Transition | Drop | Keep |
|---|---|---|
| `kickoff->triage` / `start-triage` | `factory:queued`, `factory:waiting-acceptance` | typology, `complexity-*` |
| `approve-triage->spec` | `factory:awaiting-approval`, `factory:triage`, `factory:approve-triage` | typology, `complexity-*` |
| `approve-spec->coding` | `factory:spec-approval`, `factory:spec`, `factory:approve-spec` | typology, `complexity-*`, `factory:review` only once review starts |
| `coding` delivered (worker adds `factory:review`) | nothing extra by the scan | `factory:review` |
| any spawn | the active `factory:working-*` lock | lock stays until collect/stale/cap |

Invariants: `enhancement`, `bugfix`, `complexity-*`, `factory:done`, `factory:blocked`,
`factory:escalated`, and the current `factory:working-*` lock are **never** pruned. Declare
that in `config.yaml` as `keep_labels:` so the rule is data, not a hardcoded list the next
worker can widen:

```yaml
keep_labels: [enhancement, bugfix, factory:done, factory:blocked, factory:escalated]
# complexity-* is kept by prefix, checked separately (config.yaml:63 area, #23 C3)
```

Prefix rule in `prune_consumed()`: never drop a name starting with `complexity-`, and never
drop a name starting with `factory:working-` unless the item's own lock is being released by
the stale/cap path (`:1629`, `:1637` — those keep their behaviour).

Why this matters beyond tidiness: a leftover `factory:approve-*` with no lock re-reads
`approved[stage] = True` at `:749-753` and can re-spawn a stage that already ran when the
worker's own stage label is missing (e.g. an orphaned spec that never labelled). Pruning
makes the label set the single, minimal truth.

Acceptance: after each transition the label set equals the target set above; typology,
complexity, `factory:done` and any live lock survive; `phase_from_labels()` resolves the
same phase before and after a prune while the lock is held (lock wins at `:352`).

## 5. C4 — `factory:ready-to-merge` is a gate, not a claim

New read-only mergeability transport, real gh field names only:

```python
def pr_mergeability(cfg, repo, pr):
    """-> (ok, mergeable, merge_state). gh pr view --json mergeable,mergeStateStatus.
    Unreadable reads fail CLOSED: no ready-to-merge, and never a merge (#23 C4)."""
    ok, data = run(["gh", "pr", "view", str(pr), "--repo", repo,
                    "--json", "mergeable,mergeStateStatus"])
    if not ok or not isinstance(data, dict):
        return False, None, None
    return True, str(data.get("mergeable") or ""), str(data.get("mergeStateStatus") or "")
```

```python
def ready_to_merge(cfg, repo, num, labels, entry, pr=None, threads=None):
    """-> (ok, add, reason). Add factory:ready-to-merge ONLY when the adversary delivered,
    the PR is MERGEABLE with mergeStateStatus CLEAN, and open_threads() == 0."""
```

Called from `_review_gate()` (`scripts/factory-scan.py:1777`) at `:1821`, which `scan_issues()`
reaches only for items in phase `review` (`elif phase == "review":`, `:864`). There is no
`review-recheck` phase and no `await-merge` re-check (#23 F3/F6): the recheck stage is visible
only as its lock `factory:working-review-recheck`, which `phase_from_labels()` (`:411`, generic
lock rule `:418-420`) reads as `review-recheck-in-flight` and hands to the in-flight path; an
item already carrying `factory:ready-to-merge` never re-enters the gate. Bounded cost: three gh
reads per review item — `pr_for_issue()` (`:1626`, used `:1790`), `thread_report()` (`:1671`,
used `:1796`: one comments read yields the count and the ids) and `pr_mergeability()` — because
`ready_to_merge()` (`:1741`) is handed the pr/threads it would otherwise re-read. Never for
queued/triage/spec items.

- `add` → `add_label(repo, num, READY_TO_MERGE)` (single writer, `:306`), once per
  transition (guarded by `READY_TO_MERGE not in labels`).
- `mergeable == "DIRTY"` or `mergeStateStatus == "BLOCKED"`/`"BEHIND"`/`"UNKNOWN"` → **no
  label**, item keeps waiting: adversary in flight stays in flight, adversary delivered with
  open threads spawns the recheck (C5), dirty-with-no-threads stays `review`.
- Unreadable read → no label, `log_progress({"kind":"ready-check","status":"fail", ...})`,
  stderr line only. Fail-closed: never guess clean.
- `mergeable == "MERGEABLE"` but `open_threads()` unreadable → no label (`open_threads()`
  already fails closed; keep that direction, over-count never merges).

Rule change for workers (docs, not code): review and adversary workers **must not** add
`factory:ready-to-merge`; the tick owns it. Update `skills/software-factory/SKILL.md`
(Stages 4-5 and the precedence bullet), `skills/software-factory/references/control-plane.md`
(label inventory + phase→action table) and `docs/HOWTO.md`, and add the same sentence to the
stage prompt template in `spawn_stage_worker()`'s `base`/`label_policy` block (`:1263-1273`)
so unattended workers are told, not just documented.

Acceptance (stub gh): `mergeable=DIRTY` + adversary delivered + 0 threads → label absent and
digest says waiting; `mergeStateStatus=BLOCKED` → absent; `MERGEABLE`/`CLEAN` + adversary
delivered + 0 threads → label added exactly once; unreadable `pr view` → absent, `status=fail`
logged, no crash.

## 6. C5 — reviewer recheck after adversary delivery

New stage `review-recheck`, spawned when the adversary defends findings (threads still open
after the adversary delivered), with its own counter so a long review does not burn the
rebuttal budget.

- `config.yaml`: add `review-recheck: factory:working-review-recheck` to `working_labels`
  (`:56-61`), and keep `max_review_turns: 3` (`:63`) — now actually read:
  `int(cfg.get("max_review_turns", 3))`.
- **SUPERSEDED (#23 adversary F3 — not delivered).** This bullet asked for a
  `factory:review-recheck` precedence branch between `READY_TO_MERGE` and `REVIEW_LABEL`; nothing
  ever wrote that label, so the branch was unread and was removed. `phase_from_labels()`
  (`scripts/factory-scan.py:411`) has no `factory:review-recheck` slot: `READY_TO_MERGE` ->
  `await-merge` (`:429-430`), then `REVIEW_LABEL` -> `review` (`:436-437`), with the F3 note at
  `:431-435`. A leftover `factory:review-recheck` reads as plain `review`. Authoritative text:
  `skills/software-factory/references/control-plane.md:31` (label inventory) and `:51` (precedence).
- Fix the multi-word stage split: replace `phase.split("-")[0]` (`:784`, `:1648`) and
  `item["action"].split("-")[1]` (`:1604`, `:1647`) with
  `stage_from_phase(phase)` / `stage_from_action(action)` that strip the
  `-in-flight` / `collect-` / `orphan-` / `empty-` affixes and return the remainder verbatim,
  so `review-recheck` never collapses to `review`.
- `spawn_stage_worker(cfg, item, led)` (`:1216-1298`) gains an explicit stage:
  `stage = item.get("stage") or derived_from_action(item["action"])`. New action
  `adversary-delivered->recheck-review` carries `stage: "review-recheck"`, so the lock,
  prompt file `state/<safe>-review-recheck-<n>.prompt` and output
  `runs/<safe>-review-recheck-<n>.out` (`:1234-1235`) name the right stage.
- Independent counter: `review_recheck_attempt(entry)` via the existing `stage_attempt()`
  (`:1049`) with `stage="review-recheck"` — it reads `review_recheck_attempt`, which is
  separate from `review_attempt`. `next_attempt(entry, "review-recheck")` (`:1062`) drives
  the respawn of a *failed* recheck run under `MAX_STAGE_ATTEMPTS` (5), unchanged semantics.
- Rebuttal budget, keyed by finding, not by round: `entry["finding_rounds"]` maps the
  top-level inline comment id (thread identity, same as `open_threads()` `:1439-1443`) to the
  number of review/recheck rounds that re-raised it. Incremented at each recheck spawn for
  each still-open thread. Before spawning, read
  `limit = int(cfg.get("max_review_turns", 3))`; if a thread's round count exceeds `limit`,
  do **not** spawn: `_escalate_label(key, ESCALATED)` + a `PING_MARKER` comment naming the
  thread id and round count, and `log_progress({"kind":"review-turns","status":"escalated"})`.
  A new finding on a fresh thread gets a fresh budget (counter is per thread id, so extra
  rounds do not burn the 3-rebuttal budget — the triage risk).
- `stage_delivered()` (`:1173-1213`): add `review-recheck` to the always-delivered tuple
  alongside `review`/`adversary` (`:1177`) — its findings are PR review threads, same
  rationale, and a false respawn would double-post them.

Acceptance (stub gh): adversary delivered with 2 open threads → `review-recheck` spawned,
`review_recheck_attempt == 1` while `review_attempt` stays 1; a second round → 2, not 3; the
same thread id at round 4 (limit 3) → `factory:escalated` added, no spawn, `@aethen22` ping;
`factory:ready-to-merge` still outranks `review-recheck` in `phase_from_labels()`.

## 7. C6 — ledger purge for closed issues

```python
def purge_closed(cfg, led, closed_items):
    """Drop ledger entries whose issue is CLOSED and whose run is finished and collected.
    Never drops an entry holding a live pid or a lock (#23 C6). -> popped keys (sorted)."""
```

- Source of truth: a dedicated read, because the tick listing defaults to open (`:722-723`,
  measured above). `run(["gh", "api", "--paginate", f"repos/{repo}/issues?state=closed",
  "--jq", '[.[] | select(.pull_request == null) | {number, state}]'])`. Only keys present in
  `led` are examined — no listing of every closed issue per repo is turned into work.
- Pop conditions, all required: `state == "closed"`; `entry.get("lock")` is `None` and the
  issue carries no `factory:working-*` label; every recorded pid (`_candidate_pids()`,
  `:787`) probes `PROBE_DEAD` (`probe_pid()` `:495`; `PROBE_UNKNOWN` counts as alive, per
  the skill rule, so an unknown probe never purges); `run_out` is `None` or the run
  finished (`run_finished(entry)`); `entry["phase"]` in `("terminal", "blocked")`.
- Never pop: `duplicate_pid`/`kind=duplicate` records, `escalated`, `await-merge`, and any
  entry with `merge_sha` unset (a merge whose confirmation or teardown is incomplete must
  stay re-findable, #13 s3).
- Purge runs in `main()` right before `save_ledger()` (`:1666-1667`), and only pops when it
  actually removed something: `save_ledger(led)` fires on `popped` too.
- Byte-stability: purge results go to stderr + `log_progress({"kind":"ledger-purge",
  "item":key,...})`, **never** into the digest, so `digest_sha` (`:1680`) stays stable for
  an idle tick. `save_ledger()` keeps its atomic tmp+replace (`:272-276`) and
  `json.dump(..., indent=2)`; a load/save round-trip of the same dict must be byte-identical.

Acceptance: a closed issue with `phase=terminal`, no lock and dead pids is popped; an entry
with a live pid or a lock survives; an `await-merge` entry survives; `load_ledger()` after
`save_ledger()` equals the purged dict; an idle tick's digest is byte-identical before and
after a purge of zero keys.

## 8. C7 — tests

New `tests/test_label_lifecycle.py`, plus updates to `tests/test_phase_precedence.py` and
`tests/test_factory_scan_merge.py`. Stub gh fixtures must use only fields real gh supports
(`gh pr view --json` supports `mergeable`, `mergeStateStatus`, `state`, `mergeCommit`;
**not** `reviewThreads` — that is GraphQL-only and is exactly the #20 defect), and must assert
the **command shape** as well as the parsed value (same technique #20 used at
`tests/test_phase_precedence.py:58-85`).

1. `test_approve_triage_pruned_only_after_spawn_ok` / `..._not_after_spawn_fail` (C2).
2. `test_approve_spec_pruned_only_after_coding_spawn_ok` (C2).
3. `test_approve_merge_pruned_only_after_state_merged` and
   `test_refused_merge_write_keeps_labels_retryable` (C2 + #13 s3).
4. `test_gate_still_verifies_from_events_after_prune` — after `factory:approve-merge` is gone,
   `merge_gate()` returns `True` from the owner comment path and `False` when a bot-marked
   comment postdates the approval (#7 guard preserved).
5. `test_superseded_labels_dropped_on_transition` — queued/triage/spec/spec-approval/coding
   drop; typology, `complexity-*`, `factory:done`, `factory:escalated`, live lock survive (C3).
6. `test_ready_to_merge_requires_clean_and_adversary` — DIRTY → no label; BLOCKED → no label;
   MERGEABLE/CLEAN + adversary delivered + 0 threads → added once; unreadable → no label,
   fail logged (C4).
7. `test_recheck_counter_independent_of_review_attempt` and
   `test_same_finding_past_max_review_turns_escalates` (C5), including
   `stage_from_phase("review-recheck-in-flight") == "review-recheck"`.
8. `test_ready_to_merge_outranks_review_recheck` (C5, #13 ordering preserved).
9. `test_ledger_purge_skips_live_pid_and_lock` / `test_ledger_purge_removes_closed_terminal`
   / `test_digest_byte_stable_across_purge` (C6).
10. `test_remove_label_is_porcelain` — command is `gh issue edit ... --remove-label`, no
    `gh api` mutation (C1).

Run: `PYTHONUTF8=1 python -m unittest discover -s tests` and the same with the env unset
(pytest is not installed). This tick's main is 161 tests OK, skipped=3; the suite must stay
green with the new file added.

## 9. Risks

1. **Pruning the wrong label breaks a gate.** `merge_gate()` requires
   `factory:approve-merge` present (`:1553`); pruning before `state == MERGED` would make
   `await-merge` retry unreachable. Mitigated by C2's ordering (prune only after the
   confirmed write) and test 3.
2. **Forge guard (#7).** Approvals are verified from `labeled` events, which survive an
   `unlabeled`; the present-label check stays as a secondary condition, and a bare present
   label is never owner evidence. Test 4 pins this.
3. **A shared recheck counter caps legitimate long reviews** (`MAX_STAGE_ATTEMPTS = 5`). C5
   separates respawn attempts from per-thread rebuttal rounds.
4. **Precedence regressions.** `review-recheck` is inserted only between
   `ready-to-merge` and `review` (`:362-365`); nothing else moves. Tests 8 and
   `tests/test_phase_precedence.py` guard #13.
5. **Multi-word stage split** (`phase.split("-")[0]`) silently mis-collects
   `review-recheck` as `review`, releasing the wrong lock. Fixed by `stage_from_phase()`;
   test 7.
6. **Purging a live entry** loses `run_out` and the pid trail for a finished-but-uncollected
   stage, or hides a partially torn-down merge. C6's four conditions plus the `merge_sha`
   guard; test 9.
7. **Digest churn.** Prune/purge/ready-check reporting must stay out of the digest or every
   tick looks changed and burns tokens. C6/C4 send these to stderr + job log only.
8. **Tool cost per tick.** C4 adds three gh reads for review-phase items only; bounded, and
   no item in queued/triage/spec gets a PR read.

## 10. Explicit non-goals (forbidden in this change)

- Rewriting `merge_gate()` semantics (`:1330-1390`) — reuse it; only C2's post-merge prune
  touches the label set.
- Changing the #7 forge guard (`issue_events_actor_label()` `:383+`,
  `forged_labels_in_window()` `:1082-1124`, `_forge_escalate()` `:1127-1144`).
- Phase precedence beyond inserting `review-recheck` (#13 owns that ordering).
- Config discovery (#10/#19) and `resolve_locations()` (`:107-119`).
- UTC stamping and `stage_delivered()` tolerance (#16/#21) — `utc_now()` `:1147` and
  `_utc()` `:1153+` stay as delivered.
- New `open_threads()` / `merge_sha()` transports (#20/#22) — reuse them verbatim; do not
  reintroduce `reviewThreads` or `mergeCommitSha`.
- No new CI, no repo creation, no Projects v2 schema change, no `factory:approve-*` or
  `factory:abort` label write by this worker.
