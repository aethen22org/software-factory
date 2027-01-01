package scan

import (
	"errors"
	"maps"
	"slices"
	"strings"
)

const (
	notPlanned   = "not_planned"
	abortPending = "abort_pending"
)

func (i *issue) abortSafe() bool {
	locked := strings.HasSuffix(i.phase, inFlight) || strings.HasSuffix(str(i.entry["phase"]), inFlight) || str(i.entry["lock"]) != ""
	return (!locked || len(pids(i.entry)) > 0) && i.free(i.entry)
}

func (i *issue) planAbort() {
	if !i.abortSafe() {
		i.display = "abort-wait"
		return
	}
	i.action, i.operatorMeta = abortAction, obj(i.meta[abortAction])
}

// An operator may have closed a tracked issue before applying the label.
func (e *engine) closedAbort(key string) {
	i, err := e.current(key)
	if err != nil {
		e.problem(key + " unable to verify closure")
		return
	}
	if i.raw["state"] != "closed" {
		return
	}
	if i.raw["state_reason"] == "completed" && finalLabels(i.labels) {
		if err := i.reconcile("terminal"); err != nil {
			e.problem(key + " completion summary unavailable")
		}
		return
	}
	if i.raw["state_reason"] != notPlanned {
		return
	}
	i.phase = phase(i.labels)
	if pending := obj(i.entry[abortPending]); pending != nil && finalLabels(i.labels) && i.abortSafe() {
		if err = i.finishAbort(pending); err != nil {
			e.problem(key + " abort log failed")
		}
		return
	}
	if !slices.Contains(i.labels, i.gates()[abortAction]) {
		return
	}
	if err = i.approvals(); err != nil || i.approved[abortAction] != true {
		e.problem(key + " unverified closed abort")
		return
	}
	i.planAbort()
	i.enqueue()
}

func finalLabels(labels []string) bool {
	return slices.Contains(labels, done) && !slices.ContainsFunc(labels, func(l string) bool {
		return strings.HasPrefix(l, "factory:") && l != done
	})
}

func (e *engine) abort(job row) error {
	i, err := e.current(str(job["key"]))
	if err != nil || i.entry["landing"] != nil || i.raw["state"] == "closed" && i.raw["state_reason"] != notPlanned {
		return errChanged
	}
	clear(e.members)
	i.phase = phase(i.labels)
	if err = i.approvals(); err != nil || i.approved[abortAction] != true || !maps.Equal(obj(i.meta[abortAction]), obj(job["operator"])) || !i.abortSafe() {
		return errChanged
	}
	// Close and consume the factory labels together. Never touch the PR,
	// branch, checkout or unrelated issue labels.
	args := []string{"api", i.endpoint(), "-X", "PATCH", "-f", "state=closed", "-f", "state_reason=" + notPlanned, "-f", "labels[]=" + done}
	for _, label := range i.labels {
		if !strings.HasPrefix(label, "factory:") && label != i.gates()[abortAction] {
			args = append(args, "-f", "labels[]="+label)
		}
	}
	updated, err := e.read(args...)
	labels, labelErr := labelsOf(updated)
	if err != nil || labelErr != nil || number(updated["number"]) != i.num || updated["state"] != "closed" || updated["state_reason"] != notPlanned || !finalLabels(labels) {
		return errors.New("abort closure unconfirmed")
	}
	return i.finishAbort(obj(i.meta[abortAction]))
}

func (i *issue) finishAbort(operator row) error {
	if len(i.entry) > 0 {
		delete(i.entry, abortPending)
		delete(i.entry, "handoff_state")
		delete(i.entry, "ready_head")
		i.entry["phase"], i.entry["lock"] = "terminal", nil
	}
	i.lines = append(i.lines, i.key+" aborted")
	return i.log(row{"kind": abortAction, "item": i.key, "stage": i.entry["stage"], "status": "ok", "worker": "none",
		"approved_by": operator["actor"], "approved_at": operator["ts"]})
}
