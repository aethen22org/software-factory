# Software Factory on Docker Desktop

The operator runs the launcher on a trusted host checkout. Each GitHub job
gets a new Linux x64 runner. The launcher serves one job at a time and removes
the runner and its Compose project when the listener exits. With no job
running the GitHub runner list should be empty.

## First run

Use Docker Desktop in Linux container mode, Compose v2, Python 3.12+ and a
GitHub CLI login with repository administration access. The administrator
credential stays on the host. A separate authorized publisher must be able to
write workflow files. Never grant that access to factory workers.

From the trusted checkout run

```powershell
docker build -f docker/runner/Dockerfile -t software-factory-ci:local .
python scripts/runner-manager.py --check
python scripts/runner-manager.py --smoke
python scripts/runner-manager.py --smoke factory-sonar
```

The smoke tests check actual registration and removal under a unique label.
The second test also waits for Sonar to report healthy on loopback. Neither
smoke test qualifies a PR. Rebuild the image when the tool versions, rules,
configuration or Dockerfile change.

## Daily checks on main

The factory caller schedules the same checks at 08:00 Europe/Madrid, one
hour before the 09:00 Hermes review. GitHub selects the default branch and
may delay a scheduled run. The job checks out its exact event SHA. Its
concurrency group is independent of every PR. Only the factory caller uses
`scripts/quality_workflow.py --daily`. Keep that flag on pin updates and
when checking the generated caller. Other repositories keep their PR trigger.

The first enabled factory job starts the installed runner manager. Later
ticks keep it alive and retry startup if Docker or GitHub was unavailable.
Pausing the factory stops new registrations. If ticks stop arriving, the
watcher exits after a short grace period. A running job can finish and clean
up. No Windows sign-in task or permanent runner registration is needed.
Leave the host awake with Docker Desktop running and the tick enabled
before 08:00 for unattended checks. Pausing Hermes does not disable GitHub's
schedule. A queued job still needs a runner.

The daily review reads the latest scheduled run on today's local date for
the current `main` SHA and approved caller. Only a successful run with all
six checks on its latest attempt counts as `passed`. The `main_ci` section
of `logs/daily-report.json` distinguishes failed, pending, missing, stale
and unavailable results. Open its run link to investigate the affected jobs.
On the first attempt the review also lists up to eight unexcepted findings
per failed security or Sonar job when a matching report is available. It
does not pass raw job logs to the reviewer. Preview with
`python scripts/daily-review.py --cleanup dry` without starting a watcher.

## Validate a PR

1. Review the workflow and runner sources. Verify the SHA256 in
   `config.yaml` against the LF bytes of `.github/workflows/quality.yml`.
   The caller imports `.github/workflows/shared-quality.yml` at a full
   software-factory commit. Check that release independently before adopting
   a new caller hash on the host.
2. Open a same-repository PR targeting `main`. The workflow checks out the
   exact PR head without storing Git credentials.
3. Use the factory-managed watcher when the factory is on. For a manual
   test while it is off, serve one approved job with `--once factory-ci` or
   `--once factory-sonar`. If Docker or GitHub becomes unavailable, restore
   access and restart the launcher. Inspect the Actions queue after a failure.
4. Verify workflow lint, Python tests and coverage, Go and Terraform controls,
   security scanners, Sonar, and the final `quality / factory-quality` job. Confirm the
   aggregate fails when any dependency fails or is skipped. Verify that a new
   commit invalidates the previous result. Keep the Windows process tests on
   Windows with `python -B -m unittest discover -s tests -t .`.
5. Only after a green factory PR, negative controls and operator review should
   a second repository be considered. Public PRs and infrastructure deployment
   jobs need separate execution environments. Never share this runner with
   them. A config change alone does not grant another repository a runner.

## Add or update a private repository

The shared workflow runs in the caller's repository. GitHub must allow that
private repository to use the factory workflow. Check **Settings → Actions →
General → Access** in software-factory and the caller's allowed actions.
Organization sharing also grants access to other eligible repositories.
Review this boundary before enabling it. Public and personal repositories
cannot directly import this private organization workflow.

Use the [enrollment procedure](../skills/software-factory/references/control-plane.md#quality-workflow-enrollment-and-maintenance)
on the setup PR and on every pin update. The caller contains only the event,
read permission, same-repository guard and release reference. The reusable
workflow runs against the caller's head. It reads the policy from the
reviewed runner image in product repositories and from the candidate sources
in software-factory. Rebuild that image from the approved release before
switching consumers. No repository token for the factory is needed.

For enrolled private repositories use `python scripts/runner-manager.py --repo
owner/repo --watch` on their trusted operator host. Never supply deployment
credentials. The standard build runs unittest and Go module tests. Other
builds that need additional dependencies, LCOV or JaCoCo/Kover must provide
their native build environment and reports before enrollment. Terraform
controls validate locked roots with the backend disabled. The factory's
intentional failures run only in its own fixture jobs.

## Operation

The CI runner has four CPUs and a 6 GiB limit. The Sonar lane adds a disposable
5 GiB Community Build server on a shared private loopback interface. No
service port is published. It rotates the fresh instance's initial password
before analyzing code. No repository Sonar token, host checkout, Docker socket
or Hermes profile is mounted. Jobs fetch public scanner databases and packages.
Coverage, security and Sonar artifacts have a one-day retention period.
Download `sonar-report` for the failed conditions, rule IDs and source
locations after the disposable server has been removed.

The launcher verifies active runs and head revisions before registration.
Repository-level runner labels select a machine. They do not isolate workflows.
Only enable the launcher for a private repository with trusted workflow authors.
A different job can race registration. Keep fork workflows off and use separate
infrastructure for untrusted code. Never launch the manager from a PR checkout.

The scanner requires the worker's coding delivery and the newest successful
approved workflow run for the same PR, SHA and attempt. It checks again at
readiness and landing. A pending result displays `waiting-for-ci`. Failed,
missing or unreadable CI displays `ci-blocked`. Resolve missing prerequisites
and rerun the workflow, or authorize `factory: rerun coding: <scope>` for a
code change. A successful check alone cannot authorize a merge. The factory's
local worker lifecycle and retries are independent of GitHub job limits.

To roll back, stop the launcher and keep the gate blocked until an operator
reviews a change to the trusted enrollment policy. If the host crashes, check
the GitHub runner list and Docker Compose projects for the exact registration
name printed at startup before disposing of any leftover resources. Never
clean an unrelated project. The [Hermes pilot](HERMES-PILOT.md) is optional
and cannot publish a review or qualify a PR.
