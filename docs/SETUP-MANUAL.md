# Software Factory — setup guide

Two parts: what is already set (verified against GitHub, below), and what only you can do.

## Already set on my side — verified

| Item | State | Proof |
|---|---|---|
| GitHub auth | `Aethen22`, scopes `repo`, `read:org`, `gist` | `gh auth status` |
| Org access | `aethen22org` membership **admin**, active | `gh api orgs/aethen22org/memberships/Aethen22` |
| Watch scope | 6 repos: `Aethen22/discord-activity-rpgvtt`, `Aethen22/fvtt-docker-runner`, `Aethen22/foundryvtt-automated-polymorpher`, `Aethen22/ambientdoors`, `aethen22org/Infra` (private), `aethen22org/sre-challenge` — push permission true on both org repos | `gh repo list`, `gh api orgs/aethen22org/repos` |
| Labels | 28 factory/type/complexity labels in **all 6 repos** (28/28 each) | `gh api --paginate repos/{repo}/labels` |
| Control plane repo | **`aethen22org/software-factory`** (private) created and pushed: `config.yaml`, `scripts/` (scan, log, daily-review, sync), `skills/software-factory/SKILL.md` + `references/control-plane.md`, `docs/`, `logs/progress.jsonl`, `README.md` | `gh api repos/aethen22org/software-factory/contents` |
| Runtime sync | repo files installed into `$HERMES_HOME/scripts` and `$HERMES_HOME/skills/software-factory` — exactly the prefixes declared in `config.yaml sync_surface:` (#27 §1); `sync-runtime.py --check` reports **DRIFT none**, and your own runtime files show up as `USER-CONFIG`, never copied over (#27 §2) | executed |
| Job log | `logs/progress.jsonl` schema in place: tick, stage, proposal, sync, merge, drift events; tick and stage lines written in test | `daily-review.py --hours 24` produced a report |
| Daily review job | `software-factory-daily-review` (id `6eb72e451792`), every day at 9am, runs `daily-review.py`, files ≤3 proposal issues in the repo, commits the log | `cronjob_manage` created |
| Tick script | `...\hermes\scripts\factory-scan.py`; stdlib-only (no yaml dependency), reports `REPOS 7` with no scan errors; output byte-identical across two runs, so the monitor gate suppresses empty ticks | executed twice |
| Projects board | `aethen22org` board **#1 "Software Factory"** configured: custom fields **Complexity** (low/medium/high), **Work type** (enhancement/bugfix), **Target repo** (text); Status options `Backlog → Triage → Approved → Building → Review → Done` already matched the pipeline | GraphQL create + read-back |
| Cron job | `software-factory-tick` (id `bdea959e7355`), every 10 min, monitor-gated, loads skill `software-factory`, delivers to the Hermes Inbox, `catch_up` on | `cronjob_manage` created; one test fire completed **ok** |
| Coding worker | Codex CLI v0.162.1, *Logged in using ChatGPT* | `codex login status` |
| Behaviour rule | Issues **you** open start triage automatically (no accept comment needed). Issues someone else open get `factory:waiting-acceptance` and wait for `I accept this, software factory start working` | scan logic |

## Manual — only you can do these

1. **Rename one line in `.env`.** The board is configured (below), but your fine-grained PAT is stored as `GH_TOKEN`, and gh treats that as its active credential for **every** call — that token cannot reach private repos (`aethen22org/Infra` returns 403 with it), so after a Hermes restart the tick would lose private repos. Rename the line to `GH_PROJECTS_TOKEN=github_pat_...` in `C:\Users\aethe\AppData\Local\hermes\.env`: the tick uses gh's OAuth keyring for issues/labels/PRs and that PAT only for Projects GraphQL. Then restart Hermes. `.env` is never committed — the repo ships `.env.example` (#27 §5) naming every variable the runtime reads with placeholder values, so a new machine is configured by copying that template.

2. **Delete the probe repository.** Scope testing created `aethen22org/factory-probe-repo` (private). A fine-grained PAT cannot delete or archive repos, so remove it in the UI: repo Settings → Danger zone → Delete this repository. Or keep it as the factory's dry-run target — it currently sits in the watch scope either way.

3. **Nothing to configure for the gateway.** The desktop app launches the gateway as its own child (`gateway_state.json` pid 22872, argv `…agent-payload/hermes_cli/main.py gateway run --quiet`), so it starts when Hermes starts and stops when Hermes closes. Cron ticks run whenever the app is open; while it is closed nothing ticks, and `catch_up` runs the missed tick once on reopen. Caveat: if you use the CLI/TUI (`hermes chat`) without the desktop app, no gateway is running, so start one with `hermes gateway run` for that session — do not add a Windows startup task unless you want the factory running with no Hermes open.

4. **Keep this machine reachable for git.** Every clone and new repo lands in `C:\github`; the coding stage pushes over HTTPS using the gh credential helper already configured (`credential.https://github.com.helper = gh auth git-credential`). No action needed unless that helper gets removed.

5. **Watch your Codex quota.** The coding stage prefers GPT/Codex and falls back to Strata (local) when tokens are unavailable. Quota exhaustion isn't an error, but it changes how fast and how well the coding stage runs. Nothing to configure — just know it.

6. **Optional but recommended: branch protection.** On each watched repo, Settings → Branches → protect `main`/`master`, require a PR and passing checks. Merges already require your `factory:approve-merge` tag plus green `gh pr checks`; this makes a mistake impossible rather than merely unlikely.

7. **Local model availability for the fallback.** If Strata isn't running when Codex quota is out, the coding stage stalls. Keep the local model service up if you want the fallback to work.

8. **Do not use `factory:*` tags for anything else.** Gate tags (`factory:approve-triage`, `factory:approve-spec`, `factory:approve-merge`, `factory:revise-triage`, `factory:revise-spec`, `factory:abort`) count only when the labeling actor is you; tags from anyone else are ignored, but a stray tag on a live item still changes the digest and wakes an agent.

## Driving it

1. Open an issue in any watched repo (or a card on the Software Factory board for a new repo).
2. Next tick (≤10 min) labels it `factory:queued`, spawns triage with `factory:working-triage`, then posts the triage JSON comment + `enhancement`/`bugfix` + `complexity-*` + `factory:awaiting-approval`.
3. You add `factory:approve-triage` (or `factory:revise-triage` plus a comment with your notes).
4. Spec stage writes the spec comment + `docs/specs/issue-N.md`, then `factory:spec-approval`. You approve or revise.
5. Coding: branch `factory-<repo>-<issue>`, PR opened, `factory:coding` then `factory:review`.
6. Review ↔ adversary loop. If a thread reaches 3 reviewer turns, `factory:escalated` + a comment mentioning you, and that PR stops.
7. You add `factory:approve-merge` → rebase only on the checked PR head (green checks, clean, no open threads). After GitHub confirms the landing tip: issue closed, `factory:done`, card to `Done`.

Anyone else's issue: post exactly `I accept this, software factory start working` on it before anything happens.

## If something misfires

- `hermes cron list` shows the tick; `hermes cron pause <id>` stops it, `resume` restarts.
- Stuck item: remove the `factory:working-*` label, or wait 40 min — the scan marks it `factory:blocked` and pings you.
- Rebuild state: delete `ledger.json`; labels are authoritative and the next scan reconstructs everything.
- A stuck stage never merges on its own — approval is yours.
- Runtime drift ping: the tick posts a bot-marked comment listing `USER-CONFIG` files (yours, never written by the sync) and asks per file for `keep-runtime` or `adopt-repo`. Answering is a decision, not a fix: keep or delete the file, or commit it in the repo so sync owns it. Anything unanswered shows up in the 9am report as `drift pending_owner_decisions`.
