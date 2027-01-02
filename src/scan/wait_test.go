package scan

import (
	"os"
	"path/filepath"
	"slices"
	"testing"
)

func waitingTick(t *testing.T, f *fixture, reason string) {
	t.Helper()
	f.monitor = true
	f.cfg.Raw["owners"] = row{"personal": "org"}
	if err := f.tick(); err != nil {
		t.Fatal(err)
	}
	data, err := os.ReadFile(filepath.Clean(f.pendingPath()))
	var state row
	if err != nil || decode(data, &state) != nil {
		t.Fatal("invalid pending queue", err)
	}
	jobs := rows(state["work"])
	if len(jobs) != 1 || jobs[0]["wait"] != reason || len(rows(state["spawned"])) > 0 || f.errs != 0 || f.called("issue edit") {
		t.Fatal(state, f.lines, f.calls)
	}
}

func TestApprovedTriageWaitsThenRechecks(t *testing.T) {
	f := approvalRun(t, "triage", false)
	f.labels(awaiting, approved)
	f.comments = append(f.comments, post(author, 4, triageBody))
	f.events = []row{labeled(author, 5, approved)}
	f.cfg.Raw["worker"] = row{"local_parallelism": 1}
	f.ledger["org/other#2"] = row{"provider": localProvider, "pid": 88}
	f.probe = func(int) string { return alive }
	waitingTick(t, f, "worker-exit")
	f.probe = func(pid int) string {
		if pid == 88 {
			return alive
		}
		return dead
	}
	waitingTick(t, f, "local-capacity")
	if !slices.Contains(f.lines, key+" spec waiting-worker-exit") || !slices.Contains(f.lines, key+" spec waiting-local") || attempt(f.ledger[key], "spec") != 0 {
		t.Fatal(f.lines, f.ledger)
	}
	f.labels(awaiting)
	f.probe = func(int) string { return dead }
	if err := f.tick(); err != nil || len(f.work) != 0 || f.called("issue edit") {
		t.Fatal("revoked approval replayed", err, f.work)
	}
}

func TestApprovedSpecResumesAfterWorkerExit(t *testing.T) {
	f := setup(t, specApproval)
	f.comments = []row{post(author, 4, "go")}
	f.install("coding")
	f.ledger[key] = row{"stage": "spec", "pid": 77}
	f.probe = func(int) string { return alive }
	waitingTick(t, f, "worker-exit")
	f.probe = func(int) string { return dead }
	if err := f.tick(); err != nil || attempt(f.ledger[key], "coding") != 1 || !f.called("--remove-label "+specApproval) {
		t.Fatal(err, f.lines, f.calls)
	}
}

func TestReusedPIDAfterCollectedSpec(t *testing.T) {
	f := approvalRun(t, "spec", false)
	f.comments = []row{post(author, 4, spec)}
	f.plan(none)
	entry := f.ledger[key]
	if entry["pid_state"] != dead || entry["lock"] != nil || entry["collected_out"] != entry["run_out"] {
		t.Fatal(entry)
	}
	f.probe = func(int) string { return alive }
	if !f.free(entry) {
		t.Fatal("a reused PID blocked the next assignment")
	}
	entry["lock"] = working + "spec"
	if f.free(entry) {
		t.Fatal("active lock ignored")
	}
	entry["lock"], entry["pid_state"] = nil, unknown
	if f.free(entry) {
		t.Fatal("unconfirmed exit ignored")
	}
	entry["pid_state"], entry["collected_out"] = dead, "other.out"
	if f.free(entry) {
		t.Fatal("different attempt ignored")
	}
	entry["collected_out"] = entry["run_out"]
	put(t, str(entry["run_out"]), "incomplete")
	if f.free(entry) {
		t.Fatal("missing terminal evidence ignored")
	}
}

func TestUnknownWorkerDoesNotHideLaunchFailure(t *testing.T) {
	f := setup(t, specApproval)
	f.comments = []row{post(author, 4, "go")}
	f.ledger[key] = row{"stage": "spec", "pid": 77, "windows_pids": []any{88}}
	f.probe = func(pid int) string {
		if pid == 88 {
			return unknown
		}
		return alive
	}
	f.plan(toCoding)
	spawned, _ := f.dispatch()
	if len(spawned) != 1 || spawned[0]["ok"] != false || f.errs != 1 || f.called("issue edit") {
		t.Fatal(f.lines, spawned)
	}
}

func TestMonitorPersistsHandoffWait(t *testing.T) {
	f := setup(t, awaiting)
	f.comments = []row{post(author, 2, "revise triage: improve")}
	f.cfg.Raw["worker"] = row{"local_parallelism": 1}
	f.ledger["org/other#2"] = row{"provider": localProvider, "pid": 88}
	f.probe = func(int) string { return alive }
	waitingTick(t, f, "local-capacity")
	if attempt(f.ledger[key], "triage") != 0 {
		t.Fatal(f.ledger)
	}
}
