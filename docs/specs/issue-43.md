# Spec — aethen22org/software-factory#43: the adversary can report delivery without fixing anything

Attempt 1, stage spec. Worktree `C:/github/wt-fsf-43`, branch
`factory-software-factory-43`, base `origin/main` `96133cf` ("Require fresh PR comments for
adversary and review-recheck delivery", #41). Line numbers below were read from that checkout
(`scripts/factory-scan.py`, 2528 lines; `scripts/repair-pr.py`, 166 lines, present only on
`origin/factory-software-factory-40`), not quoted from the triage.

## 1. What the code does today (verified at 96133cf)

`scripts/factory-scan.py`:

- `stage_delivered()` `:1499-1552`, adversary/review-recheck branch `:1504-1523`: after the
  #41 fix it needs a PR comment with `created_at >= run_started_at`, and returns `True` on the
  **first such comment**, whatever it says (`:1519-1523`). A rebuttal that
  reads "ACCEPTED, NOT FIXED" is fresh, so it is delivery. That is why #40's adversary attempts
  2 and 3 were collected `status=ok` while F2/F3/F5 stayed unfixed.
- `_thread_snapshot()` `:2005-2033` folds thread ids out of `repos/<repo>/pulls/<pr>/comments`
  (top-level inline review comments; replies fold into their parent). `open_threads()`
  `:2042-2047` returns `len(ids)`; `thread_ids()` `:2050-2054` is the same read.
  Review attempt 1 on PR #42 posted ONE whole-PR `COMMENTED` review (id 6514342978) with **zero
  inline comments**, so `ids == []`: the adversary-delivered -> recheck transition never fires
  and `max_review_turns` (`config.yaml:98`) escalation is unreachable.
- `ready_to_merge()` `:2073-2107` gates on delivery (`:2101`), mergeability (`:2103`) and thread
  count (`:2105`) — nothing binds readiness to a per-finding verdict, so readiness is reachable
  as soon as a fresh rebuttal comment exists.
- `spawn_stage_worker()` `:1766-1840`: the scope sentence `:1799-1800` literally says "Deliver
  only that part; leave the remainder for the next attempt, and say so in your report." The
  generic base prompt `:1825-1831` has no verdict requirement at all.
- `MAX_STAGE_ATTEMPTS = 5` is a module constant `:1146`, consumed at `:968`
  (`cap-<stage>->factory:blocked`) and `:1780` (spawn refusal). Config has no key for it.
- `run_budget()` `:164-172` reads top-level `run_budget_overrides` then `run_budget`
  (`config.yaml:114-119`: spec 900, coding 1500, review 600, adversary 1500). #36 established
  that `--run-budget` is advisory for detached workers, so raising it is mitigation, not a fix.

PR state, read live: #42 (`factory-software-factory-40`, remote head `6306278`) is
`mergeable=CONFLICTING`, `mergeStateStatus=DIRTY` against `origin/main` `96133cf`, with no
checks reported. `scripts/repair-pr.py` exists only on that branch (added by `6129385`), and its
`start` path refuses a branch that already contains the base:
`require(count and git("merge-base", h, b) != b, "no repair needed")` (`:109`).

## 2. C1 — Verdict contract (adversary and review-recheck)

Both stages must post one bot-marked report whose last line is `<!-- factory-bot -->`
(`BOT_MARKER`, `:153`), carrying machine-readable lines in this exact shape, one per finding id:

```
Factory findings: F1 scripts/factory-scan.py:2056 F2 scripts/factory-scan.py:2073
Factory verdict: F1 fixed
Factory verdict: F2 withdrawn
Factory head: 4f2a1c9d0e7b3a6c8d1f5b2a9c0e7d3b6f8a1c2d
```

Parsing rules (new helper `verdict_report(comments_or_reviews)`):

- Only bodies that pass the existing report discipline (`_revision_report()` `:1555-1568`: ends
  with the marker, no `PING_MARKER`, last line not a quote block) are parsed, so an owner or a
  quoting comment cannot forge a verdict.
- `^Factory verdict:\s*([A-Za-z0-9_-]+)\s+(fixed|withdrawn|deferred)$`, verdict word
  case-insensitive, one verdict per id; a later report may supersede an earlier verdict for the
  same id (last wins), never a partial re-list.
- Terminal verdicts are `fixed` and `withdrawn`. `deferred` is explicitly non-terminal.
- `Factory head:` is required whenever any verdict is `fixed`.

Delivery (`stage_delivered()`, adversary/review-recheck branch) becomes:

1. freshness unchanged: a parsed report from this attempt needs `created_at >= started` with
   `_utc()` semantics (`:1488` `_future_start`, #16 C2);
2. **zero `deferred` verdicts**;
3. every `fixed` has **push proof**: the ledger records `spawn_head` — the remote head of the
   item branch, read once at spawn with `git ls-remote origin refs/heads/<branch>` before
   `Popen` (`:1836-1840`, added to the `entry.update()` block at `:1850`) — and delivery requires
   the current remote head `!= spawn_head`, the report's `Factory head:` equals it, and
   `git merge-base --is-ancestor spawn_head <remote head>` (a descendant, not a rewrite);
4. every finding id still open (`open_threads()` / the fold of C3) must be covered by a verdict;
   a report that omits ids is **not** delivery;
5. fail-open preserved for *unreadable* evidence only: transport failure, non-list payload,
   missing branch/PR, missing or unparseable `run_started_at`, or a future stamp -> `True`
   (collect), exactly as `:1507-1515` does today. Positively parsed evidence of deferral or
   omission is a decision, not a read failure -> `False`.
6. a non-descendant remote head (a rewrite of a worker branch mid-stage) is a policy violation:
   log `kind=head-rewrite status=fail` (stderr only, never in the digest) and escalate — never
   collect, never merge.

Consequences: `deferred`, missing ids, or a `fixed` without push proof all read
`empty-<stage>->respawn` (`:950-978`, `:2386-2391`), never `collect-<stage>`, so no
`status=ok` job-log line and no readiness for an unfixed finding.

## 3. C2 — Readiness binds to verdicts

`ready_to_merge()` keeps its `(ok, add, reason)` shape and its fail-closed `fail()` path
(`:2080-2085`). Add, after the delivery check (`:2101`) and before mergeability, the verdict
check: refuse (`True, False, "pr=<n> findings unfixed: F2,F5"`) while any open finding lacks a
terminal verdict or any verdict is `deferred`. Reason strings carry ids only — no timestamps, no
shas — so the monitor digest stays byte-stable.

Read budget (#23 F4): verdicts and finding ids come from the snapshot the gate already holds —
the single `repos/<repo>/pulls/<pr>/comments` read (`_thread_snapshot()` `:2005-2033`) and, for
findings carried in review bodies (§4), one paginated `repos/<repo>/pulls/<pr>/reviews` read.
Endpoint-singleton rules that must hold:

- `/pulls/<pr>/comments` read **at most once** per tick, and the same snapshot feeds thread
  ids, delivery and verdict replies;
- `/pulls/<pr>/reviews` read at most once per tick;
- `pr view --json mergeable,mergeStateStatus` (`:2057-2064`) is issued only on the ready path,
  i.e. after verdicts are terminal and threads are zero, so a tick that cannot be ready costs no
  mergeability read;
- when the ledger already carries `pr` (merge teardown stores it, `:2355`), `pr_for_issue()`
  (`:1957-1975`) is skipped, keeping a ready tick at three reads.

Unreadable reads stay fail-closed: `open_threads()` and `thread_report()` never return a zero
count from a failed read (`:2020-2023`), and `ready_to_merge()` never adds the label on an
unreadable verdict source.

## 4. C3 — Finding structure and the transport that actually works

The runner cannot create inline review comments: `gh api` POST/PUT/DELETE is refused in cron
approval mode, and no gh porcelain verb writes an inline comment (`gh pr review --comment`
publishes a review body, not per-line threads — `#39` already treats a `COMMENTED` review as no
new comment, `:1516-1518`). So this PR does **not** invent that write.

Transport, in cron mode (porcelain only):

- Review / recheck: `gh pr review <pr> --repo <repo> --comment --body-file <file>` whose body
  ends with `<!-- factory-bot -->` and contains a structured findings block —
  `Factory findings: <id> <path>:<line>` plus the prose finding per id. One block per attempt;
  a recheck re-lists only the ids assigned to it.
- Adversary: same review transport for its report, plus inline replies in existing threads when
  real inline threads exist (owner-authored or a future relaxed mode).

Fold (scan side, new `_finding_ids(cfg, repo, pr, snapshot)`): finding identity is the union of
(a) top-level inline comment ids from `/pulls/<pr>/comments` (unchanged semantics, `:2024-2033`,
including the synthetic `unattributed-<n>` keys) and (b) ids declared in
`Factory findings:` lines of bot-marked bodies in `/pulls/<pr>/reviews`, minus ids with a
terminal verdict (`fixed` with push proof, or `withdrawn`) parsed from either source.
`open_threads()` stays `len(union)`; an id we cannot attribute still counts (over-count only —
the direction that escalates to the gate owner instead of merging, `:2012-2016`). Under-count is
never acceptable: dropping review-body findings would merge unfixed work.

Because findings now have identity, the per-thread turn budget becomes reachable: `_review_gate`
(`:2110-2125`) counts re-raised ids against `max_review_turns` and escalates with
`@aethen22` at the limit (`#23 C5`) instead of spawning forever. Workers keep writing no label:
`factory:ready-to-merge` remains tick-computed (`:1822-1824`, `#23 C4`).

## 5. C4 — Prompt wording

In `spawn_stage_worker()`, replace the scope sentence at `:1799-1800`:

```python
notes += (f"\nScope this attempt to exactly: {scope}. Deliver every finding in that scope in "
          f"this attempt. Deferring part of it is a FAILED delivery: post "
          f"`Factory verdict: <id> deferred` only when you are blocked, and the tick will "
          f"respawn rather than collect it.")
```

Keep the optional scope text and the guard that suppresses it for revise/approve actions
(`:1796-1798`). In the generic base prompt (`:1825-1831`), add the C1 requirement for
`adversary`/`review-recheck`: verdict line per finding id, `Factory head:` when anything is
fixed, and no delivery claim without a pushed head. The `review` prompt gains the
`Factory findings:` block from §4. No other prompt text changes.

## 6. C5 — Config-driven budgets and attempt cap

`config.yaml` (flat keys only — `parse_config()` `:326` flattens nested maps, which is why
`run_budget_overrides` sits top-level, `config.yaml:111-113`):

```yaml
run_budget_overrides:
  spec: 900
  coding: 1800
  review: 900
  adversary: 2400
max_stage_attempts: 8      # replaces the hardcoded 5; 5 is the fallback when absent/invalid
```

- `run_budget()` `:164-172` unchanged in shape; it already resolves overrides first.
- New `max_attempts(cfg)` returning `int(cfg.get("max_stage_attempts") or MAX_STAGE_ATTEMPTS)`,
  non-positive or non-numeric falling back to 5. Used at `:968` (cap action) and `:1780`
  (spawn refusal) instead of the module constant. `MAX_STAGE_ATTEMPTS = 5` (`:1146`) stays as
  the documented default so a config without the key behaves exactly as today.
- `next_attempt()` (`:1264-1265`) stays pure (`stage_attempt + 1`); the cap is a caller-side
  comparison so `stage_attempt()` semantics and the legacy `run_attempt` rule (`:1255-1261`) are
  untouched.
- Budget raises are mitigation only: #36 proved `--run-budget` is not enforced for detached
  workers, so the real backstop is C1 + the configurable cap.

## 7. C6 — #40 landing recovery (PR #42, rebase-only)

PR #42 must land on `origin/main` `96133cf` without weakening the control-plane rules.

- `scripts/repair-pr.py` is not on main yet, so the repair runs **from the #42 branch's own
  worktree**, where the tool exists:
  `python scripts/repair-pr.py start aethen22org/software-factory 40 42 -- <approved test argv>`.
  The approved test argv is pinned in the record at `start` (commit `739346a`) and re-checked on
  `continue` (`require(state.get("tests") == list(tests))`).
- The tool refuses an up-to-date branch (`:109`) and refuses an unfinished repair (`:100`); it
  verifies origin (`verify_origin()`, `:30-38`), fetches `origin/main` and the branch ref without
  updating refs (`--no-update-refs`), and rebases with `--no-autostash --no-rebase-merges
  --no-fork-point --reapply-cherry-picks --empty=stop`.
- Resolution scope: only the recorded conflict paths (`scripts/factory-scan.py`,
  `config.yaml`, `tests/test_factory_scan_merge.py`) may be staged; the tool already rejects
  unrelated staged changes (`require(changed <= state["staged"] | state["paths"])`).
- Publish is `git push --force-with-lease=refs/heads/factory-software-factory-40:<H>` (`:144`) —
  the lease is pinned to the head it observed at `start`, targets a **worker branch**, never
  `main`, and a failed publish is never retried with a fresh lease (module docstring).
- Receipt the scan must bind to (commit `6306278` semantics): `Factory repair: H=<rewrote>
  B=<base> N=<new>` — the receipt names the head it **rewrote** (H), not the current head. A
  descendant head (H -> N2, from an adversary fix pushed after the repair) is retired only by
  fresh review/adversary evidence naming N2; a receipt naming the current head is rejected
  because nothing was rewritten.
- Orchestrator rules unchanged: the control-plane checkout only ever fast-forwards
  (`git merge --ff-only origin/main`, `sync-runtime.py` under `FACTORY_ORCHESTRATOR=1`) and only
  after the merge. Rewriting a worker branch is not fast-forwarding the control plane; no stage
  worker may run `sync-runtime.py` or `--ping`.
- Sequencing: repair #42 -> owner `factory:approve-merge` -> merge #42 -> orchestrator sync
  (#35) -> #43 rebases onto the new main (same repair procedure, since #43 touches the same two
  files). #43 never lands before #42, and never cherry-picks `repair-pr.py` into main.

## 8. Escalation safety (tightening must not deadlock)

Path from a deferred verdict, in order:

1. `deferred` / uncovered ids / `fixed` without push proof -> `stage_delivered() == False` ->
   `empty-<stage>->respawn` (`:2386-2391`, logged `deliverable missing`) -> scan spawns attempt
   `n+1` detached, keeping the `factory:working-*` lock (`:1766-1814`, `reverify_before_spawn()`
   re-probes the recorded pid first so a live worker is never double-spawned).
2. Owner can force a scoped retry with `factory: rerun adversary: F2+F5`, consumed only when the
   attempt it drove delivered (`:1699-1717`), scope written into the prompt (§5).
3. Attempts reach `max_attempts(cfg)` -> `cap-<stage>->factory:blocked` (`:968-969`, `:2468`) ->
   `factory:blocked` + ping to the gate owner. Blocked is terminal-for-the-tick, not silent.
4. Re-raised finding ids past `max_review_turns` -> `factory:escalated` + `@aethen22` (§4).
5. Unreadable evidence fail-opens to collect (`:1507-1515`), so a network blip never respawns a
   finished stage, and never merges (readiness additionally refuses on unreadable verdicts).

So every item ends in one of: delivered with all findings terminal, respawned, blocked at the
cap, or escalated to the owner. Nothing can sit in flight unaccounted.

## 9. What must stay unchanged (hard limits)

- `issue_events_actor_label()` / `merge_gate()` — the #7 forge guard: actor `Aethen22`
  case-folded, no `<!-- factory-bot -->` comment postdating the label, `>=` same-second rule,
  unparseable timestamp rejected. Verdict parsing must not become a gate signal.
- `prune_consumed()` ordering (#23 C2/C3): consumed `factory:approve-*` and superseded phase
  labels drop only after the transition write succeeded; `keep_labels` (`config.yaml:104`) and
  the `complexity-*` / `factory:working-*` prefixes never drop.
- `probe_pid()` UNKNOWN-is-alive semantics and `stale_working_minutes: 40` (`config.yaml:105`);
  the scan never kills a process.
- Phase precedence (`phase_from_labels`), including `ready-to-merge` outranking stage labels
  (#13), and `factory:review-recheck` staying a lock-only phase (#23 F3).
- Review-tick endpoint discipline: never read `/pulls/<pr>/comments` twice in one tick (#23 F4).
- Merge teardown order: find PR by branch (`gh pr list --state all`) -> squash -> `state ==
  MERGED` -> close issue -> `factory:done` -> only then remove `factory:review`,
  `factory:ready-to-merge`, consumed `factory:approve-merge` -> card Done -> log
  `merged pr=<n> sha=...; checks=<none-reported|pass>` (`:2321-2355`). Workers never add
  `factory:ready-to-merge`.
- Digest byte-stability (no timestamps, sorted lines); `kind=stamp-anomaly`/`kind=head-rewrite`
  go to the job log and stderr only.
- UTC stamping (`run_started_at` from `date -u` / `utc_now()`, `_utc()` naive-as-UTC, #16) and
  forward-slash paths in ledger/spawn/prompt (#33).
- `rerun_delivered()` fail-open for adversary/recheck stays (#31 I3); a rerun never outranks an
  actor-verified merge gate and conflicts are digest + log only (#31).
- No new dependency (stdlib only), no new labels, no GraphQL thread resolution.

## 10. Regression tests

`PYTHONUTF8=1 python -m unittest discover -s tests`, and the same command with `PYTHONUTF8`
unset, uninterrupted (timeout 600). Both must exit 0 — this repo runs no CI, so the suite is the
merge gate. New cases (stub `scan.run` / `scan._api_rows` / `scan.git` as in
`tests/test_worker_lifecycle.py` and `tests/test_factory_scan_merge.py`):

1. `test_deferred_verdict_is_not_delivery` (`tests/test_factory_scan.py`) — fresh bot report
   with `Factory verdict: F2 deferred` -> `stage_delivered(...)` False -> action
   `empty-adversary->respawn`, attempt n+1, lock kept, **no** `status=ok` job-log line.
2. `test_fixed_verdict_requires_push_proof` — report names a head equal to `spawn_head` ->
   False; remote head descendant of `spawn_head` and equal to `Factory head:` -> True.
3. `test_verdict_must_cover_every_open_finding` — findings F1,F2,F5, report covers F1,F2 ->
   False (missing id is not delivery).
4. `test_review_body_findings_count_as_threads` — `/pulls/<pr>/reviews` block with
   `Factory findings: F1 ... F2 ...` + zero inline comments -> `open_threads()` == 2, one
   `/pulls/<pr>/comments` read, one `/pulls/<pr>/reviews` read, no `mergeable` read when threads
   are non-zero.
5. `test_ready_to_merge_refuses_unfixed_findings` — delivered + MERGEABLE/CLEAN + one finding
   with no terminal verdict -> `(True, False, "findings unfixed: ...")`, no label write.
6. `test_withdrawal_retires_finding` — `Factory verdict: F3 withdrawn` -> id gone from the union,
   readiness reachable with zero inline threads.
7. `test_terminal_verdicts_and_zero_threads_add_ready` — all terminal, push proof present,
   MERGEABLE/CLEAN -> `(True, True, ...)`.
8. `test_configurable_max_stage_attempts` (`tests/test_worker_lifecycle.py`) —
   `max_stage_attempts: 8` -> spawn allowed at attempt 6; absent key -> `max_attempts(cfg)` == 5
   and attempt 6 refuses with `attempt cap reached (6)`.
9. `test_budget_override_resolution` (`tests/test_worker_lifecycle.py`) — `run_budget(cfg,
   "adversary") == 2400`, `review == 900`, `coding == 1800`, unknown stage -> `run_budget`; the
   recorded spawn argv carries the resolved `--run-budget`.
10. `test_scope_prompt_has_no_deferral_clause` (`tests/test_worker_lifecycle.py`) — prompt text
    contains `Scope this attempt to exactly:` and **never** `leave the remainder`.
11. `test_verdict_lines_are_not_gate_signals` (`tests/test_gate_forgery.py`) — a bot-marked
    verdict report quoting `factory: approve merge` still strips the self-applied label and
    escalates; verdict parsing never satisfies the gate.
12. `test_repair_receipt_binds_the_head_it_rewrote` (`tests/test_repair_pr.py`, from #42) —
    receipt H, later descendant N2 -> retired only by fresh evidence naming N2; receipt naming the
    current head rejected; up-to-date branch refuses `start`.
13. Keep green without edits: `tests/test_phase_precedence.py`, `tests/test_thread_transport_fold.py`,
    `tests/test_timestamp_stamps.py`, `tests/test_rerun_gate.py`, `tests/test_liveness_probe.py`.

## 11. Files touched

- `scripts/factory-scan.py` — verdict parsing, delivery, readiness, finding fold, prompt text,
  `max_attempts()`, `spawn_head` ledger write
- `scripts/repair-pr.py` — only via #42 landing (§7); no new edit in this PR unless the rebase
  surfaces a real defect
- `config.yaml` — budget raises + `max_stage_attempts`
- `tests/test_factory_scan.py`, `tests/test_factory_scan_merge.py`, `tests/test_gate_forgery.py`,
  `tests/test_worker_lifecycle.py`, `tests/test_repair_pr.py`
- `skills/software-factory/SKILL.md` — verdict contract, transport, cap wording (runtime sync
  after merge, orchestrator-only, #35)

## 12. Acceptance criteria

- `docs/specs/issue-43.md` exists on `factory-software-factory-43`, pushed normally, remote head
  equals local HEAD.
- `stage_delivered()` for adversary/review-recheck returns False for a deferred or uncovered
  verdict report and for a `fixed` without push proof, and still fails open on unreadable reads.
- `ready_to_merge()` refuses while any accepted finding lacks a terminal verdict; readiness
  requires terminal verdicts + push proof + zero threads + MERGEABLE/CLEAN.
- Finding ids are counted from inline comments plus bot-marked `Factory findings:` blocks; the
  count is over-count only; each endpoint is read at most once per review tick.
- No prompt sentence authorises deferral; scoped rerun text is preserved.
- `max_stage_attempts` is read from config with fallback 5; budgets resolve to 2400/900/1800.
- §9 items byte-identical to `96133cf` (adapted only where #42's landing moves line numbers);
  full suite green under both UTF-8 settings; PR body says `Closes #43`.

## 13. Risks for the coding stage

- `scripts/factory-scan.py` and `config.yaml` are edited by both #42 and #43 (#42 changed 585
  lines of the scanner). Expect conflicts; resolve only inside the functions named here, then
  re-anchor every line number in this spec to the post-#42 main before writing code.
- Tightening delivery is the riskiest contract: fail-open must stay for *unreadable* evidence, or
  a legitimate finished stage respawns and double-posts rebuttals (#39 risk).
- The review-body finding fold adds one paginated read per review tick; the endpoint-singleton
  rule and the ledger-`pr` skip (§3) are what keep the budget bounded.
- `git ls-remote` push proof is a new git call at spawn only, never inside the tick loop.
- #42 must land before #43 (§7); if #42 stays CONFLICTING, #43's own PR will also be CONFLICTING
  and cannot be readied — that is expected, not a defect.

<!-- factory-bot -->
