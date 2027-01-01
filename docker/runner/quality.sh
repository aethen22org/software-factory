#!/usr/bin/env bash
# Actions passes the workflow step as $1. Private jobs already run in the image.
set -euo pipefail
export FACTORY_REPORTS="$RUNNER_TEMP/reports"
mkdir -p "$FACTORY_REPORTS"
if [[ "$RUNNER_ENVIRONMENT" == self-hosted ]]; then
  cd source
  exec bash -eo pipefail "$1"
fi

# Public jobs use disposable containers on the GitHub-hosted VM. No listener,
# host mounts, Actions credentials or Docker socket are passed to the checks.
[[ "$RUNNER_ENVIRONMENT" == github-hosted ]]
docker build -t software-factory-ci:local -f factory/docker/runner/Dockerfile factory
compose=(docker compose -f factory/runtime/runner-compose.yml)
service=factory-ci
env_args=(-e GITHUB_ACTIONS -e FACTORY_ROOT -e FACTORY_EXPECTED_HEAD -e FACTORY_BUILD_NPM -e FACTORY_REPORTS=/home/runner/reports)
if [[ ${2:-} == sonar ]]; then
  service=factory-sonar
  # Elasticsearch runs only in this job's disposable Sonar service.
  sudo sysctl -w vm.max_map_count=524288
  env_args+=(-e SONAR_BOOTSTRAP_PASSWORD=admin)
fi
trap '"${compose[@]}" down --volumes' EXIT
"${compose[@]}" up -d --wait "$service"
tar -cf - source -C "$RUNNER_TEMP" reports | "${compose[@]}" exec -T "$service" tar -xf -
status=0
"${compose[@]}" exec -T -w /home/runner/source "${env_args[@]}" "$service" bash -eo pipefail -s < "$1" || status=$?
"${compose[@]}" cp "$service:/home/runner/reports/." "$FACTORY_REPORTS"
exit "$status"
