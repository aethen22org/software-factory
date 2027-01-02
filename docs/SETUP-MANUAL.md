# Set up Software Factory

## Repository and access

1. Install Git, Bash (Git Bash on Windows), GitHub CLI, Go 1.26+, Python and Hermes. Clone the control plane and check
   `local_root` and `paths` in [config.yaml](../config.yaml). When upgrading from
   tracked logs and drafts, use the [one-time migration](../skills/software-factory/references/control-plane.md#one-time-untrack-migration)
   before updating the checkout.
2. Authenticate `gh` with access to the watched repositories and organization
   memberships (`read:org` for a classic OAuth token). Check the configured team
   slug with `gh api orgs/aethen22org/teams/collaborators/memberships/<login> --jq .state`
   for a known operator. Only `active` grants authority. Set `worker_login` to
   the account publishing factory evidence. Its identity alone grants no approvals.
3. Use [.env.example](../.env.example) as a template for the private Hermes
   environment. Keep the Projects token in `GH_PROJECTS_TOKEN`. Check the
   [six working labels](HOWTO.md#11-working-label-bootstrap-six-locks-before-the-first-tick)
   in every watched repository.
4. Follow [the build and test steps](../README.md#build-and-test). Only the post-merge orchestrator
   installs the verified remote default using [the sync procedure](HOWTO.md#2-control-plane).
   Check for drift with `bin/factory sync-runtime --check` in that context.

## Hermes profile and jobs

Use [the configuration fragment](../runtime/hermes-config.fragment.yaml) to verify the
local provider and fallback list. Serve `gyro-gyro-s` at `http://127.0.0.1:47831/v1`.
Keep all fallbacks local. The launcher checks Strata before triage or specification
and refuses an unsafe or unavailable route. Configure `openai-codex` access for
coding, PR review, adversarial review and optional spec critique.

Keep `agent.run_budget_seconds` unset. `HERMES_CRON_TIMEOUT=0` disables the Hermes
cron agent idle deadline across the profile. Hermes separately limits the script
processes. Detached workers run outside those processes.
Individual GitHub requests and Git probes have finite waits so failures can be
reported and retried on a later scan.

The owner manages both schedules in Hermes. Sync compares the reviewed definitions
with live settings and never registers, enables or changes a job.

After the initial sync, protect each managed skill in the active Hermes profile.
Repeat for new skill directories added to `sync_surface`. The lock blocks agent
edits while preserving reads and repository updates.

```powershell
foreach ($name in 'software-factory','factory-triage','factory-spec','factory-coding','factory-review','factory-adversary','strata-first') {
    hermes curator lock $name
}
```

- [Tick](../runtime/cron-tick.yaml) runs `factory-scan.sh` every minute while
  the gateway is running. Set `no_agent: true`, clear the old monitor and use
  local delivery. Hermes Inbox requires an agent session. Only the daily job
  can retire finished worktrees and branches.
- [Daily review](../runtime/cron-daily-review.yaml) is defined for 09:00 on
  `strata-local`. Both definitions expect enabled jobs. Preview `bin/factory daily-review --cleanup dry`
  from the control plane before enabling cleanup. Check the proposed items,
  branches and paths. The scheduled entry point `daily-review-job.sh` starts the Go CLI, which sets
  `FACTORY_DAILY=1` only in the daily process. Keep that variable out of the
  shared profile. A manual `bin/factory daily-review` run just publishes the report.
  The explicit preview writes neither the report nor cleanup changes.

The report and log live in `logs/`. The [retention rules](../skills/software-factory/references/control-plane.md#daily-operation)
describe which files, checkouts and branches are eligible and what prevents removal.
