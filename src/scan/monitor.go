package scan

import (
	"errors"
	"slices"
	"strings"
)

// The installed monitor already holds the scan lock. Use the same one-shot
// revalidation as --launch-pending, including for drafts queued by projects().
func (e *engine) launchReady() {
	for _, job := range e.work {
		key, action := str(job["key"]), str(job["action"])
		if !handoff(action) || number(job["handoff"]) < 1 || e.ledger[key]["handoff_state"] != "ready" {
			continue
		}
		if err := e.pending(key, action); err != nil && !errors.Is(err, errLocalBusy) {
			e.problem(key + " " + action + " handoff failed")
		}
	}
}

// Hermes starts an exclusive model turn on every change in monitor stdout.
// Send only work still requiring attention. Script errors already have an
// independent alert path and must not start a troubleshooting conversation.
func (e *engine) monitorResult(merges []row) (string, error) {
	var notices, failures []string
	for _, line := range e.lines {
		switch {
		case strings.HasPrefix(line, "SCAN-ERROR "):
			failures = append(failures, line)
		case strings.HasSuffix(line, " blocked"), strings.HasSuffix(line, " "+repairRequired),
			strings.Contains(line, " forge-"), strings.Contains(line, " rerun-conflict "):
			notices = append(notices, line)
		}
	}
	for _, merge := range merges {
		if merge["ok"] == true {
			notices = append(notices, str(merge["key"])+" merged")
		}
	}
	if len(notices) > 0 {
		slices.Sort(notices)
		return strings.Join(append(notices, failures...), "\n"), nil
	}
	if len(failures) > 0 {
		return "", errors.New(strings.Join(failures, "\n"))
	}
	return "TICK: nothing actionable.", nil
}
