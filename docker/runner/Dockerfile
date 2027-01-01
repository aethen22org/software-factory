# Node 24, Debian Bookworm slim
FROM node@sha256:57701ab7c5e907b8a28c043c4ae5dad66156fc2016bc05602f07d688cf2c0202 AS node
FROM ghcr.io/actions/actions-runner@sha256:c42d2486c3e48af611257202bf1616cceaa916d5b56d5a1c84a5a138d206e84f AS runner
USER root
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get -y upgrade \
    && apt-get install -y --no-install-recommends \
      ca-certificates curl jq openjdk-21-jre-headless python3-venv python-is-python3 unzip \
    && rm -rf /var/lib/apt/lists/* && gpasswd -d runner sudo
ENV PATH="/opt/tools/bin:/usr/local/go/bin:${PATH}" \
    PIP_NO_INPUT=1 SEMGREP_SEND_METRICS=off TF_IN_AUTOMATION=true \
    FACTORY_SEMGREP_RULES=/opt/semgrep-rules TFLINT_PLUGIN_DIR=/opt/tflint
USER runner
WORKDIR /home/runner

FROM runner AS quality
USER root
COPY requirements-tools.txt /opt/
RUN python3 -m venv /opt/tools \
    && /opt/tools/bin/pip install --no-cache-dir -r /opt/requirements-tools.txt
COPY src/cron/quality.tflint.hcl docker/runner/tools.sh /opt/
RUN bash /opt/tools.sh && chmod 0700 /home/runner
COPY config.yaml /opt/factory/
COPY --from=node /usr/local/bin/node /usr/local/bin/
COPY --from=node /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
# Chromium headless shell for projects that declare Playwright coverage.
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && apt-get update && apt-get install -y --no-install-recommends gh \
       libasound2t64 libatk-bridge2.0-0t64 libatk1.0-0t64 libcairo2 libcups2t64 libdrm2 \
       libgbm1 libglib2.0-0t64 libnspr4 libnss3 libpango-1.0-0 libx11-6 libxcb1 \
       libxcomposite1 libxdamage1 libxext6 libxfixes3 libxkbcommon0 libxrandr2 fonts-liberation \
    && rm -rf /var/lib/apt/lists/* \
    && for tool in node npm go git gh osemgrep govulncheck golangci-lint actionlint trivy tflint \
       terraform osv-scanner coverage bandit pip-audit zizmor sonar-scanner; \
       do command -v "$tool" || exit 1; done
# Product jobs use the same release without a cross-repository token.
COPY .github/actionlint.yaml /opt/factory/.github/
COPY src /opt/factory/src
RUN install -d -m 0755 /opt/factory/bin \
    && go -C /opt/factory/src run ./cmd/build \
    && go clean -cache -modcache
USER runner
RUN /opt/factory/bin/factory version --check && test ! -w /opt/factory/bin
HEALTHCHECK --interval=10s --timeout=5s --start-period=10s \
    CMD test -x /home/runner/bin/Runner.Listener && test -w /home/runner && test -x /opt/tools/bin/coverage
