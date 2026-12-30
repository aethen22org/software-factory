# Windows quality toolset

Only an operator may provision the toolset, interactively, in the primary Windows checkout. No monitor, stage worker, audit, CI task or `sync-runtime.py` installs it. Use a dedicated test host with Git, curl, Docker, the Python launcher, Python 3.12 for the venv and Java 17 on PATH. The factory itself uses only the standard library.

1. From the primary checkout run `python scripts/tool_setup.py --install` and confirm the prompt. Downloaded release archives are SHA-256 checked before extraction to `state/tools`; the venv uses `requirements-tools.txt`. TFLint installs the AWS and OPA plugins from the factory's trusted `scripts/quality.tflint.hcl` into `state/tools/.tflint/plugins`. The official Go module installer supplies govulncheck. Git checks out the pinned Semgrep rules. Docker pulls Community Build, without starting it or storing a token.
2. In your tools terminal prepend the printed directories to PATH: `state/tools/bin`, `state/tools/semgrep`, `state/tools/go/bin`, the scanner's `bin` and `state/tools/venv/Scripts`. Set `FACTORY_SEMGREP_RULES` to the absolute path of `state/tools/semgrep-rules` and `TFLINT_PLUGIN_DIR` to `state/tools/.tflint/plugins` when running a runtime copy. Do not edit the Hermes profile. Use the same environment for checks. To provision manually, obtain the exact archives listed in `scripts/tool_setup.py`, compare their hashes, unpack into those same directories and use the exact pinned pip and plugin files.
3. Run `python scripts/tool_setup.py --check` twice from your tools terminal in the primary checkout. The same operator guard as `--install` refuses a check from a worker, tick, audit, CI task or runtime copy, so a stripped environment never rewrites the operator's inventory. `state/toolset.json` records expected versions and stable statuses without timestamps. A nonzero result means the toolset is not verified. Re-run after PATH changes. Missing advisory access is a blocker, not a clean result. See [policy](QUALITY-GATES.md) for server setup and execution.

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
