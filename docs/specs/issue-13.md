# Spec: aethen22org/software-factory#13 — `factory:ready-to-merge` must outrank `factory:review`

Design target: merged `origin/main` = `1a84c85`, worktree `C:/github/wt-fsf-13`, branch
`factory-software-factory-13`. Every line number below was read from this checkout
(`scripts/factory-scan.py`, 1130 lines), not from the issue text.

## 1. Defect, as merged

`phase_from_labels()` — `scripts/factory-scan.py:302-330`. Current check order:

| lines | label tested | phase returned |
|---|---|---|
| 305-307 | `factory:working-*` | `<stage>-in-flight` |
| 308-309 | `factory:done` / `factory:blocked` | `terminal` |
| 310-311 | `factory:escalated` | `escalated` |
| **312-313** | **`factory:review`** | **`review`** |
| 314-315 | `factory:ready-to-merge` | `await-merge` |
| 316-317 | `factory:coding` | `coding` |
| 318-319 | `factory:spec-approval` | `await-spec-approval` |
| 320-321 | `factory:spec` | `spec` |
| 322-323 | `factory:awaiting-approval` | `await-triage-approval` |
| 324-325 | `factory:triage` | `triage` |
| 326-327 | `factory:waiting-acceptance` | `await-owner-acceptance` |
| 328-329 | `factory:queued` | `queued` |
| 330 | none of the above | `untracked` |

`factory:review` (312) is tested before `factory:ready-to-merge` (314), so a label set
`{factory:review, factory:ready-to-merge}` — exactly what an item holds after the adversary
stage finishes — resolves to `review`. The action table in `scan_issues():627-648` emits
`approve-merge->merge` only when `phase == "await-merge"` (637-638), so that branch is
**structurally unreachable** while `factory:review` stays on the issue. Nothing removes it:
`factory:review` is not in `config.yaml` `working_labels` (56-61), the stale/cap paths only
remove `factory:working-<stage>` (1071-1072, 1079-1080), and no stage step in SKILL.md
unlabels it. The pipeline dead-ends at review regardless of what the gate owner approves.

`approve-merge->merge` also has no consumer inside the script: `main()`'s work loop
(1050-1107) handles only `orphan-`/`empty-` (1051-1065), `stale*` (1066-1076), `cap-`
(1077-1085) and `collect-`/`abort` (1086-1107). The action is written to
`state/pending.json` (1114-1115) for the orchestrator, and `spawn_stage_worker()` derives a
stage only from `orphan-`/`empty-` actions (963-964). So **merge is an orchestrator stage,
never a detached worker stage**, and today it is never requested.

## 2. Normative label precedence

The contract becomes: *the most advanced state present wins*, evaluated top-down.

1. `factory:working-*` -> `<stage>-in-flight` (unchanged, 305-307). A lock beats everything,
   including `ready-to-merge`: an in-flight worker must never be re-queued.
2. `factory:done` / `factory:blocked` -> `terminal` (unchanged, 308-309).
3. `factory:escalated` -> `escalated` (unchanged, 310-311).
4. **`factory:ready-to-merge` -> `await-merge` (moved ahead of the stage labels).**
5. `factory:review` -> `review`, `factory:coding` -> `coding`, `factory:spec-approval` ->
   `await-spec-approval`, `factory:spec` -> `spec`, `factory:awaiting-approval` ->
   `await-triage-approval`, `factory:triage` -> `triage`, `factory:waiting-acceptance`,
   `factory:queued`, `untracked` — relative order unchanged.

Why 4 must outrank 5: `factory:review` and `factory:coding` are *stage* labels that describe
where the build has been, not what the item is waiting for. `factory:ready-to-merge` is the
terminal-ready marker of the build phase, applied by the review/adversary stage only after all
PR threads resolve. Since stage labels are never removed, precedence by recency is the only way
an item can ever leave the build phase. The same reasoning already applies inside the current
order (review outranks coding, coding outranks spec): the fix extends it one step further, it
does not invert anything.

`terminal` and `escalated` stay above `ready-to-merge`: a merged or blocked item must not ask
for a merge again, and an escalated item is waiting on the gate owner's decision, not on the
merge gate.

## 3. Partial-merge safety

Terminal detection must not depend on removing labels mid-operation. `phase_from_labels()`
already reads `factory:done` first among the terminal labels (308-309), so teardown order is
chosen for *re-queueability*, not for detection:

1. Re-verify the gate (§4) and the PR state (§5 step 2) **before** any write.
2. Squash-merge the PR.
3. Confirm the merge on GitHub (`gh pr view --json state` -> `MERGED`). If this check fails,
   stop: labels untouched.
4. Close the issue.
5. Add `factory:done`.
6. **Only then** remove `factory:review` and `factory:ready-to-merge`.
7. Set the Projects card to `Done` last (§5 step 6).

If anything fails at 2, 3 or 4, the item keeps `{factory:review, factory:ready-to-merge}` and
— with the precedence above — resolves to `await-merge` again, so the next tick re-requests the
merge. It never becomes `untracked`: `phase_from_labels()` returns `untracked` only when no
`factory:*` label is present (330), and `label-queue` (645-646) would re-queue a merged item
into triage. Steps 5 and 6 therefore cannot be swapped, and step 6 must never run before the
merge is confirmed. `factory:done` is added by the orchestrator only (porcelain `add_label`,
252-254) — never by inferring success from run output text.

## 4. Gate verification contract (unchanged rules, one real fix)

- Approvals come from **labeled events whose actor is the gate owner**, compared case-folded:
  `same_login()` (297-299) against `cfg["gate_owner"]` (598), used by
  `issue_events_actor_label()` (333-345) and by `scan_issues()`'s `approved` map (622-624).
  GitHub returns `Aethen22` while config says `aethen22`; exact matching would drop the owner's
  own signals.
- `gate_comment()` (364-411) counts only comments authored by the gate owner, only the first
  non-empty line (381-385), matched exactly (406-408), newest signal wins (411).
- Pipeline comments never count: `BOT_MARKER = "<!-- factory-bot -->"` (146) is skipped in
  `gate_comment()` (379-380) and in `latest_owner_comment()` (358-359). Every comment the
  factory posts must end with that marker — gh comments are authored with the owner's own
  token, so an unmarked bot comment quoting "factory: approve merge" would read as approval.
- A label that the owner later removed does not approve: `approved` requires the label to be
  present on the issue now (623) in addition to the actor-verified labeled event.
- **Fix required:** `issue_events_actor_label()` reads
  `gh api repos/{repo}/issues/{num}/events --jq ...` (335-336) with **no `--paginate`**, so
  only the first page of events is inspected. On an issue with more than one page of
  labeled/unlabeled events an older owner-applied `factory:approve-merge` is missed and a
  legitimate merge stalls. The comment reads already paginate (351, 371, 934); events do not.

  Multi-page reads need an explicit decoder, not `json.loads` of the whole body: `gh api
  --paginate` prints one JSON document per page concatenated, and `run()` (212-218) falls back
  to the raw string on `JSONDecodeError`, which the `isinstance(data, list)` guard (337) turns
  into `False` — a silent gate drop. Add a stdlib helper:

  ```python
  def gh_json_pages(args, timeout=60):
      """Every page of a paginated gh api read -> list. gh concatenates one JSON document per
      page, so decode documents in sequence with JSONDecoder().raw_decode instead of json.loads
      on the whole body. A failed call returns (False, msg); never raises."""
  ```

  Use it for events (335) and for the comment reads (351, 371, 934), so a long thread cannot
  hide a gate signal either. This is stdlib-only (`json`, `subprocess`), consistent with the
  script's imports (20-27).

## 5. Merge stage behaviour (orchestrator, not a worker)

`approve-merge->merge` appears in `state/pending.json`; the orchestrator runs these steps in
order, all writes porcelain (`gh issue edit`, `gh pr merge`, `gh issue close`):

1. Re-verify the gate (§4): owner-applied `factory:approve-merge`, or an exact non-bot owner
   comment `factory: approve merge`; and no bot comment posted **after** the approval signal —
   workers can self-apply approve labels with the owner's token, so an approval is trusted only
   when nothing bot-marked postdates it.
2. Green checks. `gh pr checks <n> --repo <repo>`; see §6 for the no-CI case.
3. Zero open review threads (`gh pr view --json reviewThreads` / unresolved count). Any open
   thread -> `escalated`, keep labels.
4. `gh pr merge --squash --repo <repo> <pr>`, then confirm `state == MERGED` (§3 step 3).
5. `gh issue close`, add `factory:done`, remove `factory:review` + `factory:ready-to-merge`
   (§3 steps 4-6).
6. Card -> `Done` **only when a card is linked**: look up board #1
   (`PVT_kwDOCtu-p84Bw3DL`, `config.yaml:25`) items whose `content` is this issue via GraphQL
   (`graphql()`, 182-201, token from `_projects_token()`, 162-179). Board #1 currently has **0
   cards**, so the lookup must return nothing and the step must be a reported no-op
   (`card=none`), never an exception: `graphql()` already returns `(False, msg)` for a missing
   token (186) and `scan_projects()` degrades to `SCAN-ERROR projects ...` (739-743); the
   merge path must follow the same convention. Cards linked to issues are tracked by the issue
   pipeline (`scan_projects():749-766` writes nothing), so card state is a mirror, not a gate.
7. Log one line: `python scripts/factory-log.py --item <key> --stage merge --status ok|blocked
   --worker hermes --note "merged <pr> sha <sha>; checks=<none-reported|pass>; card=<done|none>"`.

**Cron approval-mode constraint.** Cron approval mode refuses remote repo writes: `gh pr merge`
and GraphQL mutations. So in a tick the orchestrator does steps 1-3 (reads), posts a
bot-marked evidence comment (`<!-- factory-bot -->`) naming the PR number, the gate actor, the
checks result and the teardown it would perform, logs `kind=merge status=blocked` with the
reason, and leaves the merge to the owner. **A blocked write must never be routed through a
detached worker** — that is the same write by another route, and `spawn_stage_worker()` cannot
run a merge stage anyway (no `factory:working-merge` in `config.yaml:56-61`; stage derived only
from `orphan-`/`empty-`, 963-964). Run interactively, the same steps perform the merge.

## 6. No-CI rule

This repo configures no CI, so `gh pr checks` reports "no checks reported". That satisfies the
green-checks criterion and must be stated explicitly in the merge log line as
`checks=none-reported`, so a reader cannot mistake an absent gate for a passing one. A real
check that reports `fail` blocks the merge.

## 7. What stays unchanged

- **Byte-stable sorted digest**: `digest = sorted(lines + issue_lines + proj_lines)` (1043),
  lines built at 698 with no timestamps; worktree paths, pids and shas stay in the ledger and
  `log_progress()` (769-777), never in the digest. `monitor` keeps skipping identical ticks.
- **Stdlib-only scripts**: imports 20-27; `parse_config()` (221-249) unchanged; no pyyaml.
- **Config precedence**: `owners:` (273-290) and `gate_owner` (598) resolved per tick;
  env -> `paths:` -> derived (76-103, 106-138).
- **Lock-label-and-pid semantics**: `factory:working-*` is a lock and a recorded pid
  (652-697, 990-1028); `reverify_before_spawn()` (567-593) never double-spawns; the scan never
  kills a process (548-564).
- **Windows liveness rule**: `probe_pid()` (414-517) uses `OpenProcess
  (PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_SYNCHRONIZE)` + `WaitForSingleObject`, treats any
  probe failure as `PROBE_UNKNOWN` (alive), and never `os.kill(pid, 0)` on Windows; the POSIX
  branch (507-517) stays POSIX-only.
- Gate vocabulary: no new, removed or renamed `factory:approve-*` / `factory:abort` label. The
  scan and workers never add an approval label.

## 8. Docs move with the code

`skills/software-factory/references/control-plane.md`: the "Scan phase -> action table" (29-44)
gains the precedence order from §2 as a numbered contract, and the `await-merge` row (41) notes
that `ready-to-merge` outranks `review`/`coding`. `skills/software-factory/SKILL.md`: stage 6
(Merge) states the teardown order (§3), the no-CI rule (§6), the cron blocked-report (§5), and
tick rules note that workers never remove `factory:review` — the scan does, at merge time only.
If the docs keep the old ordering wording, the next self-review re-files this same defect.

## 9. Regression tests — `tests/test_phase_precedence.py`

New file, same loader pattern as the existing suite: `importlib.util.spec_from_file_location
("factory_scan", .../scripts/factory-scan.py)` (`tests/test_worker_lifecycle.py:16-20`),
`unittest`, no network. Reuse from `tests/test_worker_lifecycle.py`: `CFG` (22-23), `REPO`/`KEY`
(24-25), `issue_item()` (29-31), `stub_gh()` (94-109), `_StubSubprocess`/`FakeProc` (34-53),
`entry()` (111-116), and the git-repo fixture from `setUp()` (61-68) when a spawn path is
touched. Import them as `from tests.test_worker_lifecycle import ...` (`tests/__init__.py`
exists) rather than redefining them. Note that `stub_gh()` pins
`scan.issue_events_actor_label` to `False` (107) and `scan.gate_comment` to `None` (106):
merge-gate tests must override those explicitly, and the bot-comment test must restore the real
`gate_comment`.

| test | asserts |
|---|---|
| `test_ready_to_merge_beats_review` | `phase_from_labels(["bugfix", "factory:review", "factory:ready-to-merge"]) == "await-merge"` |
| `test_ready_to_merge_beats_coding` | `phase_from_labels(["factory:coding", "factory:ready-to-merge"]) == "await-merge"` |
| `test_in_flight_lock_still_wins` | `["factory:working-review", "factory:ready-to-merge"] -> "review-in-flight"`; `scan_issues()` still emits the orphan/collect/stale path for it, not `approve-merge->merge` |
| `test_terminal_and_escalated_guardrails_unchanged` | `["factory:done", "factory:ready-to-merge"] -> "terminal"`, `["factory:blocked", ...] -> "terminal"`, `["factory:escalated", ...] -> "escalated"` |
| `test_stage_order_below_ready_to_merge_unchanged` | `["factory:review"] -> "review"`, `["factory:coding"] -> "coding"`, `["factory:spec"] -> "spec"`, `["factory:spec-approval"] -> "await-spec-approval"`, `["factory:queued"] -> "queued"`, `[] -> "untracked"` |
| `test_owner_approve_merge_emits_merge_action` | labels `{factory:review, factory:ready-to-merge, factory:approve-merge}` + a labeled event with actor `Aethen22` -> digest line `<key> await-merge approve-merge->merge` and one `work` entry with `action == "approve-merge->merge"` |
| `test_non_owner_actor_no_merge_action` | same label set, labeled event actor `SomeoneElse` -> line `<key> await-merge none`, **no** `work` entry |
| `test_bot_comment_quote_never_approves` | real `gate_comment()` with an owner-login comment quoting `factory: approve merge` and ending `<!-- factory-bot -->` -> `None`; scan emits no merge action |
| `test_events_paginated_covers_second_page` | stubbed `run()` returns two concatenated event-page documents; the owner's `factory:approve-merge` labeled event on page 2 counts -> `True`, and the recorded call args contain `--paginate` |
| `test_digest_bytes_stable_after_precedence_change` | two `scan_issues()` runs over the same fixture produce identical joined lines, and the line carries no attempt/pid/path text (pattern from `test_worker_lifecycle.py:206-211`) |

Acceptance (not a unit test): re-run `python scripts/factory-scan.py` and confirm whichever live
item holds `factory:ready-to-merge` (triage evidence: #6) reports `await-merge`, not `review`,
and that the digest sha is identical across two consecutive ticks. Then the full suite passes
with `PYTHONUTF8=1` and unset (47-test baseline), and `python scripts/sync-runtime.py --check`
reports `DRIFT none` after the merge.

## 10. Runtime effect

The fix reaches cron only after `scripts/sync-runtime.py` runs on merged main: it copies
`scripts/` and `skills/software-factory` **from default-branch blobs** (`SOURCE_DIRS`,
`sync-runtime.py:26-29`), refuses when HEAD is not the default branch (`SyncRefusedError`, 32-35),
and reports `MISSING-IN-DEFAULT` / `STRAY-RUNTIME` (314-315, 351-353). So the control-plane
checkout `C:/github/software-factory` must stay on `main` — stage work happens in per-item
worktrees (`factory-scan.py:799-892`).

The interim runtime override must survive that sync: the cron scan currently reads
`$HERMES_HOME/scripts/factory-config.yaml` (present alongside `factory-scan.py`, `daily-review.py`,
`factory-log.py`, `sync-runtime.py`) and accepts only configs carrying `owners`/`gate_owner`,
because a scan run from `sync-runtime.py`'s destination dir otherwise parses Hermes' own
`config.yaml` and collapses the watch scope. That override lives in the runtime copy of
`factory-scan.py` and is preserved by `state/preserve-scan-idle.patch` (5983 bytes, repo `state/`,
gitignored). Since the sync rewrites `$HERMES_HOME/scripts/factory-scan.py` from merged blobs,
**the patch must be re-applied after every sync** until issue #10 (runtime scripts resolve config
from their own directory) merges; #12 covers the adjacent worker-lifecycle false positives.
`factory-config.yaml` is not in `SOURCE_DIRS`, so it is not copied or deleted by the sync — it
must be kept out of `STRAY-RUNTIME` noise by naming only the files the sync owns.

<!-- factory-bot -->
