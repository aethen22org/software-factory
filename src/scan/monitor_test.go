package scan

import (
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"software-factory/config"
)

func TestScriptTickOutput(t *testing.T) {
	f := setup(t)
	for _, line := range []string{"REPOS 1", "PROJECTS none", key + " handoff revise-triage hold", key + " await-triage-approval none", key + " triage waiting-local", key + " spec-in-flight collect-spec"} {
		f.lines = append(f.lines, line)
		if got, err := f.monitorResult(nil); err != nil || got != "" {
			t.Fatal(got, err)
		}
	}
	f.lines = append(f.lines, key+" triage blocked", key+" review "+repairRequired)
	got, err := f.monitorResult([]row{{"key": key, "ok": true}})
	if err != nil || !strings.Contains(got, "merged") || !strings.Contains(got, "blocked") || !strings.Contains(got, repairRequired) || strings.Contains(got, "waiting-local") {
		t.Fatal(got, err)
	}
	f.problem("personal repositories unavailable")
	if got, err := f.monitorResult(nil); got != "" || err == nil || !strings.Contains(err.Error(), "blocked") || !strings.Contains(err.Error(), "SCAN-ERROR") {
		t.Fatal(got, err)
	}
	f.lines = f.lines[len(f.lines)-1:]
	if got, err := f.monitorResult([]row{{"ok": false}}); got != "" || err == nil || !strings.Contains(err.Error(), "SCAN-ERROR") {
		t.Fatal(got, err)
	}
}

func TestScheduledHandoffUsesPendingValidation(t *testing.T) {
	for _, scenario := range []string{"ready", "changed", "hold"} {
		t.Run(scenario, func(t *testing.T) {
			f := reviewed(t)
			f.monitor = true
			f.ledger[key]["stage"] = "coding"
			f.comments = f.comments[:1]
			f.install("review")
			if scenario == "hold" {
				f.ledger[key]["pid"] = 10
				f.probe = func(int) string { return unknown }
			}
			f.plan(toReview)
			if err := config.WriteJSON(f.pendingPath(), row{"work": f.work, "spawned": []row{}}); err != nil {
				t.Fatal(err)
			}
			if scenario == "changed" {
				f.pr["headRefOid"] = old
			}
			f.launchReady()
			raw, err := os.ReadFile(filepath.Clean(f.pendingPath()))
			var queue row
			if err != nil || decode(raw, &queue) != nil {
				t.Fatal("invalid pending queue")
			}
			started := len(rows(queue["spawned"])) == 1
			if started != (scenario == "ready") || f.called("--add-label "+working+"review") != started || (f.errs > 0) != (scenario == "changed") {
				t.Fatal(f.lines, f.calls)
			}
			if started && f.pending(key, toReview) == nil {
				t.Fatal("monitor handoff could be replayed")
			}
		})
	}
}

func TestLocalCapacityDoesNotSpendAnAttempt(t *testing.T) {
	f := setup(t, queued)
	f.cfg.Raw["worker"] = row{"local_parallelism": 2}
	f.ledger["org/demo#2"] = row{"provider": localProvider, "pid": 21}
	f.ledger["org/demo#3"] = row{"provider": localProvider, "pid": 31}
	f.ledger["org/demo#4"] = row{"provider": "openai-codex", "pid": 41}
	f.ledger["org/demo#5"] = row{"provider": localProvider, "pid": 51, "run_out": "old.out", "collected_out": "old.out"}
	f.probe = func(pid int) string {
		if pid == 31 {
			return unknown
		}
		return alive
	}
	f.plan("start-triage")
	spawned, _ := f.dispatch()
	if len(spawned) != 0 || f.errs != 0 || f.called("issue edit") || attempt(f.ledger[key], "triage") != 0 || !f.localBusy("spec") || f.localBusy("coding") || f.localBusy("review") {
		t.Fatal(f.lines, f.calls)
	}
	f.comments = []row{post(author, 2, "revise triage: improve")}
	f.labels(awaiting)
	f.work = nil
	f.plan("revise-triage")
	if err := config.WriteJSON(f.pendingPath(), row{"work": f.work, "spawned": []row{}}); err != nil {
		t.Fatal(err)
	}
	f.launchReady()
	if f.errs != 0 || !errors.Is(f.pending(key, "revise-triage"), errLocalBusy) {
		t.Fatal("manual and scheduled launches must share capacity")
	}
	f.probe = func(pid int) string {
		if pid == 21 {
			return dead
		}
		return alive
	}
	if f.localBusy("spec") || errors.Is(f.pending(key, "revise-triage"), errLocalBusy) {
		t.Fatal("exited worker still counted")
	}
}

func TestMonitorRequiresInstalledRuntime(t *testing.T) {
	f := setup(t)
	t.Setenv("FACTORY_STAGE_WORKER", "")
	t.Setenv("GITHUB_ACTIONS", "")
	if Run(f.cfg, []string{"--monitor"}) == nil {
		t.Fatal("uninstalled monitor accepted")
	}
	f.cfg.Installed = true
	if err := Run(f.cfg, []string{"--monitor"}); err != nil {
		t.Fatal(err)
	}
	t.Setenv("FACTORY_STAGE_WORKER", "1")
	if Run(f.cfg, []string{"--monitor"}) == nil {
		t.Fatal("worker monitor accepted")
	}
}
