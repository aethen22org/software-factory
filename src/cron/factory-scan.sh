#!/usr/bin/env bash
# Hermes passes a native Windows path to Git Bash.
entry=${0//\\//}
bin="${entry%/*}/../runtime/software-factory/bin"
factory="$bin/factory"
[[ ! -f "$factory.exe" ]] || factory="$factory.exe"
"$factory" factory-scan --monitor
status=$?
[[ $status == 75 ]] || exit "$status"

# Windows locks a running image. Only the installed Go monitor can request
# a second pass from a private copy, so the real executable stays in place.
helper=$(mktemp "$bin/.factory-refresh-XXXXXXXX.exe") || exit 1
trap 'rm -f -- "$helper"' EXIT
cp -- "$factory" "$helper" && chmod 700 "$helper" && "$helper" factory-scan --monitor
