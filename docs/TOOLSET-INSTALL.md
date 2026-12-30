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

`tool-setup --check` reports missing host commands without changing the host.
If needed, run `.\bin\factory.exe tool-setup --install` from the primary
checkout in an operator terminal, then repeat the check. This opt-in command
can install missing packages immediately. It requires the checkout's
`config.yaml` and refuses linked worktrees, Hermes sessions, workers, audits
and CI.

Enabled, installed Hermes tick and daily jobs automatically try the same
reviewed `host_packages` entries for missing Git, GitHub CLI and Docker.
Windows tries configured IDs through winget, Scoop and Chocolatey in that
order. Linux uses apt-get. The manager must already be available and the
account must have permission. If PATH changes, restart Hermes. Sign in with
`gh`, start Docker in Linux mode and verify `docker compose version` separately.
The installer doesn't configure authentication, grant privileges or install Go.

## Linux runner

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
