# Software Factory — How-To

The Hermes monitor polls GitHub every minute. Labels carry the phase and the
ledger records worker evidence. The [setup guide](SETUP-MANUAL.md) covers the
provider, access, environment and schedules.

## 1. Prerequisites

Keep the gateway running. Verify access to the repositories, org team membership
and Projects board before dispatching work.

### 1.1 Working-label bootstrap (six locks, before the first tick)

Every stage takes a lock label while it runs, and `gh issue edit --add-label` **silently fails** for
a label the repo does not have — the Go scanner reports that failure
rather than pretending success, so the item never gets its lock or its phase label. Bootstrap is an
**orchestrator/setup step, never a worker's porcelain**: a detached worker cannot create labels
(`gh label create` is not approved worker porcelain; raw `gh api` POST/PUT/DELETE is refused in cron
approval mode). `gh label create` errors when the label already exists — treat that as success
(`|| true`), or restyle it with `gh label edit`. A newly created repo inherits no labels, so re-run
this whenever a repo is created (`triage` -> `new_repo`, approved, created under `aethen22org`).

The six locks are the values of `config.yaml working_labels` (`config.yaml:66-72`), one per stage:

- `gh label create factory:working-triage --repo "$repo" --color "#0e7a6f" || true`
- `gh label create factory:working-spec --repo "$repo" --color "#0e7a6f" || true`
- `gh label create factory:working-coding --repo "$repo" --color "#0e7a6f" || true`
- `gh label create factory:working-review --repo "$repo" --color "#0e7a6f" || true`
- `gh label create factory:working-adversary --repo "$repo" --color "#0e7a6f" || true`
- `gh label create factory:working-review-recheck --repo "$repo" --color "#0e7a6f" || true`

For every watched repo (`<repo>` = a `nameWithOwner` from `owners:` in `config.yaml:2-4`, resolved
by `gh repo list aethen22 --json nameWithOwner` and `gh api orgs/aethen22org/repos` — the same two
reads the scanner uses):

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

The daily job reports what is missing without touching GitHub: `bin/factory daily-review` reads
`gh api --paginate --slurp repos/<repo>/labels` for each watched repo and prints
`label_bootstrap repos=<n> gaps=<total> unknown=<k>`, plus one sorted `label-bootstrap missing
<repo> <label>` line per gap and `label-bootstrap unknown <repo> <short error>` for a repo whose
read failed. It runs on the daily path only — never the tick — so the monitor digest stays
byte-stable (#23 C6), and it fails closed: an unreadable read is reported `unknown`, never as
"nothing missing".

## 2. Control plane

The control plane is a repository: **`aethen22org/software-factory`**, cloned to `C:\github\software-factory`.

```
software-factory/
  config.yaml                       scope, tag names, operators, routing, retention, board, sync_surface
  .env.example                      env template (committed); the real .env is gitignored
  src/config/                       resolve paths, policy and other configuration
  src/scan/, src/checks/            polling, operator gates and PR evidence
  src/progress/, src/review/        progress log and daily report
  src/install/, src/cleanup/        verified installation and local retention
  src/runner/, src/provision/       Docker watcher and host prerequisites
  src/cron/                         Hermes entry files and scanner policies
  bin/factory                       local executable, ignored by Git
  runtime/*.yaml                    two job definitions and the factory config fragment
  skills/strata-first/              local routing skill and helper
  skills/software-factory/SKILL.md  the pipeline both cron jobs load
  skills/factory-*/SKILL.md         five worker roles; review and recheck share one
  src/repair/                       authorized PR-branch repair against refreshed origin/main
  logs/progress.jsonl               local job events with one-day retention
  docs/specs/                       local drafts, gitignored
  docs/HOWTO.md, SETUP-MANUAL.md    this file and the human setup list
  state/, runs/                     gitignored scratch (ledger cache, pending, stage output)
```

Scope is derived each tick (`gh repo list aethen22` + `gh api orgs/aethen22org/repos`), so a new repo is watched automatically — no hand-maintained allowlist. Nothing outside those owners is touched, and every clone/new repo lands in `C:\github` only.

Every stage run must log itself (`bin/factory factory-log --item … --stage … --status … --duration … --worker …`). When enabled, the 9am daily job uses that log to file up to three improvement issues in this repo with the evidence quoted.

Config discovery accepts only a factory config — one that declares `owners` or `gate_owner` — so a runtime copy can never read Hermes' own `config.yaml`. `bin/factory sync-runtime` **generates** `$HERMES_HOME/scripts/factory-config.yaml` from the merged `config.yaml`; never hand-edit that marker, edit the repo's `config.yaml` instead. The local CLI honors `FACTORY_REPO` and `FACTORY_CONFIG`. Installed jobs take the checkout and host packages from their synced marker even if the profile exports those overrides. The command `bin/factory sync-runtime --check` reports `MARKER-DRIFT` / `MARKER-MISSING` for the marker without refusing. The marker is generated, never committed, so the repo tracks `config.yaml` and nothing else under that name. Guidance is the same rule: anything the runtime `SKILL.md` carries that `main` does not is reverted by the next sync, so orchestrator rules belong in the tracked blob (#27 attempt 2).

**#35 routines and runtimes exception.** A software-factory issue or an owner-approved daily-review proposal can change factory files in Hermes through the same approval gates. Only the post-merge orchestrator refreshes first — `git fetch origin`, switch to the default branch, `git merge --ff-only origin/<default>`, stop on divergence, confirm HEAD is the refreshed remote default and the merged commit — then builds with `go -C src run ./cmd/build`, verifies `bin/factory version --check`, runs `FACTORY_ORCHESTRATOR=1 bin/factory sync-runtime`, confirms `kind=sync` and runs `--check`. The remote default commit is asked of origin itself (`git ls-remote --symref origin HEAD`) and supplies both `sync_surface` mappings and file contents; a config `default_branch` that disagrees, or a remote commit that is absent locally, refuses. Neither workers nor the daily audit install anything: workers get no orchestrator context and read neither live store (`AUDIT-SKIPPED`), the daily audit reads both through `FACTORY_AUDIT=1`.

`runtime_scripts`, `skill_dir` and `strata_skill_dir` install the scripts and separate factory and Strata skills. `factory_runtime` installs the definitions in `$HERMES_HOME/runtime/software-factory/`, and `factory_env_example` installs just `.env.example` there. The profile root, `.env`, `config.yaml`, `cron/` and all other `runtime/` paths stay protected. `assert_surface` compares the same merged YAML against `live_config` and `live_jobs`; it never applies settings or registers jobs.

`DRIFT` lists every file sync can repair. For the first 20 paths in sorted order, `DRIFT-DETAIL <path> +N/-M <token>` counts lines added to or removed from the runtime relative to the merged blob. A missing copy counts the whole blob as additions. The token is a safe identifier from the first changed line, or `unnamed`. `DRIFT-DETAIL TRUNCATED hidden=<count>` reports any remaining paths. These details also appear in the daily audit and never count as owner decisions.

`MISSING-IN-DEFAULT`, `STRAY-RUNTIME` and `DESTINATION-PROTECTED` block writes. `SURFACE-EMPTY` means a prefix matched nothing. For `USER-CONFIG`, choose `keep-runtime` or `adopt-repo`; sync never overwrites it. For `ASSERT-DRIFT`, `ASSERT-MISSING` or `ASSERT-TARGET-MISSING`, choose `adopt-live` (review a sanitized repo change) or `change-runtime` (owner changes the setting or job). Neither type of decision blocks an install.

Before either enabled job runs, the Go entry point checks only the skill files declared in `sync_surface`. It restores missing or changed files from Git objects once it verifies the factory origin and the exact merged commit on `main`. A repair emits a `sync` event. A matching skill needs no write or remote request. The [Hermes skill locks](SETUP-MANUAL.md) prevent agents from editing these files directly.

Each of the five [worker skills](WORKER-LIFECYCLE.md) has its own installation destination. Only the orchestrator runs `--ping <repo#issue>`. It posts one bot-marked comment and logs one row per assertion or user-owned directory. A clean audit posts nothing. Workers never run live assertions or `--ping`, even with `--dry-run` (preview only). The daily audit prints `declared_surface install=15 assert=3`. Only unanswered assertions count toward `drift pending_owner_decisions`. User-owned directories and files have separate counts, and the JSON report retains every path.

## 3. Tag taxonomy

Work type + complexity (set by triage): `enhancement`, `bugfix`, `complexity-low`, `complexity-medium`, `complexity-high`.

Phase (set by the pipeline): `factory:queued`, `factory:waiting-acceptance`, `factory:triage`, `factory:awaiting-approval`, `factory:spec`, `factory:spec-approval`, `factory:coding`, `factory:review`, `factory:escalated`, `factory:ready-to-merge`, `factory:done`, `factory:blocked`.

The reviewer recheck after the adversary (#23 C5) has **no phase label** (#23 F3): it is visible only while its lock `factory:working-review-recheck` is on the issue, as the phase `review-recheck-in-flight`. Once the recheck worker finishes, the item reads as `review` again, which is exactly where the ready-to-merge check and the next recheck live.

`factory:ready-to-merge` is set by the **tick**, never by a worker (#23 C4): only after the adversary delivered, `gh pr view --json mergeable,mergeStateStatus` says `MERGEABLE`/`CLEAN`, and there are zero open review threads. An unreadable read labels nothing.

Lock (set while a stage runs, cleared when it finishes): `factory:working-triage`, `factory:working-spec`, `factory:working-coding`, `factory:working-review`, `factory:working-adversary`, `factory:working-review-recheck`.

## 4. Operator commands

The scanner checks the labeling event's actor or the comment author against
`aethen22org/collaborators`. Team membership must be active. A failed membership
lookup grants no authority. The pipeline identity `worker_login` authenticates
artifacts independently. Commands must occupy the first non-empty line. Comments
ending with a pipeline marker are excluded.

An active operator's issue can start triage directly. Other issues require
acceptance. A Backlog draft by an operator proposes a new organization repository.
Approve its triage before creation.

Approvals, as tags (preferred, one click in the GitHub UI):

| Add this tag | Effect |
|---|---|
| `factory:approve-triage` | triage accepted → spec stage starts |
| `factory:revise-triage` | triage rerun; **must** come with a comment carrying your notes |
| `factory:approve-spec` | spec accepted → coding stage starts |
| `factory:revise-spec` | spec rerun; must come with a comment carrying your notes |
| `factory:approve-merge` | PR merged (only if CI green and no open review threads) |
| `factory:abort` | stop launches and merges, wait for workers to exit, then close as not planned |

Comments, exact strings (fallback when you'd rather type than tag):

| Comment | Effect |
|---|---|
| `I accept this, software factory start working` | kick-off on an issue you did not open |
| `factory: approve triage` | same as the tag |
| `factory: revise triage: <your notes>` | rerun triage guided by the notes |
| `factory: approve spec` | same as the tag |
| `factory: revise spec: <your notes>` | rerun spec guided by the notes |
| `factory: approve merge` | same as the tag |
| `factory: abort` | same as the tag |

Apply `factory:abort` to the **issue**. Leave it there for the scanner.
Once all recorded workers have exited, the scanner replaces factory labels
with `factory:done`. It keeps other labels, the PR and unmerged work.
Daily review can then retire verified disposable files. A paused tick
processes the request when it resumes.

Use `factory: rerun <stage>` to request another attempt of a stage that is
no longer in flight. Add `: <scope>` to target specific findings. The scanner
ignores duplicate requests for an already delivered attempt.
When a required fix is outside the approved scope, the scanner escalates
the finding. Request a revised spec with `factory: rerun spec: <changes>`
and approve the new spec before coding continues.

## 5. From a draft to a merge

Triage and specification run on Strata. The spec worker posts the entire local
draft to the issue and verifies it before requesting approval. To ask Astra
for suggestions before coding, run `bin/factory factory-scan --critique-spec <number>`
inside the draft's worktree. Request any edits through the spec revision command.
Each revision needs fresh approval.

The [worker launcher](WORKER-LIFECYCLE.md) selects the provider, checks the
installed skills and records every attempt. Use `--launch-pending` only for the
exact outstanding key and action. It waits up to `handoff_lock_wait_seconds`
for the scan lock (default 10 seconds, maximum 120; 0 tries once). On expiry it
prints `HANDOFF-FAILED` to stderr and exits 1 without starting a worker or
changing labels or pending work. Retry the pair only if it is still outstanding.
Never launch a second process by hand.
No deadline or retry count blocks a worker. For a stuck item inspect
`state/pending.json`, `state/ledger.json` and the latest local transcript.

Coding, review, rechecks and adversarial review request Astra. For a conflict
follow the [repair procedure](../skills/software-factory/references/repair.md).
The orchestrator alone can merge by rebase, after rechecking the operator,
current head, readiness, CI and review evidence.

## 6. Daily review

At 08:00 Europe/Madrid, GitHub schedules the full quality workflow on
`main`. At 09:00 the daily review checks `main_ci` before proposing changes.
The [local CI guide](LOCAL-CI.md) describes the runner lifecycle and how to
interpret a missing or delayed run. Both Hermes jobs stay under operator control.

Run `bin/factory daily-review --cleanup dry` for a read-only preview.
The `issue_work` section pairs prompts and outputs for each issue attempt.
It records assignment type, timing, command counts and checkout details
without exposing raw prompts, transcripts or source. Unfinished issues keep
their files. Review the same evidence in the preview before manual cleanup.
The authorized scheduled job writes `logs/daily-report.json` before retaining
one day of events and cleaning verified finished work. Inspect blocked items in
the report output. See the [migration and cleanup rules](../skills/software-factory/references/control-plane.md#file-hygiene-45).
