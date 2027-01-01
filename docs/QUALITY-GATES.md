# Factory quality policy

Check every supported language in the tracked tree at the pushed SHA.
The target is **zero outstanding security findings and zero overall Sonar
issues**. Missing targets, incomplete scans, unavailable advisory data and
missing metrics block landing. PR review, human approval and mergeability
are separate requirements.

| Tracked sources | Static and configuration checks | Dependency checks | Minimum coverage |
| --- | --- | --- | --- |
| Python | Semgrep, Bandit | OSV and pip-audit | 80% with coverage.py |
| JavaScript and TypeScript, including JSX, ESM and CommonJS | Semgrep | OSV on lockfiles | 80% LCOV per module |
| Kotlin | Semgrep | OSV on Gradle or Maven inputs | 80% JaCoCo or Kover XML per module |
| Go modules | Semgrep, golangci-lint | OSV and govulncheck | 80% statements per module |
| Terraform | TFLint with AWS and OPA, Trivy config and plan JSON | Trivy filesystem | exempt |
| Dockerfile or dockerfile | Semgrep, Trivy config | Trivy filesystem | exempt |
| Shell | Semgrep Bash rules | — | exempt |
| YAML | Semgrep, Trivy, actionlint and zizmor for Actions | Trivy filesystem | exempt |

## Enrolled repositories

Follow [local CI](LOCAL-CI.md). The shared workflow sets
`FACTORY_EXPECTED_HEAD` to the PR head or verified main SHA. The factory
builds and checks its own Go CLI. Other repositories run the approved
binary at `/opt/factory/bin/factory` from the runner image. All commands
below run from the target checkout.

- `quality-build OUTPUT_DIRECTORY` needs a clean revision and a new output
  directory. It runs `go test -timeout=0 -coverprofile=coverage.out ./...`
  once in each tracked Go module. It runs Python unittest discovery under
  coverage.py for Python projects. The factory measures the Hermes pilot bridge
  in `src/pilot/bridge`. Other projects use `scripts` if present or the project root.
  The artifact includes the revision, Python XML, Go profiles and any
  generated npm reports.
- `quality-gate --repo-path . --head <sha> --only security --json-out <file>`
  runs applicable scanners on a detached copy. Inspect `security-report` for
  findings, failures and blockers.
- `quality-sonar` reads `FACTORY_COVERAGE_DIR` and optional
  `FACTORY_NATIVE_REPORTS`, then analyzes a separate checkout. It writes
  the result to `FACTORY_SONAR_REPORT` for the `sonar-report` artifact.
- The controls job runs `terraform init -backend=false -input=false` and
  `terraform validate` once per directory containing tracked `.tf`, `.tf.json`
  or `.terraform.lock.hcl` files. Existing locks are read-only. Commit the
  provider lockfile when possible for reproducible selection. A tracked
  `tests/guard-test.sh` runs from the project root without Actions credentials.
  Keep those tests offline. Only the factory runs its scanner fixtures. The final job
  requires workflow lint, coverage, security, controls and Sonar to pass.

The factory verifies the approved workflow and current head at readiness
and landing. Each push or repair requires fresh checks and delivery evidence.

## JavaScript and Kotlin reports

The shared workflow defaults to automated npm coverage for JavaScript and
TypeScript modules. Commit a `package-lock.json` beside each `package.json`.
In the disposable coverage job, Node 24 runs `npm ci --ignore-scripts` and
the first available script from `coverage:browser`, `coverage` and
`test:coverage`. A browser suite declaring `playwright` installs the
lockfile-selected Chromium headless shell. Each script must produce fresh
`coverage/lcov.info` with module-relative paths. The factory checks the
revision and tracked files, then stores the report and SHA-256 stamp under
`native/` in `factory-coverage`. Sonar verifies the stamps and coverage
on its separate checkout.

For Kotlin, other package managers or custom builds, provide the complete
same-run `native-coverage` artifact. This replaces automatic npm collection.

Start with no reports or stamps. Capture the full build HEAD and generate
each module's `coverage/lcov.info` or XML under `build/reports/jacoco/`
or `build/reports/kover/`. Use module-relative LCOV paths. Verify that
HEAD and tracked files are unchanged. Immediately write an adjacent ASCII
`<report>.factory` with the lowercase 40-character HEAD, one space and the
lowercase SHA-256 of the report bytes.

Keep both files untracked. Transfer them together in the same run using
the shared workflow's `native-coverage` input, preserving module paths.
The gate checks source membership and uses the least-covered module.
Only a trusted build may stamp its own output. A matching hash alone
cannot establish who produced the report.

## Manual quality receipts

For repositories outside the CI enrollment, use an isolated environment
with the [runner tools](TOOLSET-INSTALL.md). Keep build processes away
from host credentials and untrusted processes. Run the trusted binary
against the pushed revision.

```text
bin/factory quality-gate --repo-path <checkout> --key owner/repo#number --head <full-sha> --attempt 1
```

For an approved delivery in another watched repository, keep the issue key
and add `--pr-repo owner/target` to check Sonar on the PR commit.
On Windows with CI Sonar, the full gate uses `software-factory-ci:local`
for scanners and Go/Python coverage. Build the image from the same release
and policy as the host binary. The gate mounts a detached snapshot read-only
and forwards no host credentials. It verifies the returned revision and policy
before checking the native coverage reports and Sonar on the host. Missing
Docker, stale evidence or a stale image block the gate. Diagnostic subsets
run in the environment where the CLI was invoked.

The full gate writes `<safe-key>-quality-1.json` in the configured runs
directory and prints the issue comment. Override the destination with
`--json-out`. Exit 0 means success, 1 indicates failure and 2 means
blocked. A diagnostic `--only` run skips coverage and cannot issue a
receipt. Post the full report unchanged. Verify author, time, ID and
current head before posting a separate successful coding receipt.

## Security and control tests

Use the trusted scanner settings under `src/cron`, including
`policies/quality.rego`. Repository-supplied suppressions, inline IaC or Go
skips and `.tflint.d` directories block the run. Bandit ignores `nosec`
and native Semgrep disables `nosem`. OSV must account for each explicit
manifest. OSV and pip-audit must report the simple, unconditional numeric
pins in `requirements*.txt`. pip-audit also checks `pyproject.toml` files
with a `[project]` table. Keep factory dependencies free of advisory
exceptions. Inspect the runner image separately.

To reproduce the factory's controls, run `python tests/quality_fixtures.py`
with each suite name in the runner environment. These tests use disposable
repositories. Scanner errors cannot satisfy a negative control.

| Suite | Required evidence |
| --- | --- |
| `python` | Both dependency scanners detect `PYSEC-2018-28`. |
| `go` | The clean module reaches 100% statement coverage. Deliberate regressions trigger `gosec/G302` and `GO-2022-1059`. |
| `terraform` | OPA and Trivy flag public ingress and missing encryption. Narrowing the CIDR and adding KMS remove the corresponding findings. The clean fixture and plan pass. |
| `iac` | Semgrep detects piping a download into Bash. Both Semgrep and Trivy detect privileged YAML. |

Pin Terraform providers and module versions. Validate fixtures without
applying them. The AWS inline-rule check also fires on private ingress,
so verify the public-ingress finding independently.

## SonarQube Community Build

Use the built-in Sonar way profiles and overall-code conditions only.
Require zero issues, A ratings for security, reliability and maintainability,
at least 80% coverage for executable languages and at most 3% duplication.
CI verifies that an undercovered sample fails and a fully covered sample
passes before scanning the target revision.

The scanner checks the completed analysis ID, version, gate conditions and
measured values. It verifies tracked sources and coverage hits by language
and rebases Go paths only in the analysis copy. Community Build can omit
YAML from its measures API. The scanner verifies those files and their
language in its private index. Security checks still apply to YAML.

CI uses a disposable loopback server and rotates its initial password to
obtain a temporary token. For a manual receipt, an empty
`quality.sonar_url` requires a successful `sonar` job on this SHA. To run
locally, start a dedicated server with
`docker compose -f docker/sonarqube.yml up -d`, complete first-run setup
and configure a loopback or trusted HTTPS URL. Provide `SONAR_TOKEN`
through the environment. The account needs project, profile and quality
gate administration. Keep credentials out of Git, logs and scanner arguments.

## Per-finding exceptions

Use the single block below at the analyzed commit. A missing file grants
no exceptions. A malformed registry blocks the run. Each reviewed entry
needs an `id`, `tool`, `rule`, repository-relative `path`, report `hash`,
specific `reason` and exclusive UTC `expires` date in YYYY-MM-DD format.
Remove entries when fixed. An expired or changed finding remains counted.
Exceptions cannot waive coverage, availability or the Sonar gate.

Bandit and Semgrep identities include the diagnostic and normalized
affected lines. Moving a statement leaves its identity unchanged.
Changing the statement or message invalidates the match. Duplicate
identities remain counted. Review each exception against raw output.

```factory-exceptions
[]
```
