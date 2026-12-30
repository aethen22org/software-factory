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
| `projects.card_rule` | draft card opened by active operator in Backlog = create-a-new-repository |
| `operator_team` | GitHub organization and team slug. Only active members can issue commands. |
| `worker_login` | Account required on delivery evidence. Membership is checked separately for human commands. |
| `approve_labels` / `revise_labels` / `abort_label` | tag gates per stage |
| `approve_comments` / `revise_prefix` | exact comment gates |
| `working_labels` | lock label per in-flight stage |
| `stage_skills` | ordered lists of installed roles; prepend `software-factory` at launch, not in this map |
| `keep_labels` | labels a transition never prunes (#23 C3); `complexity-*` and a live `factory:working-*` lock label are kept by prefix too |
| `sync_surface` | repo prefix -> destination key from `paths:`: exactly what `sync-runtime.py` installs (#27 `1). Optional — missing/empty falls back to `factory_config.DEFAULT_SYNC_SURFACE` (`scripts`, `skills/software-factory`). Sorted by prefix, so every report line stays byte-stable across ticks. |
| `assert_surface` | merged definition -> read-only live target key. Optional, no comparisons by default. |
| `worker.astra_model` | Model for coding, PR reviews, adversary and optional draft critique. Polling, triage and spec always use Strata. |
| `retention_days` / `cleanup_mode` | Daily retention window and cleanup policy |

## Sync surface, runtime ownership and the drift ping (#27, #35)

**#35 routines and runtimes exception.** A software-factory issue or an owner-approved
daily-review proposal must pass the same gates. Only the post-merge orchestrator writes:
one remote default commit supplies both the mappings and all bytes. A worker, an issue
comment or the daily audit cannot install anything. Workers never run live assertions.

`runtime_scripts` and `skill_dir` receive the scripts and factory skill. `strata_skill_dir`
receives the separate routing skill and helper. `factory_runtime` holds three YAML definitions
in `$HERMES_HOME/runtime/software-factory/`, alongside the one `factory_env_example` file.
The home root, `.env`, `config.yaml`, `cron/` and all other `runtime/` paths are protected.
`assert_surface` also compares those definitions against `live_config` (`config.yaml`) and
`live_jobs` (`cron/jobs.json`, by name). Installation never merges YAML or registers jobs.

`sync-runtime.py` reads blobs from the merged default branch for the prefixes declared in
`config.yaml sync_surface:` — nothing else in the repo is ever installed. Destinations resolve
through the same precedence as every other path (env -> `paths:` -> derived); a destination key
that resolves to nothing is a refusal naming the key, before any copy.

`--check` classifies runtime content by ownership, and only repo-owned content can refuse:

| Report line | Meaning | Blocks a sync? |
|---|---|---|
| `DRIFT <paths>` | declared blobs differ from the runtime | no (sync copies them) |
| `MISSING-IN-DEFAULT <path>` | tracked in the checkout, never merged | yes |
| `STRAY-RUNTIME <path>` | installed counterpart ahead of the merged branch | yes |
| `DESTINATION-PROTECTED` | unsafe root, redirected target or colliding file | yes, before copying |
| `SURFACE-EMPTY` | declared prefix has no merged blob | report the broken declaration |
| `ASSERT-DRIFT` / `ASSERT-MISSING` / `ASSERT-TARGET-MISSING` | live mismatch / absent definition / unreadable live store | never |
| `USER-CONFIG <path>` | owner file or directory under a destination, with a count and example for grouped files | never — reported only, never written |
| `MARKER-DRIFT` / `MARKER-MISSING` | the generated `factory-config.yaml` marker | never (diagnosis only) |

When drift touches user-owned content or live assertions, the orchestrator
runs `sync-runtime.py --ping <repo#issue>`, which posts one bot-marked comment (`<!-- factory-bot
-->` as the last line). Each assertion requires `adopt-live` (review a sanitized change)
or `change-runtime` (owner action). User files under the same first directory below an
install destination share one informational row. Loose files stand alone. The owner
can answer a group with `keep-runtime` or `adopt-repo`. Each assertion or user group
gets one `kind=drift` line in `logs/progress.jsonl`. With no findings `--ping` posts nothing and prints
`comment=none`. `--dry-run` prints the report without posting and appends no drift rows.
Workers never run `--ping` — not even with `--dry-run` — and never write a user-owned
path: a worker's drift report lands on the item it is working as owner noise, on top of the
rerun request (#27 adversary F2).

**Tracked vs generated.** Track all guidance in the declared prefixes or the next sync
reverts it. Sync generates `$HERMES_HOME/scripts/factory-config.yaml` from the merged
`config.yaml`; never commit the marker. Unmapped files stay owner-owned.

Five separate directories install `factory-triage`, `factory-spec`, `factory-coding`,
`factory-review` (also recheck) and `factory-adversary`. For a specialty, add the tracked
skill, a dedicated `paths` key, its own `sync_surface` entry and its name after `factory-coding`.
The scanner verifies each skill against origin's merged default at launch. Only use
`factory-scan.py --launch-pending '<key>' '<action>'` for an outstanding handoff in
`state/pending.json`; never relaunch `spawned` items or compose a prompt in cron.

`daily-review.py` runs `--check` in a child, prints `declared_surface install=15 assert=3`
and the diagnostics above. `daily-report.json` counts `drift.pending_user_decisions` once
per unanswered assertion across live findings and in-window drift rows. The latest answer
wins. `user_config_roots` and `user_config_paths` count unanswered groups and their files.
`drift.files` retains every relative path, including answered groups. A failed audit is
reported and the review continues.

Secret hygiene (#27 `5): `.env` and any `.env.*` are gitignored, `!.env.example` keeps the
committed template tracked, and the template carries variable names plus placeholder values only
(`HERMES_HOME`, `GH_PROJECTS_TOKEN`, `FACTORY_REPO`, `FACTORY_CONFIG`, `FACTORY_LEDGER`,
`FACTORY_PROGRESS`). No script reads `.env` — Hermes loads it into the environment.

## Label inventory

Work type: `enhancement`, `bugfix` — complexity: `complexity-low`, `complexity-medium`, `complexity-high`.
Phase: `factory:queued`, `factory:waiting-acceptance`, `factory:triage`, `factory:awaiting-approval`, `factory:spec`, `factory:spec-approval`, `factory:coding`, `factory:review`, `factory:escalated`, `factory:ready-to-merge`, `factory:done`, `factory:blocked`.
`factory:ready-to-merge` is added by the **tick only** (#23 C4): adversary delivered + `mergeable=MERGEABLE` + `mergeStateStatus=CLEAN` + `open_threads()==0`. Workers never add it.
Only the tick manages `factory:escalated` for repeated operator blockers. This pause is
not the terminal `factory:blocked` label. Workers must not change either label.
Locks: `factory:working-triage`, `factory:working-spec`, `factory:working-coding`, `factory:working-review`, `factory:working-adversary`, `factory:working-review-recheck`.
Gates (you only): `factory:approve-triage`, `factory:approve-spec`, `factory:approve-merge`, `factory:revise-triage`, `factory:revise-spec`, `factory:abort`.

**The reviewer recheck has no phase label (#23 F3).** There is no `factory:review-recheck`. Its lock `factory:working-review-recheck` reads as `review-recheck-in-flight`; after the recheck the issue reads as `factory:review` again. `working_labels.review-recheck` is distinct, while `stage_skills.review-recheck` shares the review role.

Labels must already exist in a watched repo for a transition to apply them: `gh issue edit --add-label` silently fails for a label the repo does not have, and `add_label()` (`scripts/factory-scan.py:306`) reports that failure rather than pretending success, so the item gets neither its lock nor its phase label. Creating them is a bootstrap/setup step owned by the orchestrator (`gh label create` — see "Working-label bootstrap" at the end of this file), never a worker's porcelain: a detached worker cannot create labels, because `gh label create` is not approved worker porcelain and raw `gh api` POST/PUT/DELETE is refused in cron approval mode.

## Normative label precedence (`phase_from_labels`)

The most advanced state present wins, evaluated top-down. `factory:ready-to-merge` outranks
`factory:review` and `factory:coding` (#13): stage labels say where the build has been, never
what the item waits for, and they are never removed — without this order `await-merge`, and
therefore `approve-merge->merge`, was unreachable while `factory:review` stayed on the issue.

1. A stage lock (one of the six above) → `<stage>-in-flight` (a lock beats everything, including `ready-to-merge`)
2. `factory:done` / `factory:blocked` → `terminal`
3. `factory:escalated` → `escalated`
4. `factory:ready-to-merge` → `await-merge`
5. `factory:review` → `review`, `factory:coding` → `coding`, `factory:spec-approval` →
   `await-spec-approval`, `factory:spec` → `spec`, `factory:awaiting-approval` →
   `await-triage-approval`, `factory:triage` → `triage`, `factory:waiting-acceptance` →
   `await-owner-acceptance`, `factory:queued` → `queued`, none → `untracked`

`factory:review-recheck` was never a precedence slot (#23 F3 removed the unread branch): the
recheck is precedence-visible only through rule 1, via its lock. `review-recheck-in-flight`
maps back to the stage `review-recheck` through `stage_from_phase()`, which strips the suffix
verbatim so a multi-word stage never collapses to `review` (#23 C5).

## Scan phase → action table

| Phase (from labels) | Action emitted |
|---|---|
| `untracked`, author = active operator | label `factory:queued`, then `start-triage` |
| `untracked`, author != active operator | label `factory:waiting-acceptance`, action `none` |
| `await-owner-acceptance` + exact accept comment | `kickoff->triage` |
| `queued` (author = active operator) | `start-triage` |
| `await-triage-approval` + your `factory:approve-triage` | `approve-triage->spec` |
| `await-triage-approval` + your `factory:revise-triage` | `revise-triage` |
| `await-spec-approval` + your `factory:approve-spec` | `approve-spec->coding` |
| `await-spec-approval` + your `factory:revise-spec` | `revise-spec` |
| `review` + delivered coding or review | pending `coding-delivered->review` or `review-delivered->adversary` |
| `review` or merge preflight + `CONFLICTING` / `DIRTY` | `repair-required`; see [repair](repair.md). No readiness or automated rewrite. |
| `await-merge` + your `factory:approve-merge` (actor-verified) or the exact comment | `approve-merge->merge` — reachable because `ready-to-merge` outranks `factory:review`/`factory:coding` |
| `review` + adversary delivered + 0 open threads + `MERGEABLE`/`CLEAN` | `none`; the tick adds `factory:ready-to-merge` once (#23 C4) |
| `review` + adversary delivered + open threads | `adversary-delivered->recheck-review` (stage `review-recheck`, lock `factory:working-review-recheck`) with no round limit (#23 C5) |
| `review-recheck-in-flight` (lock present) | the same process and evidence checks as every other worker |
| exited review, adversary or recheck + first or changed blocker set | `empty-<stage>->respawn`, retain the lock |
| exited worker + same blocker IDs on consecutive attempts of that stage | `<key> <stage> blocked`; add `factory:escalated` before releasing the lock, no respawn |
| `escalated` | `none` until a fresh operator `factory: rerun <stage>`; keep the label until delivery is proved |
| unreadable mergeability / thread read | `none`, `kind=ready-check status=fail` in the job log + stderr — fails closed, never labels (#23 C4) |
| any phase + your `factory:abort` | `abort` |
| `*-in-flight` (working label) | keep the lock while alive or uncertain. Only confirmed exits can trigger a retry. |
| `terminal` (`factory:done` / `factory:blocked`) | `none` |

Projects cards map Status → phase: `Backlog→queued`, `Triage→triage`, `Approved→approved`, `Building→coding`, `Review→review`, `Done→terminal`. Only `DRAFT_ISSUE` cards created by an active operator in `Backlog` produce work (`triage-new-repo`); cards linked to issues are handled by the issue pipeline.

## Review evidence (#23 C4, C5 and F4)

The scanner reuses the PR snapshot and a single paginated read of inline
comments for the count and IDs. A top-level comment identifies a finding.
Replies fold into their parent. Unknown entries cannot yield a clean verdict.
Unverified reads block readiness. Rechecks use the outstanding IDs until they
are resolved, with no attempt limit.

`Factory blocker: <id> <operator-owned prerequisite>` is a disposition for missing
provisioning, permission, a secret or a waiver decision. It is not a code deferral
(`Factory verdict: <id> deferred`, still a failed delivery). A blocker overrides
even a fixed or withdrawn verdict for the same ID. It cannot prove delivery, trigger
a recheck or permit readiness. A later report must explicitly retire the ID.

Keep the stage/attempt/PR headers and findings declaration. Name the prerequisite
once without values, cite the earlier tool measurement instead of repeating it,
verify the bot-marked PR report, log `--status blocked` and stop with the lock held.
The scanner authenticates the current attempt, logs one sanitized `kind=blocker`
row per attempt and compares sorted IDs, not descriptions or ticks. It rechecks
all candidate processes before escalation. Live or unknown workers and unreadable
evidence never authorize this transition. A successful pause logs `kind=escalated`;
there is no issue comment. Cards have no issue label to apply.

The tick clears the blocker escalation directly, outside ordinary `keep_labels`
pruning, only after the forced attempt delivers. A failed removal leaves the label
in place and logs `kind=prune status=fail`. A blocked rerun cannot reopen its own
pause. The verified merge gate still takes precedence over a rerun.

`ready_to_merge()` is reached from the `review` phase only (#23 F6). Spec C4 also listed
`await-merge`; that needs no call — the item already carries `factory:ready-to-merge`, and the
single-writer guard (`add` only when the label is absent) prevents a re-add. `merge_stage()`
re-verifies mergeability, checks and threads independently before any merge write.

## Merge stage rules (`merge_stage`, orchestrator only)

`approve-merge->merge` is never a detached worker: merge carries no lock label (it is not one of
the six `working_labels`) and has no role skill. A refused write is reported,
never rerouted through a child.

Steps, strictly in order (#13 s3/s5): re-verify the gate → find the PR by branch (`--state all`,
so a merge whose confirmation or teardown failed is retried instead of reporting "no open PR") →
verify open same-repo factory branch, main base, allowed rebase, `MERGEABLE`/`CLEAN` →
read checks and unresolved review threads → recheck the same head and state →
`gh pr merge --rebase --match-head-commit <checked-head-oid> --repo <repo> <pr>` only.
Already `MERGED` skips open-PR checks and the write. In both paths confirm `state == MERGED`
and a usable `mergeCommit.oid` → close the issue → add `factory:done` → **only
then** remove `factory:review`, `factory:ready-to-merge` and the consumed `factory:approve-merge`
(one porcelain `gh issue edit`, `remove_labels()` — the single removal primitive, #23 C1/C2) →
mirror the linked Projects card →
log `kind=merge` with `merged pr=<n> sha=<landing-tip>; checks=<none-reported|pass|already-merged>;
card=<done|none>`. Missing landing tip stops teardown; never substitute the PR head. The sha also goes into the ledger as
`merge_sha`; it never enters the digest. Swapping the last two would leave a merged item
`untracked` and re-queued into triage; leaving the labels (blocked path) keeps `await-merge`, so
the next tick re-requests the same merge.

Gate re-verification: `factory:approve-merge` present on the issue AND a `labeled` event whose
actor is an active operator, or an exact non-bot operator comment whose first non-empty
line is the approve phrase; newest signal wins; trusted only when **no** bot-marked comment
postdates the signal. The signal must carry a parseable timestamp (`created_at`, falling back to
`updated_at`): with no timestamp the ordering is unverifiable and the gate returns
`approval signal has no timestamp; ordering unverifiable` rather than trusting the approval.
Events and comments are read with `gh api --paginate` through
`gh_json_pages()` (`json.JSONDecoder().raw_decode` per document) — `gh --paginate` concatenates
one JSON document per page, `json.loads` on the whole body fails, `run()` falls back to the raw
string, and the `isinstance(data, list)` guard would silently drop a page-2 approval.

For repositories listed in `ci_repositories`, require the pinned quality workflow and
the successful `quality / factory-quality` job on the current PR head. Missing, skipped, pending
and unreadable required checks block progression. Only unenrolled repositories can
log `checks=none-reported` when GitHub reports no checks. A failed check blocks merge.

Cron approval mode: `gh pr merge` is refused. The orchestrator performs the reads, posts one
bot-marked (`<!-- factory-bot -->`) evidence comment naming the PR, the gate actor, the checks
result and the intended teardown, logs `kind=merge status=blocked`, and leaves every label
intact. Open review threads → `factory:escalated`, labels kept.

## Quality workflow enrollment and maintenance

Only an operator can promote a validated software-factory release or enroll a
private organization repository. Validate the shared workflow on software-factory
first. Repository creation alone never enables CI or registers a runner.

1. In a trusted factory checkout, use the full lowercase commit of the approved
   release containing `.github/workflows/shared-quality.yml`. On the target's
   setup or maintenance branch, generate the caller and check its exact LF bytes.
   Use `--base <branch>` on both commands if the default branch differs from main.

   ```sh
   python scripts/quality_workflow.py --pin <release> --repo-path <checkout>
   python scripts/quality_workflow.py --pin <release> --repo-path <checkout> --check
   ```

2. Review the diff in a PR. Keep `contents: read`, the same-repository guard,
   the `quality` job and the immutable pin. Pass no secrets. For JS or Kotlin,
   an operator may add a guarded native build job by hand. Make `quality` depend
   on it and supply `with.native-coverage` with the artifact name. Include the
   fresh LCOV, JaCoCo or Kover report and its head/digest sidecar as described
   in `docs/QUALITY-GATES.md`. The generator refuses customized callers.
3. Before assigning a runner, the operator reviews the exact caller blob at the
   PR head, verifies the printed SHA256, and promotes that hash under the target
   `owner/repo` in the factory's `ci_repositories`. For a hand-edited caller,
   compute the SHA256 from the committed bytes. In Git Bash in the target checkout
   use `git show <head>:.github/workflows/quality.yml | sha256sum`. Confirm
   the required check on this head before landing. Workers never approve the hash.
4. For a release upgrade, open a maintenance PR. Generate with the new `--pin`
   and add `--previous-pin <current-release>` to the first command. Only an
   exact previous generated caller can be updated. Review custom changes manually.
   Recheck and repeat operator approval of the new SHA256 on every upgrade.

## Files the runtime actually uses

- `$HERMES_HOME/scripts/factory-scan.py` — cron script + monitor
- `$HERMES_HOME/scripts/daily-review-job.py` — scheduled entry point for `daily-review.py`
- `$HERMES_HOME/skills/software-factory/SKILL.md` — loaded by both jobs
- repo `state/ledger.json`, `state/pending.json`, `logs/daily-report.json`, `runs/` — gitignored
- repo `logs/progress.jsonl` — local evidence; never push directly to the default branch

## Working-label bootstrap (`gh label create`, #28)

Six locks must exist in every watched repo before any stage can take one — the values of
`config.yaml working_labels` (`config.yaml:66-72`): `factory:working-triage`,
`factory:working-spec`, `factory:working-coding`, `factory:working-review`,
`factory:working-adversary`, `factory:working-review-recheck`. `gh issue edit --add-label`
silently fails for a label the repo does not have (`add_label()`, `scripts/factory-scan.py:306`,
reports it rather than pretending success), so an unbootstrapped repo never gets its lock or its
phase label. Bootstrap is a **setup step for the orchestrator/human, never a worker's porcelain**:
a detached worker cannot create labels (`gh label create` is not approved worker porcelain, and raw
`gh api` POST/PUT/DELETE is refused in cron approval mode). `gh label create` errors when the label
already exists — treat that as a no-op (`|| true`), or restyle with `gh label edit`. A repo created
later (`triage` -> `new_repo`, approved, created under `aethen22org`) inherits no labels, so
bootstrap must be re-run for it.

One `gh label create` per lock, per watched repo (`<repo>` = a `nameWithOwner` from `owners:` in
`config.yaml:2-4`, resolved by `gh repo list aethen22 --json nameWithOwner` and
`gh api orgs/aethen22org/repos` — the same two reads `repo_list()` uses,
`scripts/factory-scan.py:346-363`):

- `gh label create factory:working-triage --repo "$repo" --color "#0e7a6f" || true`
- `gh label create factory:working-spec --repo "$repo" --color "#0e7a6f" || true`
- `gh label create factory:working-coding --repo "$repo" --color "#0e7a6f" || true`
- `gh label create factory:working-review --repo "$repo" --color "#0e7a6f" || true`
- `gh label create factory:working-adversary --repo "$repo" --color "#0e7a6f" || true`
- `gh label create factory:working-review-recheck --repo "$repo" --color "#0e7a6f" || true`

```bash
for repo in $(gh repo list aethen22 --json nameWithOwner --jq '[.[].nameWithOwner]') \
            $(gh api orgs/aethen22org/repos --jq '[.[].full_name]'); do
  for lock in factory:working-triage factory:working-spec factory:working-coding \
              factory:working-review factory:working-adversary factory:working-review-recheck; do
    gh label create "$lock" --repo "$repo" --color "#0e7a6f" \
      --description "stage in flight: $lock" || true   # already exists is a no-op
  done
done
```

The gap diagnostic lives on the **daily** path only: `scripts/daily-review.py` reads
`gh api --paginate --slurp repos/<repo>/labels` for each watched repo and prints
`label_bootstrap repos=<n> gaps=<total> unknown=<k>`, one sorted `label-bootstrap missing <repo>
<label>` line per gap, `label-bootstrap unknown <repo> <short error>` for a repo whose read failed,
and `label-bootstrap gaps none` when clean. It is never added to `scripts/factory-scan.py` or the
tick: the monitor digest must stay byte-stable (#23 C6) and bootstrap checks are independent of PR reads. Fail-closed — an unparsable or non-zero read marks that repo `unknown`, never
"0 missing", and one repo's failure never suppresses the others.

## File hygiene (#45)

Ignore inventory: `state/`, `runs/`, `logs/`, `docs/specs/`, `*.tmp`, `__pycache__/`, `*.pyc`,
`.env`, `.env.*` (except `.env.example`). None of these are sync surface, so `sync-runtime.py
--check` reports nothing for them — no `STRAY-RUNTIME`, `MISSING-IN-DEFAULT` or `LOCAL-REF`,
because drift is judged against tracked blobs only.

### One-time untrack migration

Post-merge orchestrator only, before **any** checkout or fast-forward that removes tracked
logs or specs. Untracking in the PR checkout does not preserve a second checkout's files.

1. Arrange a maintenance window with the owner. Stop dispatch, daily review and every other
   writer, drain all workers, and verify none remain. Keep them stopped until the restore
   and checks below finish. Old writers ignore the new locks. `--writers-stopped` is an
   operator attestation, not a way to stop a running job. Do not proceed if uncertain.
2. From the existing control plane on its default branch, `git fetch origin`. Verify the
   same-repo `git ls-remote --symref origin HEAD` branch and full OID against the confirmed
   landing and `git rev-parse origin/<default>`. Require `git merge-base --is-ancestor HEAD
   <oid>`, no staged changes, and no unrelated edits. Stop on any mismatch; do not reset.
3. The old checkout lacks the flags. Disable line-ending conversion for this export only:
   `git -c core.autocrlf=false archive --format=zip --output=<scratch>/upgrade.zip <oid> scripts`,
   then `python -m zipfile -e
   <scratch>/upgrade.zip <scratch>/incoming` into a fresh private directory outside `runs/`
   and the checkout. Compare `git hash-object --no-filters <scratch>/incoming/scripts/<file>`
   against `git rev-parse <oid>:scripts/<file>` for `sync-runtime.py`, `factory_config.py`
   and `runtime_surface.py`. Never execute code from a PR checkout or an unverified export.
4. With `FACTORY_REPO` and `FACTORY_CONFIG` pointing at the original checkout and its config,
   run `FACTORY_ORCHESTRATOR=1 python <scratch>/incoming/scripts/sync-runtime.py
   --preserve-untracked --writers-stopped`. Check the saved paths, count and incoming OID.
   Only then fast-forward that checkout with `git merge --ff-only <oid>` and verify HEAD.
   Run the same verified helper with `--restore-untracked --writers-stopped` instead. Confirm
   restored counts, local history and specs, and that `git ls-files logs/ docs/specs/` is empty.
5. On interruption keep `state/untrack-migration/` intact. Retry preserve at the original
   HEAD or restore at the recorded incoming HEAD. Never overwrite the snapshot. If a writer
   recreated a file, stop and reconcile both copies with the owner, including any `kept-newer`
   report. Only after verification run the usual merged-default install/check and resume writers.

### Daily operation

Job-log schema (`scripts/factory-log.py`, one JSON object per line). Core keys: `ts`, `kind`
(`tick | stage | worker-summary | spawn | prune | blocker | escalated | proposal | sync | merge | drift | cleanup`), `item`, `stage`,
`status`, `duration_s`, `worker`, `error`, `note`, `attempt`, `approved_by`, `approved_at`.
Additive agent detail (#45 S2), omitted when not supplied: `thought` (<= 1200 chars),
`commands` (<= 40 x 200 chars), `tools` (<= 20, sorted), `answers` (<= 3000 chars),
`actions` (`label-add:`/`label-remove:`/`gate:`/`commit:`/`push:`/`pr:`/`tests:`/`findings:`/
`verdict:`/`blocker:`), `tool_calls`. Values pass `log_enrich.sanitize()`: credential shapes and
token-like runs become `<redacted>`; Git evidence can retain a head, commit or push OID.
`thought` is a public work summary, never a private reasoning trace. A worker may self
report with `--thought/--commands/--tools/--answer/--actions/--tool-calls`; the scan extracts
the same fields from `runs/<key>-<stage>-<n>.out` via `--transcript` or
`factory-scan.log_progress(event, transcript=...)`. A complete trailing session summary
produces a `worker-summary` independent of worktree disposal. Only `stage` counts in health.
Commands record attempts. Git and test actions require matching result lines; gate and label
actions come from the scanner. Separate repeated values with commas; escape literal commas as `\,`.

Config keys: `retention_days` (default 1 — job-log events past the daily review window are
purged) and `cleanup_mode` (`dry` reports counts and writes nothing, `apply` deletes; unset or
invalid means `off`, so a fixture config never deletes).
`daily-review.py --cleanup dry|apply|off` overrides the config value for that run. An explicit
dry preview also suppresses `daily-report.json`; normal scheduled reports still publish it.
The scheduled entry point `daily-review-job.py` sets `FACTORY_DAILY=1` for automatic apply. A manual `--cleanup apply`
requires that grant or `FACTORY_ORCHESTRATOR=1`. `FACTORY_STAGE_WORKER`,
a worker cwd or a worker script location overrides both grants and refuses before any writes.

Cleanup gates (`scripts/file_hygiene.py`, daily/orchestrator path only):
- terminal: fresh CLOSED issue with `factory:done` or terminal ledger plus `merge_sha`, or a
  fresh matching project card with Status Done. Never clean a locked, blocked, escalated,
  unresolved, uncollected or landing item. Keep pending handoffs and their worker evidence.
- finished: require recorded pids, all dead, including attempts, Windows children and pending
  records. Keep terminal inventory through subsequent ticks. Recheck under `scan.lock` and
  skip changes since planning. Progress append and rotation share a separate sidecar lock.
- files: exact item slug, stage and recognized scratch suffix only. Remove only a registered
  `runs/wt-<safe>` via Git, never an arbitrary directory. Check its spec against the index
  and HEAD; never guess a same-number control-plane path.
- clone: exact fetch and push origin, clean status, no unmerged work, other worktrees, active
  ledger peers or paginated open factory items. Never remove the control plane. Recheck after
  remote reads and in an exclusively reserved quarantine. A journaled interrupted move can
  only be restored, never swept by name. A foreign or ambiguous slot requires owner inspection.
- branches: verify PR identity, review evidence, remote default and each tip independently.
  Prove missing default commits in an isolated bare repository, not by changing tracking refs.
  Use the checked remote OID as a deletion lease and compare-and-delete the local ref.
  A refused push logs `blocked`, keeps both refs, clone and retry record, and is never rerouted.
- one `kind=cleanup` job-log event per run carrying the counts
  (`logs_purged, ledger_purged, pending_purged, files_removed, worktrees_removed,
  clones_removed, branches_local, branches_remote, blocked, kept`).

Spec proof: with specs untracked, a revision is proven by a bot-marked comment whose first
non-empty line is `Spec #<n> delivered` / `Spec #<n> revised` and whose `created_at >=
run_started_at`. `_revision_report()` accepts a heading naming the item and rejects a heading
naming a different one; the #38 F1 negation guard stays. The commit-on-`docs/specs/` source is
kept only for legacy entries (`entry.spec_local` unset, set by `worker_prompt()` for a spec run).
`worker_prompt()` puts the local file path in `spec` only when it exists in the worktree and
always sets `spec_comment`. Collection, revision, rerun and direct approval bind the newest
fresh, item-bound report by the configured pipeline author. Local reports require the exact
numbered heading, `## Scope` and `## Acceptance criteria` sections, and the complete draft.
Verify the posted body with `factory-scan.py --verify-spec <n>` before releasing the spec lock.
Order the approval and artifact on the same snapshot. Retain the verified comment ID with
the rerun signal, stage and attempt so a downstream clock cannot spend the request twice.
