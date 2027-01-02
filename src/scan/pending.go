package scan

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"os"
	"path/filepath"
	"slices"
	"strings"

	"software-factory/config"
)

var errChanged = errors.New("pending request changed or unverifiable")

func (e *engine) pendingPath() string { return filepath.Join(e.cfg.State, "pending.json") }
func (e *engine) pending(key, action string) error {
	if !handoff(action) || config.Redirected(e.pendingPath()) {
		return errChanged
	}
	raw, err := os.ReadFile(filepath.Clean(e.pendingPath()))
	var state row
	if err != nil || decode(raw, &state) != nil {
		return errChanged
	}
	job, err := outstanding(state, key, action)
	if err != nil {
		return err
	}
	n := number(job["handoff"])
	if n <= 0 || n != attempt(e.ledger[key], stageFor(action))+1 {
		return errChanged
	}
	// A wait describes the last scan only. Recheck capacity and authorization
	// under the lock before allowing any pending request to launch.
	delete(job, "wait")
	if err = e.launch(job); err != nil {
		if errors.Is(err, errLocalBusy) {
			if writeErr := config.WriteJSON(e.pendingPath(), state); writeErr != nil {
				return writeErr
			}
		}
		return err
	}
	delete(job, "handoff")
	state["spawned"] = append(rows(state["spawned"]), e.result(job, "spawn", nil))
	if err = e.save(); err != nil {
		return err
	}
	if err = config.WriteJSON(e.pendingPath(), state); err != nil {
		return err
	}
	if !e.monitor {
		fmt.Printf("spawned %s attempt %d\n", stageFor(action), n)
	}
	return nil
}
func outstanding(state row, key, action string) (row, error) {
	if _, ok := state["spawned"].([]any); !ok {
		return nil, errChanged
	}
	if slices.ContainsFunc(rows(state["spawned"]), func(r row) bool { return r["key"] == key }) {
		return nil, errChanged
	}
	var selected row
	for _, job := range rows(state["work"]) {
		if job["key"] != key || job["action"] != action {
			continue
		}
		if selected != nil {
			return nil, errChanged
		}
		selected = job
	}
	if selected == nil {
		return nil, errChanged
	}
	return selected, nil
}

func sameJob(job, verified row) bool {
	// Compare every field that could enter a prompt, even if a future version
	// adds one. The handoff counter was checked separately under the lock.
	job = maps.Clone(job)
	verified = maps.Clone(verified)
	delete(job, "handoff")
	delete(verified, "handoff")
	a, first := json.Marshal(job)
	b, second := json.Marshal(verified)
	return first == nil && second == nil && bytes.Equal(a, b)
}

func (e *engine) revalidate(job row) (*issue, error) {
	a, key := str(job["action"]), str(job["key"])
	if a == newRepo {
		return e.revalidateCard(job)
	}
	i, err := e.current(key)
	if err != nil || i.raw["state"] != "open" || i.entry["head_rewrite"] != nil {
		return nil, errChanged
	}
	if isRetry(a) {
		if !i.retryPending(a) {
			return nil, errChanged
		}
	} else if err = i.plan(true); err != nil {
		return nil, err
	}
	if i.action != a || !sameJob(job, i.workItem()) {
		return nil, errChanged
	}
	return i, nil
}

func (i *issue) retryPending(action string) bool {
	stage := stageFor(action)
	i.phase, i.action = phase(i.labels), action
	if i.phase != stage+inFlight || i.entry["stage"] != stage || !i.free(i.entry) || i.approvals() != nil || i.approved["abort"] == true || len(i.forged()) != 0 {
		return false
	}
	if !i.retryTarget(stage) || i.unverifiedReport() {
		return false
	}
	// A receipt or scope blocker may have arrived after the worker exited.
	// Recheck the current PR head before launching a replacement.
	if strings.HasPrefix(action, "empty-") || stage == "coding" && i.enrolled() {
		delivered, err := i.delivered(stage)
		if err != nil || delivered || i.pr != nil && (needsScopeApproval(i.pr.current.blockers) || stage == "coding" && len(i.pr.current.blockers) > 0) {
			return false
		}
	}
	return !reviewStage(stage) || i.qualify() == nil && i.action == action
}

func (e *engine) revalidateCard(job row) (*issue, error) {
	fresh := *e
	fresh.work, fresh.lines = nil, nil
	if err := fresh.projects(false); err != nil {
		return nil, err
	}
	for _, candidate := range fresh.work {
		if strings.HasPrefix(str(candidate["key"]), "project:") && sameJob(job, candidate) {
			key := str(candidate["key"])
			return &issue{engine: e, key: key, entry: e.ledger[key], action: newRepo}, nil
		}
	}
	return nil, errChanged
}
