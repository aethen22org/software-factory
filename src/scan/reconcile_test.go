package scan

import (
	"path/filepath"
	"strings"
	"testing"
)

func codingHandoff(t *testing.T) *fixture {
	t.Helper()
	f := setup(t, reviewLabel)
	f.cfg.CIRepositories = map[string]string{repo: strings.Repeat("a", 64)}
	f.fail = "/actions/runs"
	f.comments = []row{post(author, 2, receipt("coding")+"posted\n"+bot)}
	path := filepath.Join(f.cfg.Runs, "coding-1.out")
	put(t, path, "Resume this session with:\nSession: ok\nDuration: 1m 1s\nMessages: 4 (1 user, 3 tool calls)")
	f.ledger[key] = row{
		"stage": "coding", "phase": "coding" + inFlight, "lock": working + "coding",
		"pid": 77, "pid_state": alive, "coding_attempt": 1, "run_started_at": at(1),
		"review_runs": row{"coding": row{"started": at(1)}}, "run_out": path,
	}
	return f
}

func TestReconcileCodingHandoffBeforeCI(t *testing.T) {
	for _, collected := range []bool{false, true} {
		f := codingHandoff(t)
		entry := f.ledger[key]
		if collected {
			entry["collected_out"] = entry["run_out"]
		}
		f.plan(none)
		if entry["phase"] != "review" || entry["lock"] != nil || entry["pid_state"] != dead {
			t.Fatal(entry)
		}
		if entry["pid"] != 77 || entry["coding_attempt"] != 1 || entry["collected_out"] != entry["run_out"] || f.called("issue edit") {
			t.Fatal(entry, f.calls)
		}
	}
}

func TestPreserveUnconfirmedCodingHandoff(t *testing.T) {
	for name, prepare := range map[string]func(*fixture){
		"live": func(f *fixture) { f.probe = func(int) string { return alive } },
		"unknown child": func(f *fixture) {
			f.ledger[key]["windows_pids"] = []any{88}
			f.probe = func(pid int) string {
				if pid == 88 {
					return unknown
				}
				return dead
			}
		},
		"missing pid":        func(f *fixture) { delete(f.ledger[key], "pid") },
		"no footer":          func(f *fixture) { put(f.t, str(f.ledger[key]["run_out"]), "incomplete") },
		"no receipt":         func(f *fixture) { f.comments = []row{} },
		"unverified receipt": func(f *fixture) { f.comments[0] = post(author, 1, receipt("coding")+"posted\n"+bot) },
	} {
		t.Run(name, func(t *testing.T) {
			f := codingHandoff(t)
			prepare(f)
			f.plan(none)
			entry := f.ledger[key]
			if entry["phase"] != "coding"+inFlight || entry["lock"] != working+"coding" || entry["pid_state"] != alive {
				t.Fatal(entry)
			}
		})
	}
}

func TestReconcileReleasedApprovalLocks(t *testing.T) {
	for _, tt := range []struct{ stage, label, phase, body string }{
		{"triage", awaiting, awaitTriage, triageBody}, {"spec", specApproval, awaitSpec, spec},
	} {
		f := codingHandoff(t)
		f.labels(tt.label)
		f.comments = []row{post(author, 3, tt.body)}
		r := f.ledger[key]
		r["stage"], r["phase"], r["lock"] = tt.stage, tt.stage+inFlight, working+tt.stage
		f.plan(none)
		if r["phase"] != tt.phase || r["lock"] != nil || r["pid_state"] != dead || r["collected_out"] != r["run_out"] || f.called("issue edit") {
			t.Fatal(r, f.calls)
		}
	}
}

func TestCompletedIssueReconciliation(t *testing.T) {
	for name, prepare := range map[string]func(*fixture){
		"completed":         func(f *fixture) {},
		"open":              func(f *fixture) { f.item["state"] = "open" },
		"no terminal label": func(f *fixture) { f.labels(awaiting) },
		"still locked":      func(f *fixture) { f.labels(done, working+"triage") },
		"missing reason":    func(f *fixture) { delete(f.item, "state_reason") },
		"unverified child":  func(f *fixture) { f.probe = func(int) string { return unknown } },
		"unfinished":        func(f *fixture) { put(t, str(f.ledger[key]["run_out"]), "incomplete") },
	} {
		t.Run(name, func(t *testing.T) {
			f := codingHandoff(t)
			f.labels(done, "bugfix")
			f.item["state"], f.item["state_reason"] = "closed", "completed"
			r := f.ledger[key]
			r["stage"], r["phase"], r["lock"] = "triage", "triage"+inFlight, working+"triage"
			r["collected_out"] = r["run_out"]
			prepare(f)
			f.recoverTracked(repo, map[string]bool{})
			if (r["phase"] == "terminal" && r["lock"] == nil && r["pid_state"] == dead) != (name == "completed") ||
				f.called("issue edit") || f.called("PATCH") || f.called("pr ") || r["merge_sha"] != nil {
				t.Fatal(r, f.calls)
			}
		})
	}
}
