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
GOBIN=/usr/local/bin GOTOOLCHAIN=local go install golang.org/x/vuln/cmd/govulncheck@v1.11.0
GOBIN=/usr/local/bin GOTOOLCHAIN=local go install github.com/rhysd/actionlint/cmd/actionlint@v1.7.12
go clean -cache -modcache
download https://github.com/golangci/golangci-lint/releases/download/v2.16.0/golangci-lint-2.16.0-linux-amd64.tar.gz lint.tgz 9bb2f6f4a1d527a30f4dbf185efcb6435e86578f3bef62eb0a476467ca15e758
tar -xzf lint.tgz -C /usr/local/bin --strip-components=1 golangci-lint-2.16.0-linux-amd64/golangci-lint
download https://github.com/google/osv-scanner/releases/download/v2.8.1/osv-scanner_linux_amd64 osv-scanner 57f5f728d1d2e5fe74c38e9e900d3ce707316b206360cfc3a798eb997d183b1f
install osv-scanner /usr/local/bin/

download https://releases.hashicorp.com/terraform/1.17.3/terraform_1.17.3_linux_amd64.zip terraform.zip c020da3e2b9e6ab1484119034bfe4233aa2b1669fc10e2455edded020ccd0510
unzip -q terraform.zip terraform -d /usr/local/bin
download https://github.com/terraform-linters/tflint/releases/download/v0.66.0/tflint_linux_amd64.zip tflint.zip 22be11cadc25cd02401e94c0ccc91aa63467debb8485c2a755d98f4c0a9d1e2e
unzip -q tflint.zip tflint -d /usr/local/bin
# Fetch releases directly so a cold build needs no GitHub API token.
plugin() {
  local name="tflint-ruleset-$1" version="$2"
  download "https://github.com/terraform-linters/$name/releases/download/v$version/${name}_linux_amd64.zip" "$name.zip" "$3"
  local dest="$TFLINT_PLUGIN_DIR/github.com/terraform-linters/$name/$version"
  install -d "$dest"
  unzip -q "$name.zip" "$name" -d "$dest"
}
plugin aws 0.50.0 cdd433fdbc0929e7b9f9709dd9e72237fdfe1fc235674445c284b1e4b94a5c26
plugin opa 0.12.0 ede6acc411522d658040d61c5f30a562c9f4ba74579665ef38602512d3d482f7
tflint --version --config /opt/quality.tflint.hcl
download https://github.com/aquasecurity/trivy/releases/download/v0.77.0/trivy_0.77.0_Linux-64bit.tar.gz trivy.tgz c9504e6ff8184b91e8e7266c84ad8538f76347f1e5488e07cb083855883cd9a6
tar -xzf trivy.tgz -C /usr/local/bin trivy
download https://github.com/zizmorcore/zizmor/releases/download/v1.34.0/zizmor-x86_64-unknown-linux-gnu.tar.gz zizmor.tgz 00033f081cb32597a3b65c1eb127d463fa2ea3a568ff3f0c0a0b7eeb4c0fed50
tar -xzf zizmor.tgz -C /usr/local/bin zizmor

# Install only the native CLI and its shared libraries, without the Python
# launcher, MCP server or their dependencies.
semgrep=1.190.0
wheel=semgrep-$semgrep-cp310.cp311.cp312.cp313.cp314.cp315.py310.py311.py312.py313.py314.py315-none-manylinux_2_34_x86_64.whl
download "https://files.pythonhosted.org/packages/3f/42/7f8434f18c4a915ef59b444d074ad8a57cbec65d45df284f21654f94789d/$wheel" semgrep.whl 6a93bd55b979c9bbb9297bc30d6df287e38ddb77fc4102ea03247075d751cadb
bin="semgrep-$semgrep.data/purelib/semgrep/bin"
unzip -q semgrep.whl "$bin/semgrep-core" "$bin/libs/*"
install -d /opt/semgrep
install "$bin/semgrep-core" /opt/semgrep/osemgrep
cp -R "$bin/libs" /opt/semgrep/
ln -s /opt/semgrep/osemgrep /usr/local/bin/osemgrep
osemgrep --experimental --version

download https://binaries.sonarsource.com/Distribution/sonar-scanner-cli/sonar-scanner-cli-8.5.0.16571.zip scanner.zip 4d0e8b2631974c90427a4085dd6ca8be7e3587de2055a69a96d020941e3a629e
unzip -q scanner.zip -d /opt
ln -s /opt/sonar-scanner-8.5.0.16571/bin/sonar-scanner /usr/local/bin/sonar-scanner
git init --quiet "$FACTORY_SEMGREP_RULES"
git -C "$FACTORY_SEMGREP_RULES" fetch --quiet --depth=1 https://github.com/semgrep/semgrep-rules.git bcee624f7732fd29d7fea9a3256a4aa9d3a9bbe3
git -C "$FACTORY_SEMGREP_RULES" checkout --quiet --detach FETCH_HEAD
git config --system --add safe.directory "$FACTORY_SEMGREP_RULES"
