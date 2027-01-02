package scan

import (
	"errors"
	"fmt"
	"io"
	"maps"
	"os"
	"path/filepath"
	"slices"

	"software-factory/config"
)

// Dead returns false when liveness cannot be determined. Cleanup must retain
// resources whenever a worker could still be using them.
func Dead(pid int) bool { return probePID(pid) == dead }

// Wait exposes only the intended stage and the reason it did not start.
type Wait struct {
	Stage  string `json:"stage"`
	Reason string `json:"reason"`
}

// Waiting reads the last scan without exporting operator notes or prompts.
func Waiting(state row) map[string]Wait {
	waits := make(map[string]Wait)
	for _, job := range rows(state["work"]) {
		key, reason := str(job["key"]), str(job["wait"])
		stage := stageFor(str(job["action"]))
		if stage == "" || (!issueKey.MatchString(key) && !projectKey.MatchString(key)) {
			continue
		}
		if reason == waitWorkerExit || reason == waitLocalCapacity {
			waits[key] = Wait{stage, reason}
		}
	}
	for _, job := range rows(state["spawned"]) {
		delete(waits, str(job["key"]))
	}
	return waits
}

// Status displays the last recorded phases without polling GitHub or launching work.
func Status(cfg config.Config, args []string) error {
	if len(args) != 0 {
		return errors.New("status takes no arguments")
	}
	e := engine{cfg: cfg}
	return e.status(os.Stdout)
}

func (e *engine) status(w io.Writer) error {
	if config.Redirected(e.cfg.Ledger) || config.Redirected(e.pendingPath()) {
		return errors.New("redirected factory state")
	}
	if err := e.load(); err != nil {
		return err
	}
	raw, err := os.ReadFile(filepath.Clean(e.pendingPath()))
	var state row
	if err == nil {
		if err = decode(raw, &state); err != nil {
			return err
		}
	} else if !errors.Is(err, os.ErrNotExist) {
		return err
	}
	lines := map[string]string{}
	for key, entry := range e.ledger {
		if phase := str(entry["phase"]); phase != "" && phase != "terminal" {
			lines[key] = phase
		}
	}
	for key, wait := range Waiting(state) {
		lines[key] = wait.Stage + " waiting for " + wait.Reason
	}
	for _, key := range slices.Sorted(maps.Keys(lines)) {
		fmt.Fprintln(w, key, lines[key])
	}
	return nil
}
