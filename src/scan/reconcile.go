package scan

import "errors"

// A worker can hand off to review and release its GitHub lock between ticks.
// Reconcile the local assignment even when CI still holds the review launch.
func (i *issue) reconcileCoding() error {
	entry := i.entry
	if entry["stage"] != "coding" || entry["phase"] != "coding"+inFlight || entry["lock"] != working+"coding" {
		return nil
	}
	if number(entry["pid"]) < 1 || i.safeOutput(entry) == "" || !i.free(entry) {
		return nil
	}
	if delivered, err := i.codingDelivered(); err != nil || !delivered {
		return nil
	}
	if err := i.collect(i.key, entry); err != nil {
		return errors.New("coding summary unavailable")
	}
	if entry["collected_out"] == entry["run_out"] {
		entry["phase"], entry["lock"], entry["pid_state"] = i.phase, nil, dead
	}
	return nil
}
