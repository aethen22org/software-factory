# Factory host and CI tools

## Build and check the host CLI

From the trusted checkout use Go 1.26 or newer. The runner uses Go 1.27.5.
For a checkout-local SDK, unpack Go under `state/tools/go` and add its
`bin` directory to this terminal's PATH. The SDK and generated `bin/`
directory stay out of Git.

```powershell
if (Test-Path .\state\tools\go\bin\go.exe) {
    $env:PATH = "$PWD\state\tools\go\bin;$env:PATH"
}
go -C src run ./cmd/build
.\bin\factory.exe version --check
.\bin\factory.exe tool-setup --check
```

On Linux use `./bin/factory`. Rebuild if the semantic version in
`src/version/VERSION` or any build input changes. The version check compares
the binary to the local release and its Go source and module fingerprint.
Installed Hermes jobs perform this check before starting.

## Host packages

`tool-setup --check` reports missing or outdated host commands without changing the host.
If needed, run `.\bin\factory.exe tool-setup --install` from the primary
checkout in an operator terminal, then repeat the check. This opt-in command
can install missing packages and upgrade incompatible ones. It requires the checkout's
`config.yaml` and refuses linked worktrees, Hermes sessions, workers, audits
and CI.

Each enabled Hermes tick or daily review checks the host before starting the
watcher. It uses `host_packages` in the installed `scripts/factory-config.yaml`
copied from verified main. Checkout overrides cannot select the job's packages.
Hermes must already be available. The factory checks Git, GitHub CLI, Go 1.26+
(including the local SDK), Docker and the Compose subcommand, version 2 or later.
The reviewed `minimum` fields also require Terraform 1.10+, SOPS 3.9+, age 1+
and AWS CLI 2+. The factory leaves compatible versions alone. It verifies
each installation with a fresh probe under the account's existing permissions.

The daily report's `host_tools` section separates current problems from failed
provisioning attempts during the review window. Failures are recorded without
installer output. After an unsuccessful attempt, jobs continue checking the
host but wait an hour before retrying installation. The manual command can
retry immediately. A Docker outage does not block the review.

For missing tools Windows tries WinGet, Scoop and Chocolatey in order when
configured. Upgrades use the existing Chocolatey or Scoop shim where present.
Terraform, SOPS, age and AWS CLI use WinGet user scope. Host probes and new workers use
their specific user install directories ahead of stale machine PATH entries.
Only the installed job uses WinGet's [agreement flags](https://learn.microsoft.com/en-us/windows/package-manager/winget/install)
for exact IDs from the synced list. Review package terms before adding IDs.
Linux uses apt-get with removals disabled. Configure the [Docker repository](https://docs.docker.com/compose/install/linux/)
or select your distribution's Docker and Compose packages in the list.
Linux installations require those package IDs and versions in configured sources.
The factory never grants itself administrative privileges or changes sources.
After a PATH change, restart Hermes if needed. Authenticate `gh` separately.

## Repository tools

`repository_packages` in the same trusted factory config associates an exact
owner/repository with its dependencies. The factory checks the delivery
repository before claiming a coding or review lock. The installed tick can
provision those tools. Manual handoffs only verify them. Each repository
has a separate retry cooldown, so a failed Node installation cannot hold up
an unrelated job.

Check a repository together with the common host tools from the factory root.
Use `--install` in place of `--check` for an explicit operator installation.

```powershell
.\bin\factory.exe tool-setup --check --repo aethen22org/backend-infrastructure
.\bin\factory.exe tool-setup --check --repo Aethen22/discord-activity-rpgvtt
```

The backend requires Git Bash on Windows (Bash 4.4+), curl 7.82+ and jq 1.7+.
Discord requires Node.js 22.19+ and uses the Node 24 WinGet package for a
fresh installation. On Windows a portable user SDK with `node.exe` and
`npm.cmd` in `%LOCALAPPDATA%\Programs\nodejs` takes precedence over an old
system Node. Workers also prefer Git Bash over the Windows WSL shim and
include the validated Go SDK on their own PATH. No machine PATH edits are
required by the worker launcher.

### Add a host dependency

Add a common command under `host_packages` or a project command under
`repository_packages` for one delivery repository with its exact package IDs.
Do not declare the same tool in both lists. For example,
the following entry would provision ripgrep on the next enabled job after
review, merge and runtime sync.

```yaml
  rg:
    winget: BurntSushi.ripgrep.MSVC
    scoop: ripgrep
    choco: ripgrep
    apt-get: ripgrep
```

Omit unsupported managers. New commands default to presence checks. A version
floor requires a reviewed offline probe in `src/provision/tools.go`.
Keep project dependencies and CI scanners in the
runner image. Never derive package names or installation flags from an issue,
a PR or a worker prompt.

The installed Go entry points invoke package managers directly. No Hermes
terminal exception is required. Keep `approvals.cron_mode` and
`approvals.unattended_mode` at `deny`. A top-level `command_allowlist` applies
to the whole profile. Broad package globs would also cover unrelated sessions.

## Linux runner

The enabled factory job starts one watcher for explicitly pinned private
organization repositories in `ci_repositories`. Public repositories stay
on GitHub-hosted CI. The watcher exits if every target is public and retires
on pin changes or lease expiry. The two private job labels are `factory-ci`
and `factory-sonar`. Existing ARC deployment jobs remain separate.

Build the image following [local CI](LOCAL-CI.md). The Dockerfile checks the
commands, builds the factory under `/opt/factory/bin` and verifies its version.
`docker/runner/tools.sh` installs the Linux tools, including Terraform and
actionlint, and pins the Semgrep rules and TFLint plugins.
`requirements-tools.txt` supplies the Python test and scanning tools.
The Sonar service image is pinned by digest in `runtime/runner-compose.yml`.
For manual scans use an isolated environment with those same tools, advisory
access, `FACTORY_SEMGREP_RULES` and `TFLINT_PLUGIN_DIR`. See [quality policy](QUALITY-GATES.md).

### Configured quality pins

| Tool | Pin |
| --- | --- |
| go | 1.27.5 |
| sonar-scanner | 8.5.0.16571 |
| golangci-lint | 2.16.0 |
| govulncheck | 1.11.0 |
| tflint | 0.66.0 |
| tflint-aws | 0.50.0 |
| tflint-opa | 0.12.0 |
| trivy | 0.77.0 |
| osv-scanner | 2.8.1 |
| sonarqube | library/sonarqube:community |
| coverage | 7.18.1 |
| bandit | 1.9.4 |
| pip | 26.3.1 |
| pip-audit | 2.10.1 |
| zizmor | 1.34.0 |
| semgrep | 1.190.0 |
| semgrep-rules | bcee624f7732fd29d7fea9a3256a4aa9d3a9bbe3 |
