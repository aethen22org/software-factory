#!/usr/bin/env bash
# Install only the pinned Linux/amd64 CI tools. Run while building the image.
set -euo pipefail
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
cd "$work"

download() {
  curl -fsSL --retry 3 "$1" -o "$2"
  printf '%s  %s\n' "$3" "$2" | sha256sum --check -
}

download https://dl.google.com/go/go1.27.5.linux-amd64.tar.gz go.tgz 174b28eaedab04ef98bf14ee72d24122d14f66fcde618c76028b61d9f88fff91
tar -xzf go.tgz -C /usr/local
GOBIN=/usr/local/bin GOTOOLCHAIN=local go install golang.org/x/vuln/cmd/govulncheck@v1.1.4
go clean -cache -modcache
download https://github.com/golangci/golangci-lint/releases/download/v2.16.0/golangci-lint-2.16.0-linux-amd64.tar.gz lint.tgz 9bb2f6f4a1d527a30f4dbf185efcb6435e86578f3bef62eb0a476467ca15e758
tar -xzf lint.tgz -C /usr/local/bin --strip-components=1 golangci-lint-2.16.0-linux-amd64/golangci-lint
download https://github.com/google/osv-scanner/releases/download/v2.8.1/osv-scanner_linux_amd64 osv-scanner 57f5f728d1d2e5fe74c38e9e900d3ce707316b206360cfc3a798eb997d183b1f
install osv-scanner /usr/local/bin/

download https://releases.hashicorp.com/terraform/1.9.8/terraform_1.9.8_linux_amd64.zip terraform.zip 186e0145f5e5f2eb97cbd785bc78f21bae4ef15119349f6ad4fa535b83b10df8
unzip -q terraform.zip terraform -d /usr/local/bin
download https://github.com/terraform-linters/tflint/releases/download/v0.66.0/tflint_linux_amd64.zip tflint.zip 22be11cadc25cd02401e94c0ccc91aa63467debb8485c2a755d98f4c0a9d1e2e
unzip -q tflint.zip tflint -d /usr/local/bin
tflint --init --config /opt/quality.tflint.hcl
download https://github.com/aquasecurity/trivy/releases/download/v0.77.0/trivy_0.77.0_Linux-64bit.tar.gz trivy.tgz c9504e6ff8184b91e8e7266c84ad8538f76347f1e5488e07cb083855883cd9a6
tar -xzf trivy.tgz -C /usr/local/bin trivy
download https://github.com/rhysd/actionlint/releases/download/v1.7.12/actionlint_1.7.12_linux_amd64.tar.gz actionlint.tgz 8aca8db96f1b94770f1b0d72b6dddcb1ebb8123cb3712530b08cc387b349a3d8
tar -xzf actionlint.tgz -C /usr/local/bin actionlint

download https://binaries.sonarsource.com/Distribution/sonar-scanner-cli/sonar-scanner-cli-8.5.0.16571.zip scanner.zip 4d0e8b2631974c90427a4085dd6ca8be7e3587de2055a69a96d020941e3a629e
unzip -q scanner.zip -d /opt
ln -s /opt/sonar-scanner-8.5.0.16571/bin/sonar-scanner /usr/local/bin/sonar-scanner
git init --quiet "$FACTORY_SEMGREP_RULES"
git -C "$FACTORY_SEMGREP_RULES" fetch --quiet --depth=1 https://github.com/semgrep/semgrep-rules.git bcee624f7732fd29d7fea9a3256a4aa9d3a9bbe3
git -C "$FACTORY_SEMGREP_RULES" checkout --quiet --detach FETCH_HEAD
git config --system --add safe.directory "$FACTORY_SEMGREP_RULES"
