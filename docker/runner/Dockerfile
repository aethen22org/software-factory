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
COPY scripts/quality.tflint.hcl docker/runner/tools.sh /opt/
RUN bash /opt/tools.sh && chmod 0700 /home/runner
# Product jobs use the same reviewed policy without a cross-repository token.
COPY config.yaml /opt/factory/
COPY .github/actionlint.yaml /opt/factory/.github/
COPY scripts/factory_config.py scripts/quality* /opt/factory/scripts/
COPY scripts/policies /opt/factory/scripts/policies/
USER runner
HEALTHCHECK --interval=10s --timeout=5s --start-period=10s \
    CMD test -x /home/runner/bin/Runner.Listener && test -w /home/runner && test -x /opt/tools/bin/coverage
