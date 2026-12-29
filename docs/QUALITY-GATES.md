# Factory quality policy

Every language present in the tracked tree must pass on the pushed SHA, not only the language of the diff. The quality report never substitutes for PR review, terminal verdicts, a human gate, green checks or mergeability. A read error, unverified tool, incomplete database, missing metric or truncated file list blocks landing. Never install from a worker, tick or runtime refresh.

| Tracked sources | SAST / configuration | Dependency and image inventory | Coverage |
| --- | --- | --- | --- |
| Python | Semgrep, Bandit | OSV and pip-audit | coverage.py over scripts, 80% |
| JS / TS / TSX with package.json | Semgrep | OSV on lockfiles | LCOV, 80% |
| Kotlin with Gradle | Semgrep | OSV on Gradle locks | JaCoCo or Kover XML, 80% |
| Go modules | Semgrep, golangci-lint (gosec, govet, staticcheck) | OSV and govulncheck | Go statement coverage, 80% per module |
| Terraform | TFLint with AWS, Checkov, Trivy config | Trivy filesystem and plan JSON, Checkov plan | exempt |
| Dockerfile, shell, YAML | Semgrep, Checkov and Trivy for supported IaC | Trivy filesystem | exempt |

IaC has no Sonar coverage metric. Shell uses the pinned shell rules rather than claiming a Sonar language analyzer. Pin Terraform providers and module versions in source; plan checks do not constitute an advisory database for every provider. Use the clean `tests/fixtures/terraform` with the locked AWS provider and `sonar.terraform.provider.aws.version=5.100.0`. Only validation is required; do not apply it. Deliberate negative tests are materialized as source in throwaway repositories only.

## Run and review

In a clean, trusted test environment with the [toolset](TOOLSET-INSTALL.md), generate fresh `coverage/lcov.info` and `build/reports/{jacoco,kover}/...` reports for the checked-out head when applicable. Run the trusted factory `python scripts/quality_gate.py --repo-path <directory> --key owner/repo#number --head <full-sha> --attempt 1`. It analyzes a detached copy, writes `runs/<safe-key>-quality-1.json` in the control plane's runs directory, and prints the bot-marked issue comment. Exit 0 is green, 1 means policy failure, 2 means blocked. `--only` is diagnostic, measures no coverage and never emits a receipt. Test commands execute repository code inside the detached copy: any change to a tracked source or config after measurement blocks the Sonar step, and imported LCOV or JaCoCo/Kover reports must name sources in this head and be newer than the head commit.

Repository-supplied suppression is never trusted: a tracked `.semgrepignore`, `osv-scanner.toml`, `.trivyignore` or Checkov baseline blocks the run, and the adapters pass the factory's own empty policy files (`scripts/quality.osv.toml`, `scripts/quality.trivyignore`) plus Bandit `--ignore-nosec`. Go and Terraform use the factory's `scripts/quality.golangci.yml` and `scripts/quality.tflint.hcl`, not the analyzed repository's. A dependency row counts only when the tool actually scanned a supported manifest for that language; JS needs a lockfile and Kotlin needs Gradle or Maven evidence.

Post the report unchanged, verify its author, timestamps, body, ID and current PR head, then post a separate coding receipt only on success. Never edit a report. A push or repair needs fresh checks and a new receipt before another approval. `sonar=ci` requires a successful job named exactly `sonar`; skipped, neutral and no-CI are not Sonar evidence. Missing CI is allowed only with verified local analysis configured. Full coverage, per-language tools and the newest report for the current run are checked independently at readiness and landing.

## SonarQube Community Build

Use `docker compose -f docker/sonarqube.yml up -d`, complete first-run setup and supply `SONAR_TOKEN` through the operator environment. Set `quality.sonar_url` to the loopback service or trusted HTTPS endpoint for local analysis. An empty URL selects the head-bound CI job. The ephemeral CI service needs a runner token valid on that instance, or a protected `SONAR_BOOTSTRAP_PASSWORD` for first-run token generation. Credentials stay out of Git, logs and scanner arguments. Use a dedicated factory server, not a shared production instance. The setup identity needs project, profile and quality gate administration.

Select the built-in Sonar way profiles, create a custom gate and reconcile conditions by id: Community Build seeds AI-code-assurance defaults (`new_violations`, `new_coverage`, `new_duplicated_lines_density`, `new_security_hotspots_reviewed`), so conditions are created, updated or deleted by id and re-read before the project is bound to the gate. Overall and new issues must equal zero. Security, reliability and maintainability ratings must all be A overall and on new code. Require at least 80% overall and new-code coverage wherever measurable and no more than 3% duplication. Analyze the merge base first so the new-code period exists, then verify the head's own analysis: every configured condition must be measured, none ignored, including the new-code ones. Verify the compute-engine task and query that analysis ID, not the last project result. In CI prove a deliberately dirty canary fails before evaluating the actual Python, Go and Terraform sources. Never accept a scanner crash as a negative canary. Do not waive control-plane debt or remediate unrelated product debt here.

## Per-finding exceptions

Use the single block below in the analyzed repository at the analyzed commit. No file means no waivers. A present but malformed registry blocks the run. Request review of one entry per unavoidable finding: `id`, `tool`, `rule`, repository-relative `path`, `hash` from the machine report, a specific `reason` and `expires` (UTC date YYYY-MM-DD, exclusive). No wildcards or tool-wide ignore lists. Remove the entry when fixed; missing justification or expiry, expiration, or a changed identity leaves the finding counted. Reviewers check every exception against raw output. This mechanism cannot waive coverage, availability or the Sonar gate.

```factory-exceptions
[]
```
