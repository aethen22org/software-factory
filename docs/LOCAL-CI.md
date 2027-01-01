# Software Factory on Docker Desktop

The host runs one job at a time, registering a new Linux x64 runner for
each job. The manager removes the registration and Compose project after
the listener exits. No runner registration should remain while idle.

## First run

[Build the Go CLI and check the host packages](TOOLSET-INSTALL.md) from
the trusted checkout. Start Docker Desktop in Linux container mode with
Compose v2. Authenticate GitHub CLI with repository administration access.
Keep that credential on the host. A separate authorized publisher needs
permission to update workflow files. Never grant that access to workers.

```powershell
docker build -f docker/runner/Dockerfile -t software-factory-ci:local .
.\bin\factory.exe runner-manager --check
.\bin\factory.exe runner-manager --smoke
.\bin\factory.exe runner-manager --smoke factory-sonar
```

With the watcher stopped and queue empty, both smoke tests register and
remove a real runner under a unique label. The second also waits for Sonar
on loopback. A smoke test cannot qualify a PR. Rebuild the image when the
approved factory release, dependency pins, rules or Dockerfile change.

## Daily checks on main

GitHub schedules the factory workflow at 08:00 Europe/Madrid on the
default branch, one hour before the 09:00 Hermes review. From 08:15 the
first enabled tick checks for a missing or stale scan. It verifies the
caller on main before dispatching a replacement and records the date in
`state/main-ci.date`. A failed request can retry. A pending or failed
scheduled run remains authoritative. Keep `--daily` on factory caller
updates and checks. Other repositories use the PR trigger only.

The first enabled, installed factory job starts the watcher. Subsequent
ticks renew its 150-second lease and retry failed startup. The installed
watcher exits on an empty queue so Windows can update the binary between
ticks. Manual `--watch` keeps polling. Once the job is
paused or the lease expires, the watcher stops registering new runners.
An active job can finish and clean up. No Windows sign-in task is needed.
Keep the tick enabled for recovery. Public CI runs on GitHub independently
of Docker Desktop. Private jobs need the host and Docker Desktop online.

The review checks today's scheduled run or a verified fallback against the current
`main` SHA and approved caller. Only a successful latest attempt with all
six checks green counts as `passed`. The `main_ci` section of
`logs/daily-report.json` distinguishes failed, pending, missing, stale
and unavailable results. Follow the run link to investigate. On the first
attempt, matching security and Sonar artifacts supply up to eight
unexcepted findings per failed job. Raw logs stay out of reviewer input.
Preview with `.\bin\factory.exe daily-review --cleanup dry` without
starting the watcher or replacing the report.

## Validate a PR

1. Review the pinned release of `.github/workflows/shared-quality.yml`.
   Confirm that the SHA-256 in `config.yaml` matches the LF bytes of the
   generated `.github/workflows/quality.yml` in Git.
2. Run `go -C src test -timeout=0 -cover ./...` on Windows to exercise
   native process handling. Run `python -B -m unittest discover -s tests`
   for the advisory Hermes pilot bridge.
3. Open a same-repository PR targeting `main`. CI checks out the exact PR
   head without saving credentials. Use the factory-managed watcher or,
   while it is off, run `.\bin\factory.exe runner-manager --once factory-ci`
   for one queued job. Use `--once factory-sonar` for Sonar.
4. Verify `lint-workflow`, `coverage`, `security`, `controls` and `sonar`.
   The aggregate `quality / factory-quality` requires all five to succeed
   on this revision. A skipped job or changed head invalidates the result.
   See the [quality policy](QUALITY-GATES.md) for coverage and controls.
5. Confirm the factory PR, negative controls and operator review all pass
   before adding another repository. Keep public PRs, forks and deployment
   jobs on separate infrastructure.

## Add or update a private repository

Follow the [enrollment procedure](../skills/software-factory/references/control-plane.md#quality-workflow-enrollment-and-maintenance)
for setup and every pin update. Check **Settings → Actions → General →
Access** on software-factory and the caller's allowed actions. Sharing a
private workflow may give other eligible organization repositories access.
Review that scope before enabling it.

Use `bin/factory quality-workflow --pin <release-sha> --repo-path <checkout>`
from the trusted factory checkout. Add `--previous-pin <old-sha>` to
upgrade an exact managed caller, or `--check` to verify it without changes.
Use the printed SHA-256 for the reviewed enrollment. The generator refuses
to overwrite unrelated workflow changes.

Factory jobs build and verify the CLI from the candidate sources. Product
jobs use `/opt/factory/bin/factory` from the reviewed image against the
caller's checkout. Rebuild the image before switching consumers. No token
for the factory repository is needed. Locked npm projects with a supported
coverage script produce LCOV automatically. For custom builds or JaCoCo/Kover,
use a trusted build step and the shared workflow's `native-coverage` input.

The installed watcher checks explicit `ci_repositories` pins and polls
only private organization repositories. It verifies the PR head, caller,
repository and runner labels before registering a disposable runner.
Use `bin/factory runner-manager --repo aethen22org/repo --check` to
verify readiness. Leave deployment workflows on their own runners.
See [quality checks](QUALITY-GATES.md) for automatic npm coverage.
Changing the enrollment config alone supplies no runner.

## Operation

Each runner gets four CPUs and 6 GiB. The Sonar lane adds a disposable
5 GiB Community Build server on private loopback. No service port is
published. The job rotates the initial password. No host checkout, Docker
socket or Hermes profile is mounted. Jobs fetch scanner databases and
packages. Download `factory-coverage`, `security-report` and `sonar-report`
within one day.

Use only private repositories with trusted workflow authors. The manager
checks active runs and heads before registration, but another job can race
registration. Runner labels provide routing without workflow isolation.
Never start the manager from a PR checkout or supply deployment credentials.

The factory checks delivery and CI again at readiness and landing. A
pending result displays `waiting-for-ci`. Before the first review of a
delivered revision, a failed pinned workflow and matching failed aggregate
on that exact PR head trigger `ci-failed->coding`. The worker repairs the
existing branch. Each new commit needs fresh delivery, CI and review.
An unchanged failed revision cannot trigger another repair by reusing its
receipt. Cancelled, missing or unverified CI displays `ci-blocked`.
Restore prerequisites and rerun the workflow, or authorize
`factory: rerun coding: <scope>` for a code change. Green checks
alone cannot authorize a merge. [Hermes pilot](HERMES-PILOT.md) advice
never qualifies a PR.

For rollback, stop the manager and leave the gate blocked pending operator
review. After a host crash, match the exact registration name to the GitHub
runner and Docker Compose project before removing leftovers.
