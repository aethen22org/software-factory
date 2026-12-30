package scan

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"
)

func receipt(stage string) string { return "Factory " + stage + ": N=" + head + "\nAttempt 1: PR #7\n" }
func reviewRow(stage string, n int, extra string) row {
	r := post(author, n, receipt(stage)+extra+"\n"+bot)
	r["state"], r["submitted_at"], r["commit_id"] = "COMMENTED", at(n), head
	return r
}
func reviewed(t *testing.T) *fixture {
	t.Helper()
	f := setup(t, reviewLabel)
	f.ledger[key] = row{"stage": "adversary", "pid": 77, "run_started_at": at(7), "coding_attempt": 1, "review_attempt": 1, "adversary_attempt": 1, "pr": prNum,
		"review_runs": row{"coding": row{"started": at(1)}, "review": row{"started": at(3), "head": head}, "adversary": row{"started": at(7), "head": head}}}
	for n, stage := range []string{"coding", "review", "adversary"} {
		f.comments = append(f.comments, post(author, 2+4*n, receipt(stage)+"posted\n"+bot))
	}
	f.reviews = []row{reviewRow("review", 4, "Factory findings: F1 src/example.go:1"), reviewRow("adversary", 8, "Factory findings:\nFactory verdict: F1 withdrawn\nFactory head: "+head+"\nConfirmed safe by direct inspection.")}
	return f
}
func TestReceipts(t *testing.T) {
	for length, want := range []string{none, toReview, toAdversary, none} {
		f := reviewed(t)
		f.comments = f.comments[:length]
		i := f.plan(want)
		if (length == 3) != f.called("--add-label "+ready) {
			t.Fatal(length, i.entry, f.calls)
		}
		if handoff(want) && (i.entry["handoff_state"] != "ready" || !strings.Contains(strings.Join(f.lines, "\n"), "handoff "+want+" ready")) {
			t.Fatal(f.lines)
		}
	}
	f := reviewed(t)
	f.comments = f.comments[:1]
	f.probe = func(int) string { return unknown }
	if i := f.plan(toReview); i.entry["handoff_state"] != "hold" {
		t.Fatal(i.entry)
	}
	f.comments[0]["body"] = strings.Replace(str(f.comments[0]["body"]), head, old, 1)
	f.plan(none)
}
func TestReviewInvalidAndIncomplete(t *testing.T) {
	for _, change := range []func(*fixture){
		func(f *fixture) { f.reviews[1]["user"] = row{"login": "untrusted"} },
		func(f *fixture) { f.reviews[1]["commit_id"] = old },
		func(f *fixture) { f.reviews[1]["state"] = "PENDING" },
		func(f *fixture) { f.reviews[1]["submitted_at"] = at(2) },
		func(f *fixture) { f.reviews[1]["body"] = "quoted\n" + bot },
		func(f *fixture) {
			f.reviews[1]["body"] = receipt("adversary") + "Factory findings:\nFactory verdict: F1 deferred\nFactory head: " + head + "\n" + bot
		},
		func(f *fixture) {
			f.reviews[1]["body"] = receipt("adversary") + "Factory findings:\nFactory verdict: F1 withdrawn\nFactory head: " + head + "\n" + bot
		},
		func(f *fixture) { f.comments[2]["updated_at"] = at(43) },
		func(f *fixture) { f.pr["mergeStateStatus"] = "UNSTABLE" },
		func(f *fixture) { f.pr["mergeable"] = "UNKNOWN" },
		func(f *fixture) {
			f.comments[0]["body"] = strings.Replace(str(f.comments[0]["body"]), "Attempt 1", "Attempt 4", 1)
		},
		func(f *fixture) { f.ledger[key]["review_runs"] = row{} },
	} {
		f := reviewed(t)
		change(f)
		if err := f.makeIssue().plan(false); err != nil {
			t.Fatal(err)
		}
		if f.called("--add-label " + ready) {
			t.Fatal("unproved ready", f.ledger, f.reviews)
		}
	}
	for _, part := range []string{"pr list", "/pulls/7/reviews", "/pulls/7/comments", "/issues/1/comments"} {
		f := reviewed(t)
		f.fail = part
		if err := f.makeIssue().plan(false); err == nil || f.called("--add-label "+ready) {
			t.Fatal(part, err)
		}
	}
}
func TestReviewIdentityAndRepair(t *testing.T) {
	f := reviewed(t)
	f.pr["mergeable"] = "CONFLICTING"
	i := f.plan(repairRequired)
	if field(i.entry["repair"], "H") != head {
		t.Fatal(i.entry)
	}
	f.pr["mergeable"] = "MERGEABLE"
	f.plan(repairRequired)
	repair := row{"H": old, "pr": prNum}
	if !i.repaired(post(author, 1, "Factory repair: H="+old+" B="+head+" N="+head+"\nTests passed: go test\n"+bot), repair) {
		t.Fatal("repair receipt ignored")
	}
	f.pr["isCrossRepository"] = true
	if f.makeIssue().lookup() == nil {
		t.Fatal("cross-repository PR")
	}
	f.pr["headRefName"] = "different"
	if f.makeIssue().lookup() == nil {
		t.Fatal("wrong branch")
	}
}
func TestVerdictProof(t *testing.T) {
	f := reviewed(t)
	f.reviews[1] = reviewRow("adversary", 8, "Factory findings:\nFactory verdict: F1 fixed\nFactory head: "+head)
	if f.makeIssue().plan(false) == nil {
		t.Fatal("missing proof accepted")
	}
	f.ledger[key]["spawn_head"] = old
	f.plan(none)
	if !f.called("/compare/"+old+"..."+head) || !f.called("--add-label "+ready) {
		t.Fatal(f.calls)
	}
	f.github = func(args []string) (any, bool) {
		if strings.Contains(strings.Join(args, " "), "/compare/") {
			return row{"status": "behind"}, true
		}
		return nil, false
	}
	if f.makeIssue().plan(false) == nil || f.ledger[key]["head_rewrite"] != true || !f.called("--add-label "+escalated) {
		t.Fatal(f.ledger, f.calls)
	}
}
func TestFindingsNeverCombined(t *testing.T) {
	f := reviewed(t)
	f.inline = []row{post(author, 322, "root"), post(author, 323, "reply")}
	f.inline[1]["in_reply_to_id"] = 322
	i := f.plan(toRecheck)
	if !slices.Equal(i.threads, []string{"322"}) {
		t.Fatal(i.threads)
	}
	f.reviews = append(f.reviews, reviewRow("adversary", 9, "Factory findings:\nFactory verdict: 322 withdrawn\nFactory head: "+head+"\nevidence"))
	i = f.plan(toRecheck)
	if !slices.Equal(i.threads, []string{"F1"}) {
		t.Fatal(i.threads)
	}
	f.inline = []row{post(author, 0, "missing id")}
	if f.makeIssue().plan(false) == nil {
		t.Fatal("bad inline ID")
	}
}
func TestRepeatedPrerequisite(t *testing.T) {
	f := reviewed(t)
	f.labels(working+"adversary", reviewLabel)
	i := f.makeIssue()
	i.phase = "adversary" + inFlight
	i.comments = f.comments
	blockers := map[string]string{"S1": "requires operator"}
	for range 2 {
		if err := i.blocker("adversary", blockers); err != nil || i.action != "empty-adversary->respawn" {
			t.Fatal(err, i.action)
		}
	}
	i.entry["adversary_attempt"] = 2
	if err := i.blocker("adversary", blockers); err != nil || i.action != "blocked" || i.entry["phase"] != "escalated" {
		t.Fatal(err, i.entry)
	}
	if !f.called("--add-label "+escalated) || !f.called("--remove-label "+working+"adversary") {
		t.Fatal(f.calls)
	}
	i.enqueue()
	if !slices.Equal(f.lines, []string{key + " adversary blocked"}) || len(f.work) != 0 {
		t.Fatal(f.lines, f.work)
	}
	data, err := os.ReadFile(filepath.Clean(f.cfg.Progress))
	if err != nil {
		t.Fatal(err)
	}
	lines := strings.Split(strings.TrimSpace(string(data)), "\n")
	var event row
	if err := json.Unmarshal([]byte(lines[len(lines)-1]), &event); err != nil || event["kind"] != "escalated" || event["worker"] != "none" {
		t.Fatal(err, event)
	}
	f.labels(escalated, reviewLabel)
	f.comments = append(f.comments, post(author, 13, "rerun adversary: now"))
	f.events = []row{labeled(author, 14, escalated)}
	f.plan(none)
	f.events[0]["created_at"] = at(12)
	f.plan("rerun-adversary")
}
func TestUnansweredBlockerOverridesFix(t *testing.T) {
	f := reviewed(t)
	f.reviews[1] = reviewRow("adversary", 8, "Factory findings:\nFactory blocker: F1 missing secret\nFactory verdict: F1 fixed\nFactory head: "+head)
	f.ledger[key]["spawn_head"] = old
	i := f.plan(none)
	if i.pr.current.success() || !slices.Equal(i.pr.unresolved, []string{"F1"}) || f.called("--add-label "+ready) {
		t.Fatal(i.pr)
	}
}
func mergeFixture(t *testing.T) (*fixture, row) {
	t.Helper()
	f := reviewed(t)
	f.ledger[key]["ready_head"] = head
	f.labels(ready, reviewLabel)
	f.comments = append(f.comments, post(author, 13, "accept"))
	i := f.plan(mergeAction)
	return f, i.workItem()
}
func TestMergeAndRecovery(t *testing.T) {
	f, job := mergeFixture(t)
	f.fail = "issue close"
	if err := f.merge(job); err == nil || obj(f.ledger[key]["landing"])["submitted"] != true {
		t.Fatal(err, f.ledger)
	}
	if !f.called("pr merge --rebase --match-head-commit "+head) || f.called("--add-label "+done) {
		t.Fatal(f.calls)
	}
	f.calls, f.fail = nil, ""
	f.recoverLanding(key)
	if err := f.merge(f.work[len(f.work)-1]); err != nil {
		t.Fatal(err, f.calls)
	}
	if f.called("pr merge") || !f.called("--add-label "+done) || !f.called("--remove-label "+ready) || f.ledger[key]["merge_sha"] != old || f.ledger[key]["landing"] != nil {
		t.Fatal(f.calls, f.ledger)
	}
}
func TestMergeFailureHolds(t *testing.T) {
	for _, change := range []func(*fixture){
		func(f *fixture) { f.member = "pending" },
		func(f *fixture) { f.labels(working+"review", ready) },
		func(f *fixture) { f.labels(reviewLabel) },
		func(f *fixture) { f.pr["headRefOid"] = old },
		func(f *fixture) { f.pr["mergeStateStatus"] = "DIRTY" },
		func(f *fixture) { f.pr["mergeable"] = "BLOCKED" },
		func(f *fixture) { f.ledger[key]["ready_head"] = old },
		func(f *fixture) { f.inline = []row{post(author, 42, "inline")} },
		func(f *fixture) { f.fail = "pr checks" },
		func(f *fixture) { f.fail = "pr view" },
		func(f *fixture) { f.fail = "repo view" },
		func(f *fixture) { f.comments = append(f.comments, post(author, 13, "later\n"+bot)) },
	} {
		f, job := mergeFixture(t)
		change(f)
		if f.merge(job) == nil || f.called("pr merge") || f.called("issue close") {
			t.Fatal(f.calls)
		}
	}
}
func TestRefusalRequiresFreshGate(t *testing.T) {
	f, job := mergeFixture(t)
	f.fail = "pr merge"
	if f.merge(job) == nil || !f.called("issue comment") || f.ledger[key]["landing"] == nil {
		t.Fatal(f.calls)
	}
	f.fail = ""
	f.calls = nil
	if f.merge(job) == nil || f.called("pr merge") || f.ledger[key]["landing"] != nil {
		t.Fatal(f.calls)
	}
}
func TestMandatoryCheck(t *testing.T) {
	f := reviewed(t)
	f.cfg.CIRepositories = map[string]string{repo: strings.Repeat("a", 64)}
	i := f.makeIssue()
	if err := i.lookup(); err != nil {
		t.Fatal(err)
	}
	if i.checks() == nil {
		t.Fatal("missing check passed")
	}
	i.comments = f.comments
	i.action = toReview
	f.fail = "/actions/runs"
	if err := i.qualify(); err != nil || i.action != none || i.display == "" {
		t.Fatal("missing CI passed")
	}
	i.gh = func(...string) ([]byte, error) { return []byte("no checks reported"), fmt.Errorf("nonzero") }
	if i.checks() == nil {
		t.Fatal("missing mandatory check")
	}
	delete(f.cfg.CIRepositories, repo)
	if err := i.checks(); err != nil {
		t.Fatal(err)
	}
	i.gh = func(...string) ([]byte, error) { return json.Marshal([]row{{"bucket": "fail", "name": "test"}}) }
	if i.checks() == nil {
		t.Fatal("failed check")
	}
	i.gh = func(...string) ([]byte, error) {
		return json.Marshal([]row{{"bucket": "pass", "state": "SUCCESS", "name": "quality / factory-quality"}})
	}
	if err := i.checks(); err != nil {
		t.Fatal(err)
	}
}
func TestActiveOperatorRerunConflict(t *testing.T) {
	f, _ := mergeFixture(t)
	f.labels(ready, "factory:approve-merge")
	f.events = []row{labeled(author, 14, "factory:approve-merge")}
	f.comments = append(f.comments, post(author, 15, "rerun spec"))
	f.plan(mergeAction)
	if !slices.Contains(f.lines, key+" await-merge rerun-conflict spec") || f.called("issue comment") {
		t.Fatal(f.lines)
	}
	if !timeOf(at(2)).Before(timeOf(at(3))) || !validOID(old) || validOID(strconv.Itoa(1234)) || timeOf(now()).After(time.Now()) {
		t.Fatal("evidence validation")
	}
}
