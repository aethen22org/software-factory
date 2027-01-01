package scan

import (
	"errors"

	"software-factory/progress"
)

func (i *issue) reconcileApproval() error {
	if i.phase == awaitTriage && i.entry["stage"] == "triage" || i.phase == awaitSpec && i.entry["stage"] == "spec" {
		return i.reconcile(i.phase)
	}
	return nil
}

// A worker may release its GitHub lock between ticks. Only retire the local
// assignment after all processes exit and its final output has been collected.
// The caller observes a verified handoff or a completed, factory:done issue.
func (i *issue) reconcile(next string) error {
	entry := i.entry
	stage := str(entry["stage"])
	if !validStage(stage) || entry["phase"] != stage+inFlight || entry["lock"] != working+stage {
		return nil
	}
	if number(entry["pid"]) < 1 || !i.free(entry) || !progress.Finished(i.safeOutput(entry)) {
		return nil
	}
	if next != "terminal" {
		if delivered, err := i.delivered(stage); err != nil || !delivered {
			return nil
		}
	}
	if err := i.collect(i.key, entry); err != nil {
		return errors.New("worker summary unavailable")
	}
	if entry["collected_out"] == entry["run_out"] {
		entry["phase"], entry["lock"], entry["pid_state"] = next, nil, dead
	}
	return nil
}
