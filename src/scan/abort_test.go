package scan

import (
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
)

const abortLabel = "factory:abort"

func abortFixture(t *testing.T, labels ...string) *fixture {
	t.Helper()
	f := setup(t, append(labels, abortLabel)...)
	f.cfg.Raw["owners"] = row{"personal": "org"}
	f.events = []row{labeled(author, 4, abortLabel)}
	f.github = func(args []string) (any, bool) {
		if !slices.Contains(args, "PATCH") {
			return nil, false
		}
		if args[1] != "repos/"+repo+"/issues/1" || !slices.Contains(args, "state=closed") || !slices.Contains(args, "state_reason=not_planned") {
			t.Fatal(args)
		}
		var labels []string
		for _, a := range args {
			if l, ok := strings.CutPrefix(a, "labels[]="); ok {
				labels = append(labels, l)
			}
		}
		f.item["state"], f.item["state_reason"] = "closed", notPlanned
		f.labels(labels...)
		return f.item, true
	}
	return f
}

func TestAbortDrainsWorkerAndRetainsWork(t *testing.T) {
	f := abortFixture(t, reviewLabel, working+"adversary", "factory:approve-merge", "bugfix", "complexity-low")
	f.comments = []row{post(author, 5, "late delivery\n"+bot)}
	out := filepath.Join(f.cfg.Runs, "report.out")
	put(t, out, "Resume this session with:\nSession: ok\nDuration: 1m 1s\nMessages: 4 (1 user, 3 tool calls)")
	entry := row{"phase": "adversary" + inFlight, "stage": "adversary", "lock": working + "adversary",
		"run_started_at": at(1), "pr": prNum, "run_out": out, "handoff_state": "ready", "ready_head": head}
	f.ledger[key] = entry
	checkWait := func() {
		t.Helper()
		if err := f.tick(); err != nil || len(f.work) != 0 || !f.called("/events") || f.called("PATCH") || f.called("issue edit") ||
			entry["lock"] == nil || !slices.Contains(f.lines, key+" adversary-in-flight abort-wait") {
			t.Fatal(err, f.calls, f.lines, entry)
		}
	}
	checkWait() // Missing PID while locked.
	entry["pid"], entry["windows_pids"] = 20, []any{21}
	for _, state := range []string{alive, unknown} {
		f.probe = func(pid int) string {
			if pid == 21 {
				return state
			}
			return dead
		}
		checkWait()
	}
	f.probe = func(int) string { return dead }
	if err := f.tick(); err != nil || f.errs != 0 || len(f.work) != 0 {
		t.Fatal(err, f.lines)
	}
	if err := f.load(); err != nil {
		t.Fatal(err)
	}
	entry = f.ledger[key]
	if entry["phase"] != "terminal" || entry["lock"] != nil || entry["handoff_state"] != nil || entry["ready_head"] != nil || entry["merge_sha"] != nil ||
		number(entry["pr"]) != prNum || entry["collected_out"] != out || entry["abort_pending"] != nil {
		t.Fatal(entry)
	}
	if _, err := os.Stat(out); err != nil || f.called("pr ") || f.called("issue edit") || f.called("issue comment") {
		t.Fatal(err, f.calls)
	}
	if !slices.Equal(f.makeIssue().labels, []string{"bugfix", "complexity-low", done}) {
		t.Fatal(f.item)
	}
	f.calls = nil
	if err := f.tick(); err != nil || f.called("PATCH") || len(f.work) != 0 {
		t.Fatal(err, f.calls)
	}
}

func TestAbortRevalidatesBeforeClosing(t *testing.T) {
	for name, change := range map[string]func(*fixture){
		"removed":            func(f *fixture) { f.labels(queued) },
		"operator removed":   func(f *fixture) { f.member = "pending" },
		"reapplied":          func(f *fixture) { f.events = append(f.events, labeled(author, 7, abortLabel)) },
		"worker appeared":    func(f *fixture) { f.labels(abortLabel, working+"review") },
		"completed":          func(f *fixture) { f.item["state"], f.item["state_reason"] = "closed", "completed" },
		"events unavailable": func(f *fixture) { f.fail = "/events" },
		"merge submitted":    func(f *fixture) { f.ledger[key] = row{"landing": row{"submitted": true}} },
	} {
		t.Run(name, func(t *testing.T) {
			f := abortFixture(t, queued)
			f.plan(abortAction)
			change(f)
			f.dispatch()
			if f.called("PATCH") || f.errs == 0 {
				t.Fatal(f.calls)
			}
		})
	}
}

func TestAbortBlocksStaleWork(t *testing.T) {
	f, job := mergeFixture(t)
	f.labels(reviewLabel, ready, abortLabel, "factory:approve-merge")
	f.events = append(f.events, labeled(author, 16, abortLabel))
	if f.merge(job) == nil || f.called("pr merge") {
		t.Fatal(f.calls)
	}
	f = setup(t, awaiting)
	f.comments = []row{post(author, 2, "revise: change the target")}
	f.plan("revise-triage")
	f.labels(awaiting, abortLabel)
	f.events = []row{labeled(author, 4, abortLabel)}
	if _, err := f.revalidate(f.work[0]); err == nil {
		t.Fatal("stale handoff accepted")
	}
	f.events = []row{labeled("outside", 4, abortLabel)}
	if err := f.makeIssue().plan(false); err == nil || f.called("PATCH") {
		t.Fatal("untrusted label accepted")
	}
}

func TestAbortBeforeFirstLaunch(t *testing.T) {
	for _, byLabel := range []bool{false, true} {
		f := abortFixture(t)
		f.item["user"], f.item["comments"] = row{"login": "outside"}, 0
		if !byLabel {
			f.labels()
			f.item["comments"] = 1
			f.comments = []row{post(author, 3, "abort")}
		}
		if err := f.tick(); err != nil || !f.called("PATCH") || len(f.ledger) != 0 || f.called("issue edit") || f.errs != 0 {
			t.Fatal(err, f.calls, f.lines)
		}
	}
}

func TestAbortCommentSurvivesWorkerButNotReopen(t *testing.T) {
	f := setup(t, done)
	f.comments = []row{post(author, 3, "abort"), post(author, 4, "report\n"+bot)}
	f.plan(abortAction)
	f.events = []row{{"event": "reopened", "created_at": at(6)}}
	f.plan(none)
	f.comments = append(f.comments, post(author, 7, "abort"))
	f.plan(abortAction)
}

func TestAbortAlreadyClosedAndLostResponse(t *testing.T) {
	f := abortFixture(t, done, "bugfix")
	f.item["state"], f.item["state_reason"] = "closed", notPlanned
	f.ledger[key] = row{"phase": awaitTriage, "stage": "triage", "pid": 14}
	f.fail = "PATCH"
	if err := f.tick(); err != nil || f.errs != 1 || f.ledger[key]["phase"] != awaitTriage {
		t.Fatal(err, f.lines)
	}
	f.fail = ""
	if err := f.tick(); err != nil || !slices.Equal(f.makeIssue().labels, []string{"bugfix", done}) || f.ledger[key]["phase"] != "terminal" {
		t.Fatal(err, f.lines)
	}

	f = abortFixture(t, working+"coding")
	f.ledger[key] = row{"stage": "coding", "lock": working + "coding", "pid": 23}
	update := f.github
	f.github = func(args []string) (any, bool) {
		_, handled := update(args)
		return nil, handled
	}
	if err := f.tick(); err != nil || f.errs != 1 || f.ledger[key]["lock"] == nil {
		t.Fatal(err, f.lines)
	}
	f.calls = nil
	if err := f.load(); err != nil {
		t.Fatal(err)
	}
	if err := f.tick(); err != nil || f.called("PATCH") || f.ledger[key]["lock"] != nil || f.ledger[key]["phase"] != "terminal" {
		t.Fatal(err, f.calls, f.lines)
	}
}
