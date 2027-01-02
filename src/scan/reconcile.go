package scan

import (
	"errors"
	"slices"
	"strings"
	"time"

	"software-factory/progress"
)

// Publish the verified delivery before releasing the lock. A failed edit
// leaves the lock in place so the next scan can retry without a new worker.
func (i *issue) finishLabels(stage string) error {
	remove := []string{working + stage}
	switch stage {
	case "triage":
		id, data := i.proposalData(timeOf(i.entry["run_started_at"]), time.Time{}, 0)
		if id <= 0 {
			return errors.New("unverified triage proposal")
		}
		add := []string{awaiting, str(data["type"]), "complexity-" + str(data["complexity"])}
		if err := i.edit(addLabel, add...); err != nil {
			return err
		}
		for _, label := range []string{"enhancement", "bugfix", "complexity-low", "complexity-medium", "complexity-high"} {
			if !slices.Contains(add, label) {
				remove = append(remove, label)
			}
		}
	case "spec":
		if err := i.add(specApproval); err != nil {
			return err
		}
	}
	return i.drop(remove...)
}

// A recognizable heading is enough to flag a missing signature for review.
// Only the full stage parser may accept the delivery.
func (i *issue) workerReport(c row, stage string) bool {
	if !authored(c, workerLogin(i.cfg)) {
		return false
	}
	body := str(c["body"])
	if strings.Contains(body, bot) {
		return true
	}
	line, _, _ := strings.Cut(strings.TrimSpace(body), "\n")
	title := strings.ToLower(strings.TrimLeft(line, "# *_"))
	if stage == "spec" {
		return strings.HasPrefix(title, "spec #")
	}
	return strings.HasPrefix(title, "triage proposal")
}

func (i *issue) postedReport(stage string, start time.Time) bool {
	for _, c := range i.comments {
		if !timestamp(c).Before(start) && i.workerReport(c, stage) {
			return true
		}
	}
	return false
}

// Workers can release their GitHub lock between scans. In either state, a
// completed but unreadable delivery needs correction, not the same assignment.
func (i *issue) unverifiedReport() bool {
	stage := str(i.entry["stage"])
	if stage != "triage" && stage != "spec" {
		return false
	}
	if i.phase != stage+inFlight && i.phase != "await-"+stage+"-approval" {
		return false
	}
	start := timeOf(i.entry["run_started_at"])
	if start.IsZero() || number(i.entry["pid"]) < 1 || !i.free(i.entry) || !i.postedReport(stage, start) {
		return false
	}
	if !progress.Finished(i.safeOutput(i.entry)) || len(i.forged()) != 0 {
		return false
	}
	if stage == "spec" {
		return !i.bindSpec(time.Time{})
	}
	return i.proposalID(start, time.Time{}, 0) == 0
}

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
		if next != "terminal" {
			i.retireScratch(stage)
		}
	}
	return nil
}
