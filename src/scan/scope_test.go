package scan

import (
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"testing"
)

const scopeReport = "Factory findings:\nFactory blocker: F1 expand approved scope to src/example.go"

func scopeFixture(t *testing.T, stage, body string) *fixture {
	t.Helper()
	f := setup(t, working+stage, reviewLabel)
	f.reviews = []row{reviewRow(stage, 8, body)}
	out := filepath.Join(f.cfg.Runs, stage+".out")
	put(t, out, "Resume this session with:\nSession: ok\nDuration: 1m 1s\nMessages: 4 (1 user, 3 tool calls)")
	f.ledger[key] = row{"stage": stage, stage + "_attempt": 1, "lock": working + stage,
		"pid": 77, "run_started_at": at(7), "run_out": out, "spawn_head": head, "pr": prNum}
	return f
}

func TestScopeBlockerWaitsForOperator(t *testing.T) {
	for _, stage := range []string{"review", "adversary", "review-recheck"} {
		f := scopeFixture(t, stage, scopeReport)
		i := f.plan("blocked")
		if i.entry["phase"] != "escalated" || i.entry["lock"] != nil || len(f.work) != 0 ||
			!slices.Equal(i.pr.unresolved, []string{"F1"}) || i.pr.current.success() ||
			!f.called("--add-label "+escalated) || !f.called("--remove-label "+working+stage) || f.called("--add-label "+ready) {
			t.Fatal(i.entry, f.calls)
		}
		f.labels(escalated, reviewLabel)
		f.events = []row{labeled(author, 9, escalated)}
		f.plan(none)
		f.comments = append(f.comments, post(author, 10, "rerun coding: include src/example.go"))
		f.plan("rerun-coding")
	}
}

func TestScopeBlockerRequiresCurrentWorkerReport(t *testing.T) {
	for _, change := range []func(row){
		func(r row) { r["user"] = row{"login": "outside"} },
		func(r row) { r["commit_id"] = old },
		func(r row) { r["submitted_at"] = at(6) },
		func(r row) { r["body"] = strings.Replace(str(r["body"]), "Attempt 1", "Attempt 2", 1) },
		func(r row) { r["body"] = strings.Replace(str(r["body"]), "src/example.go", "", 1) },
	} {
		f := scopeFixture(t, "adversary", scopeReport)
		change(f.reviews[0])
		f.plan("empty-adversary->respawn")
		if f.called("--add-label " + escalated) {
			t.Fatal(f.calls)
		}
	}
}

func TestRepeatedDeferralNeedsExplicitScopeBlocker(t *testing.T) {
	const deferred = "\nFactory verdict: F1 deferred\nFactory head: " + head
	f := scopeFixture(t, "adversary", "Factory findings:"+deferred)
	appendAttempt := func(n int, body string) {
		f.ledger[key]["adversary_attempt"], f.ledger[key]["run_started_at"] = n, at(2*n+5)
		report := reviewRow("adversary", 2*n+6, body)
		report["body"] = strings.Replace(str(report["body"]), "Attempt 1", "Attempt "+strconv.Itoa(n), 1)
		f.reviews = append(f.reviews, report)
	}
	appendAttempt(2, "Factory findings:"+deferred)
	f.plan("empty-adversary->respawn")
	appendAttempt(3, scopeReport+deferred)
	f.plan("blocked")
}

func TestLateScopeBlockerStopsPendingRetry(t *testing.T) {
	f := scopeFixture(t, "adversary", scopeReport)
	reports := f.reviews
	f.reviews = []row{}
	job := f.plan("empty-adversary->respawn").workItem()
	if _, err := f.revalidate(job); err != nil {
		t.Fatal(err)
	}
	f.reviews = reports
	if _, err := f.revalidate(job); err != errChanged || f.called("issue edit") {
		t.Fatal("late scope blocker should cancel retry without editing labels", err, f.calls)
	}
	f.plan("blocked")
}

func TestScopeRevisionReturnsToSpecApproval(t *testing.T) {
	f := scopeFixture(t, "adversary", scopeReport)
	entry := f.plan("blocked").entry
	f.labels(escalated, reviewLabel)
	f.events = []row{labeled(author, 9, escalated)}
	f.comments = []row{post(author, 10, "rerun spec: revise the approved paths")}
	f.plan("rerun-spec")
	entry["stage"], entry["rerun_stage"], entry["spec_attempt"], entry["run_started_at"] = "spec", "spec", 1, at(11)
	f.comments = append(f.comments, post(author, 12, spec))
	f.plan(none)
	if f.called("--remove-label " + escalated) {
		t.Fatal("released without the spec approval gate")
	}
	f.labels(escalated, reviewLabel, specApproval)
	i := f.plan(none)
	if !slices.Equal(i.labels, []string{specApproval}) || entry["phase"] != awaitSpec || entry["pr"] != prNum {
		t.Fatal(i.labels, entry["phase"])
	}
	f.labels(i.labels...)
	f.plan(none)
	f.comments = append(f.comments, post(author, 13, "go"))
	f.plan(toCoding)
}
