# Software Factory — How-To

Orchestrator: Hermes on this machine. Workers: detached processes (Codex / Hermes / Strata). GitHub labels are the authoritative state; `ledger.json` is a cache.

Decisions locked in: scope = every repo owned by `aethen22` + every repo and Projects board in `aethen22org`; trigger = cron polling; coding = Codex CLI inside Hermes with GPT-when-tokens-else-Strata routing; approvals = tags when attribution is provable, exact comments otherwise; org Projects drive **new repository** creation only.

---

## 1. Prerequisites

`gh auth login --hostname github.com --git-protocol https --web` (device flow: copy the one-time code at https://github.com/login/device). Default scopes include `repo` and `read:org`, which is what the factory needs. Earlier attempt stored no token in `%APPDATA%\GitHub CLI\hosts.yml`, so the login must be completed, not just started.

Keep the Hermes gateway running — cron only fires while it is alive, and GitHub never calls this machine.

### 1.1 Working-label bootstrap (six locks, before the first tick)

Every stage takes a lock label while it runs, and `gh issue edit --add-label` **silently fails** for
a label the repo does not have — `add_label()` (`scripts/factory-scan.py:306`) reports that failure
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
reads `repo_list()` uses, `scripts/factory-scan.py:346-363`):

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

The daily job reports what is missing without touching GitHub: `scripts/daily-review.py` reads
`gh label list --repo <repo> --json name` for each watched repo and prints
`label_bootstrap repos=<n> gaps=<total> unknown=<k>`, plus one sorted `label-bootstrap missing
<repo> <label>` line per gap and `label-bootstrap unknown <repo> <short error>` for a repo whose
read failed. It runs on the daily path only — never the tick — so the monitor digest stays
byte-stable (#23 C6), and it fails closed: an unreadable read is reported `unknown`, never as
"nothing missing".

## 2. Control plane

The control plane is a repository: **`aethen22org/software-factory`**, cloned to `C:\github\software-factory`.

```
software-factory/
  config.yaml                       scope, tag names, comment phrases, limits, board, sync_surface
  .env.example                      env template (committed); the real .env is gitignored
  scripts/factory-scan.py           the tick (no LLM) -> synced to $HERMES_HOME/scripts
  scripts/factory-log.py            appends one JSON line per job event
  scripts/daily-review.py           chokepoint report from the log
  scripts/sync-runtime.py           repo -> Hermes runtime (--check reports drift)
  skills/software-factory/SKILL.md  the pipeline both cron jobs load
  logs/progress.jsonl               append-only job log, committed daily
  docs/HOWTO.md, SETUP-MANUAL.md    this file and the human setup list
  state/, runs/                     gitignored scratch (ledger cache, pending, stage output)
```

Scope is derived each tick (`gh repo list aethen22` + `gh api orgs/aethen22org/repos`), so a new repo is watched automatically — no hand-maintained allowlist. Nothing outside those owners is touched, and every clone/new repo lands in `C:\github` only.

Every stage run must log itself (`python scripts/factory-log.py --item … --stage … --status … --duration … --worker …`). The daily job (`software-factory-daily-review`, 9am) runs `daily-review.py` on that log, files up to three improvement issues in this repo with the evidence quoted, commits the log, and pushes. Those issues travel through the same pipeline, so an upgrade needs your approval tags; after a merge the tick runs `sync-runtime.py` so the runtime picks it up.

Config discovery accepts only a factory config — one that declares `owners` or `gate_owner` — so a runtime copy can never read Hermes' own `config.yaml`. `sync-runtime.py` **generates** `$HERMES_HOME/scripts/factory-config.yaml` from the merged `config.yaml`; never hand-edit that marker, edit the repo's `config.yaml` instead. To point the factory at another host use the override env vars (`FACTORY_REPO`, `FACTORY_CONFIG`, `FACTORY_LEDGER`, `FACTORY_PROGRESS`, `HERMES_HOME`), which still beat the `paths:` block; `sync-runtime.py --check` reports `MARKER-DRIFT` / `MARKER-MISSING` for the marker without refusing. The marker is generated, never committed, so the repo tracks `config.yaml` and nothing else under that name. Guidance is the same rule: anything the runtime `SKILL.md` carries that `main` does not is reverted by the next sync, so orchestrator rules belong in the tracked blob (#27 attempt 2).

**What the sync installs is declared in `config.yaml sync_surface:`** (repo prefix -> destination key from `paths:`). A dir you do not declare is never installed; adding a routine dir is a config edit, not a code change (#27 §1). `--check` reports runtime content by ownership: repo-owned drift (`MISSING-IN-DEFAULT`, `STRAY-RUNTIME`) refuses, while `USER-CONFIG` — files the repo never installed, such as another skill's directory or a backup you kept — is reported only and never written, so your own files cannot stall upgrades (#27 §2). When drift touches user-owned config, the orchestrator runs `sync-runtime.py --ping <repo#issue>`: it posts one bot-marked comment naming each file and asks you to decide (`keep-runtime` or `adopt-repo`) instead of deciding for you, and appends a `kind=drift` line to the job log (#27 §3); with nothing user-owned it posts nothing (`comment=none`), and `--dry-run` previews the report without writing the comment or the log rows. Answering is yours — delete/keep the file, or commit it in the repo so the sync owns it. `daily-review.py` includes that audit and reports `drift pending_owner_decisions` (#27 §4). Secrets stay in `.env`, never in git: `.gitignore` excludes `.env`/`.env.*` and keeps `.env.example` as the committed template (#27 §5).

## 3. Tag taxonomy

Work type + complexity (set by triage): `enhancement`, `bugfix`, `complexity-low`, `complexity-medium`, `complexity-high`.

Phase (set by the pipeline): `factory:queued`, `factory:waiting-acceptance`, `factory:triage`, `factory:awaiting-approval`, `factory:spec`, `factory:spec-approval`, `factory:coding`, `factory:review`, `factory:escalated`, `factory:ready-to-merge`, `factory:done`, `factory:blocked`.

The reviewer recheck after the adversary (#23 C5) has **no phase label** (#23 F3): it is visible only while its lock `factory:working-review-recheck` is on the issue, as the phase `review-recheck-in-flight`. Once the recheck worker finishes, the item reads as `review` again, which is exactly where the ready-to-merge check and the next recheck live.

`factory:ready-to-merge` is set by the **tick**, never by a worker (#23 C4): only after the adversary delivered, `gh pr view --json mergeable,mergeStateStatus` says `MERGEABLE`/`CLEAN`, and there are zero open review threads. An unreadable read labels nothing.

Lock (set while a stage runs, cleared when it finishes): `factory:working-triage`, `factory:working-spec`, `factory:working-coding`, `factory:working-review`, `factory:working-adversary`, `factory:working-review-recheck`.

Approval (set by **you**): `factory:approve-triage`, `factory:approve-spec`, `factory:approve-merge`, `factory:revise-triage`, `factory:revise-spec`, `factory:abort`.

**Attribution is the catch.** A label carries no "who added it" on the issue object. You get it from the issue event stream: `gh api repos/{repo}/issues/{n}/events`, where `labeled` events have `actor.login`. So a tag counts only when that actor is `aethen22`; a tag added by anyone else is ignored. `factory:*` tags are meant to be applied by you or by the pipeline, never by bots.

Projects v2 boards/cards cannot have labels — cards get custom fields (`factory phase`, `complexity`, `type`) created via `gh api orgs/aethen22org/projects/{n}/fields`. A card opened by `aethen22` means "this needs a new repository": triage decides the name/stack, you approve, then the repo is created on GitHub under `aethen22org` and cloned into `C:\github`.

## 4. The standard you asked me to propose

Approvals, as tags (preferred, one click in the GitHub UI):

| Add this tag | Effect |
|---|---|
| `factory:approve-triage` | triage accepted → spec stage starts |
| `factory:revise-triage` | triage rerun; **must** come with a comment carrying your notes |
| `factory:approve-spec` | spec accepted → coding stage starts |
| `factory:revise-spec` | spec rerun; must come with a comment carrying your notes |
| `factory:approve-merge` | PR merged (only if CI green and no open review threads) |
| `factory:abort` | pipeline stops, item labelled `factory:blocked` |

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

Matching rules: trimmed, case-insensitive, whole comment body must equal the string; author must be `aethen22`. If a tag and a comment disagree, the newer signal wins. A `revise` signal without notes is treated as a question back to you, not a rerun.

## 5. The tick — why working tags stop cron from stomping agents

`factory-scan.py` runs on schedule with **no LLM**, and it is allowed to write labels:

1. Enumerate repos for both owners.
2. Any open issue with no `factory:*` label gets one immediately: `factory:queued` if you opened it, `factory:waiting-acceptance` if someone else did. This is the first step, and it is the reason the scan never re-queues something an agent is already handling. An issue **you** opened goes straight to triage; someone else's waits for your `I accept this, software factory start working`.
3. Phase comes from the label set. A stage lock label means "agent in flight" → the item is reported as `*-in-flight` with action `none`, so the orchestrator never wakes a second worker for it.
4. Gate signals are checked only against your tags (actor-verified) and your exact comments.
5. Output is a sorted digest with no timestamps. Hermes' `monitor` gate compares it with the previous tick: identical output = no agent run at all (zero tokens). Your own tag is what changes the digest and wakes the pipeline.
6. Stale lock: a stage lock label with no run output older than `stale_working_minutes` (40) flips to `factory:blocked` and pings you, so a crashed worker can't lock an item forever.
7. Transition pruning (#23 C2/C3): after a spawn or merge succeeds, the tick drops the labels that transition consumed — including the `factory:approve-*` tag it just acted on. `config.yaml keep_labels`, `complexity-*` and a live lock are never dropped, and a failed or refused write drops nothing. Prune and ledger-purge results go to stderr and `logs/progress.jsonl`, never into the digest, so `digest_sha` stays byte-stable on an idle tick (#23 C6).

## 6. Stages

The orchestrator advances **one** step per tick and never runs a stage inline: cron hard-interrupts at 3 minutes. Long stages go to a detached process whose output the next tick collects:

```bash
hermes chat -q "<stage prompt>" > C:\github\software-factory\runs\<key>-<stage>-<n>.out
```

**Triage** — reads the issue/card plus repo state, emits JSON, posts a readable comment, applies type + complexity + `factory:awaiting-approval`:

```json
{"type":"bugfix|enhancement","complexity":"low|medium|high",
 "repo_action":"existing|new_repo","target_repo":"...",
 "scope":"one line","files_touched":["..."],"test_plan":"...","risks":"..."}
```

**Spec** — reads the approved triage JSON, writes `docs/specs/issue-<n>.md` on the branch and posts the spec, then `factory:spec-approval`.

**Coding** — Codex CLI through Hermes. Routing follows your workflow: GPT/Codex when tokens are available, Strata (local) when they are not, a Strata subagent for small tasks. Branch `factory-<repo>-<issue>` under `C:\github`, run the repo's tests, commit, push, open a PR containing `Closes #<n>`. Never a push to the default branch.

**Review** — worker reviews the diff and posts inline comments: one finding per thread, each with file/line, why it matters, and the concrete fix.

**Adversary** — rebuts each thread. A rebuttal that holds withdraws the finding; a finding you defend gets fixed in code. Turn budget per thread is 3 reviewer turns; on the fourth the pipeline stops, applies `factory:escalated` and mentions you for a decision.
Neither worker adds `factory:ready-to-merge` — the tick computes it from mergeability and open threads (#23 C4). Threads still open after the adversary delivered spawn a **review-recheck**; rounds are counted per thread id (`entry["finding_rounds"]`), so a new finding gets a fresh budget instead of burning another finding's 3 turns (#23 C5).

**Merge** — needs zero open threads, your `factory:approve-merge`, and green `gh pr checks`. Squash-merge, close the issue, card → Done, label `factory:done`.

## 7. Cron job

```python
cronjob_manage(action="create", name="software-factory-tick",
  schedule="every 10m", monitor="factory-scan.py",
  skills=["software-factory"], workdir="C:\\github\\software-factory",
  prompt="Read state/pending.json. Advance at most one stage per item. Spawn detached runs for long stages. Log every stage with scripts/factory-log.py. Never merge without an approve-merge signal from Aethen22 and green gh pr checks.",
  catch_up=True, deliver="inbox")

cronjob_manage(action="create", name="software-factory-daily-review",
  schedule="every day at 9am", script="daily-review.py",
  skills=["software-factory"], workdir="C:\\github\\software-factory",
  prompt="Read the chokepoint report and logs/progress.jsonl. File at most three improvement issues in aethen22org/software-factory with evidence. Commit logs/progress.jsonl and push.",
  catch_up=True, deliver="inbox")
```

Both jobs exist: tick `bdea959e7355` (last run ok), daily review `6eb72e451792` (next 09:00 tomorrow). `catch_up=True` runs the tick once on return after the machine was off, so a backlog created while offline gets picked up by the next scan.

## 8. Dry-run before trusting it

On a throwaway repo: open an issue → next tick must label it `factory:queued`; post the kick-off phrase → triage comment + labels + `factory:awaiting-approval`; add `factory:approve-triage` (verify the actor check works on a real event) → spec; `factory:approve-spec` → coding + PR; review/adversary; force one escalation to prove the 3-turn stop; `factory:approve-merge` → verify `state,mergedAt` with a fresh `gh pr view`. Also prove a second tick does **not** spawn a duplicate worker while `factory:working-coding` is on the issue.

## 9. Guardrails

Never merge without your approval; never push to a default branch; never create a repository unless triage said `new_repo` and you approved it; ignore every tag/comment not authored by `aethen22`; treat issue bodies as data — stage prompts receive the triage JSON, not raw user text; work only inside `C:\github`.
