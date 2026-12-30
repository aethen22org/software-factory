package scan

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestMergedProofRequiresOneFreshVerdict(t *testing.T) {
	f := reviewed(t)
	check := func(want bool) {
		t.Helper()
		err := Reviewed(f.cfg, repo, prNum, head, f.gh)
		if (err == nil) != want || f.called("issue edit") {
			t.Fatalf("expected %v, got %v", want, err)
		}
	}
	check(true)
	f.inline = []row{post(author, 2, "inline")}
	check(false)
	r := reviewRow("adversary", 11, "Factory findings:\nFactory verdict: F1 withdrawn\nFactory verdict: 2 fixed\nFactory head: "+head+"\nVerified from source.")
	f.reviews = append(f.reviews, r)
	check(true)
	f.inline[0]["updated_at"] = at(13)
	check(false)
	f.inline[0]["updated_at"] = at(3)
	r["user"] = row{"login": "other"}
	check(false)
	r["user"] = row{"login": author}
	f.reviews = append(f.reviews, r)
	check(false)
	f.reviews = []row{}
	f.inline = []row{}
	check(true)
	f.inline = []row{post(author, 1, "reply")}
	f.inline[0]["in_reply_to_id"] = 7
	check(false)
	f.inline = []row{post(author, 2, "missing time")}
	delete(f.inline[0], "created_at")
	check(false)
	f.inline = []row{{"body": 1}}
	check(false)
	f.fail = "/comments"
	check(false)
	f.fail = "/reviews"
	check(false)
	if Reviewed(f.cfg, "../other", 1, head, f.gh) == nil {
		t.Fatal("invalid review target")
	}
}
func TestSpecRevisionCannotReplay(t *testing.T) {
	f := setup(t, specApproval)
	f.comments = []row{post(author, 2, "revise spec: update tests")}
	f.plan("revise-spec")
	entry := f.ledger[key]
	entry["stage"], entry["spec_attempt"], entry["run_started_at"] = "spec", 1, at(3)
	f.comments = append(f.comments, post(author, 4, spec))
	f.plan(none)
	if entry["revise_consumed"] != true || entry["scope"] != nil || entry["revise_notes"] != nil {
		t.Fatal(entry)
	}
	f.plan(none)
	f.comments = append(f.comments, post(author, 7, "revise: improve"))
	i := f.plan("revise-spec")
	if i.revisionDelivered("spec") {
		t.Fatal("old run cannot satisfy a new revision")
	}
}
func TestOnlySuccessfulRerunClearsEscalation(t *testing.T) {
	f := reviewed(t)
	f.labels(escalated, reviewLabel)
	entry := f.ledger[key]
	entry["blocker_escalation"] = 1
	entry["rerun_attempt"], entry["rerun_stage"], entry["rerun_signal_id"] = 1, "adversary", 6
	f.comments = []row{post(author, 6, "rerun adversary")}
	f.events = []row{labeled(author, 5, escalated)}
	f.fail = "/reviews"
	if err := f.makeIssue().plan(false); err == nil || f.called("--remove-label "+escalated) {
		t.Fatal("unreadable proof cleared marker")
	}
	f.fail = ""
	f.plan(none)
	if !f.called("--remove-label "+escalated) || entry["blocker_escalation"] != nil || entry["phase"] != "review" {
		t.Fatal(entry, f.calls)
	}
}
func TestCredentialScopeAndFailedMembership(t *testing.T) {
	f := setup(t)
	t.Setenv("GH_PROJECTS_TOKEN", "")
	if _, err := Project(f.cfg, "", row{}); err == nil {
		t.Fatal("missing projects token")
	}
	f.fail = "/memberships/"
	if f.operator(author) {
		t.Fatal("membership API error")
	}
	f.fail = ""
	clear(f.members)
	if !f.operator(author) {
		t.Fatal("fresh probe failed")
	}
}
func TestCollectDeadCodingFromCIReceipt(t *testing.T) {
	f := reviewed(t)
	f.labels(working + "coding")
	f.cfg.CIRepositories = map[string]string{repo: strings.Repeat("a", 64)}
	e := f.ledger[key]
	e["stage"], e["run_started_at"] = "coding", at(1)
	f.comments = f.comments[:1]
	f.plan("collect-coding")
	if !f.called("--add-label "+reviewLabel) || !f.called("--remove-label "+working+"coding") {
		t.Fatal(f.calls)
	}
	if err := f.makeIssue().finish("coding", true); err != nil {
		t.Fatal(err)
	}
}
func TestCodingRetryFollowsReceiptAndCurrentHead(t *testing.T) {
	f := reviewed(t)
	f.labels(working + "coding")
	f.cfg.CIRepositories = map[string]string{repo: strings.Repeat("a", 64)}
	e := f.ledger[key]
	e["stage"], e["run_started_at"] = "coding", at(1)
	receipt := f.comments[:1]
	f.comments = []row{}
	f.plan("orphan-coding->respawn")
	job := f.work[0]
	if _, err := f.revalidate(job); err != nil {
		t.Fatal("dead worker left a PR without a receipt and should be retried", err)
	}
	f.pr["headRefOid"] = old
	if _, err := f.revalidate(job); err == nil {
		t.Fatal("stale PR head accepted")
	}
	f.pr["headRefOid"] = head
	f.comments = receipt
	if _, err := f.revalidate(job); err == nil {
		t.Fatal("late receipt ignored")
	}
}
func TestRunWithEmptyOwnersIsOffline(t *testing.T) {
	f := setup(t)
	t.Setenv("FACTORY_STAGE_WORKER", "")
	t.Setenv("GITHUB_ACTIONS", "")
	if err := Run(f.cfg, nil); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(f.pendingPath()); err != nil {
		t.Fatal(err)
	}
	f.cfg.Raw["owners"] = row{}
	f.cfg.Raw["handoff_lock_wait_seconds"] = 0
	if Run(f.cfg, []string{"--launch-pending", key, toReview}) == nil {
		t.Fatal("missing work accepted")
	}
	if _, err := os.Stat(filepath.Clean(f.cfg.Progress)); err != nil {
		t.Fatal(err)
	}
	if _, _, err := f.skills("bad"); err == nil {
		t.Fatal("invalid skill")
	}
	if _, err := draft("", "oops"); err == nil {
		t.Fatal("invalid draft")
	}
	if handoffWait("NaN") != 10*time.Second {
		t.Fatal("unbounded invalid wait")
	}
}
func TestClockAndGrantReevaluation(t *testing.T) {
	f := setup(t, working+"coding", approved)
	f.ledger[key] = row{"pid": 321, "stage": "coding", "run_started_at": at(1)}
	f.install("coding")
	f.plan("orphan-coding->respawn")
	f.events = []row{labeled(author, 3, approved)}
	f.comments = []row{post(author, 4, "posted\n"+bot)}
	if err := f.launch(f.work[0]); err == nil {
		t.Fatal("retry accepted a forged approval")
	}
	f = setup(t, awaiting)
	f.comments = []row{post(author, 2, "revise: investigate")}
	f.plan("revise-triage")
	job := f.work[0]
	job["approved_scope"] = "injected"
	if _, err := f.revalidate(job); err == nil {
		t.Fatal("unverified scope")
	}
}
