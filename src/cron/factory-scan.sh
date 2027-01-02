#!/usr/bin/env bash
# Hermes passes a native Windows path to Git Bash.
entry=${0//\\//}
exec "${entry%/*}/../runtime/software-factory/bin/factory" factory-scan --monitor
