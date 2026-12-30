package scan

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func changedPR(t *testing.T) *fixture {
	t.Helper()
	f := reviewed(t)
	f.comments[0]["body"] = strings.ReplaceAll(str(f.comments[0]["body"]), head, old)
	f.comments[1]["body"] = strings.ReplaceAll(str(f.comments[1]["body"]), head, old)
	f.reviews[0]["body"] = strings.ReplaceAll(str(f.reviews[0]["body"]), head, old)
	f.reviews[0]["commit_id"] = old
	f.reviews[1] = reviewRow("adversary", 8, "Factory findings:\nFactory verdict: F1 fixed\nFactory head: "+head)
	entry := f.ledger[key]
	entry["spawn_head"] = old
	for _, stage := range []string{"review", "adversary"} {
		run := obj(obj(entry["review_runs"])[stage])
		run["pr"], run["head"] = prNum, old
	}
	return f
}

func TestChangedHeadRequiresFreshCodingAndReview(t *testing.T) {
	f := changedPR(t)
	f.install("coding")
	f.plan(refreshCoding)
	job := f.work[0]
	if f.called("--add-label "+ready) || !handoff(str(job["action"])) || job["head"] != head {
		t.Fatal(job, f.calls)
	}
	f.comments[2]["updated_at"] = at(12)
	if f.launch(job) == nil {
		t.Fatal("edited receipt launched a worker")
	}
	f.comments[2]["updated_at"] = at(10)
	f.spawn = func(w worker) (int, error) {
		data, err := os.ReadFile(filepath.Clean(w.prompt))
		if err != nil || !strings.Contains(string(data), "\"verify_head\":\""+head+"\"") {
			t.Fatal(err, string(data))
		}
		return 42, nil
	}
	if err := f.launch(job); err != nil {
		t.Fatal(err, f.calls)
	}
	e := f.ledger[key]
	if e["verify_head"] != head || e["ready_head"] != nil || attempt(e, "coding") != 2 || len(obj(e["review_runs"])) != 1 {
		t.Fatal(e)
	}
	f.cfg.CIRepositories = map[string]string{repo: strings.Repeat("a", 64)}
	obj(obj(e["review_runs"])["coding"])["started"] = at(12)
	f.plan(none)
	f.comments = append(f.comments, post(author, 14, strings.Replace(receipt("coding"), "Attempt 1", "Attempt 2", 1)+"Tests passed\n"+bot))
	i := f.makeIssue()
	i.comments = f.comments
	if err := i.lookup(); err != nil || i.nextReview() != toReview || i.quality("coding") != nil {
		t.Fatal(err, i.nextReview(), i.quality("coding"))
	}
	f.cfg.CIRepositories = nil
	f.plan(toReview)
	if f.called("--add-label " + ready) {
		t.Fatal("skipped re-review")
	}
	f.labels(working+"coding", reviewLabel)
	f.plan("orphan-coding->respawn")
	f.pr["headRefOid"] = old
	if _, err := f.revalidate(f.work[len(f.work)-1]); err == nil {
		t.Fatal("verification retry followed a changed head")
	}
}
func TestChangedReceiptGuards(t *testing.T) {
	for _, mutate := range []func(*fixture){
		func(f *fixture) { f.comments[2]["user"] = row{"login": "untrusted"} },
		func(f *fixture) { f.comments[2]["created_at"], f.comments[2]["updated_at"] = at(5), at(5) },
		func(f *fixture) {
			f.comments[2]["body"] = strings.Replace(str(f.comments[2]["body"]), "Attempt 1", "Attempt 2", 1)
		},
		func(f *fixture) { f.inline = []row{post(author, 102, "inline")} },
		func(f *fixture) { obj(obj(f.ledger[key]["review_runs"])["adversary"])["pr"] = 8 },
	} {
		f := changedPR(t)
		mutate(f)
		f.plan(none)
		if f.called("--add-label " + ready) {
			t.Fatal("advanced without proof")
		}
	}
}
func TestScopedRepairRequiresNewEvidence(t *testing.T) {
	for _, stage := range []string{"coding", "adversary"} {
		f := reviewed(t)
		f.pr["mergeable"] = "CONFLICTING"
		f.plan(repairRequired)
		f.comments = append(f.comments, post(author, 11, "rerun "+stage+": unrelated work"))
		f.plan(repairRequired)
		f.members["other"] = false
		f.comments = append(f.comments, post("other", 12, "rerun "+stage+": repair conflicts"))
		f.plan(repairRequired)
		f.comments = append(f.comments, post(author, 13, "rerun "+stage+": repair conflicts"))
		f.labels(reviewLabel, "factory:approve-merge")
		f.plan(repairRequired)
		f.labels(reviewLabel)
		i := f.plan("rerun-" + stage)
		job := i.workItem()
		if _, err := f.revalidate(job); err != nil {
			t.Fatal(err, f.calls)
		}
		i.record(job, worker{skills: []string{"software-factory", "factory-" + stage}}, "codex", 2, 4, at(14), head)
		f.pr["mergeable"], f.pr["headRefOid"] = "MERGEABLE", old
		f.plan(repairRequired)
		f.comments = append(f.comments, post(author, 15, "Factory repair: H="+head+" B="+head+" N="+old+"\nTests passed: go test\n"+bot))
		i = f.plan(refreshCoding)
		if f.called("/compare/") || f.called("--add-label "+ready) {
			t.Fatal("repair treated as normal push or approval")
		}
		job = i.workItem()
		if _, err := f.revalidate(job); err != nil {
			t.Fatal(err)
		}
		ctx := i.context(job, worker{}, "coding")
		if ctx["repair"] != nil || ctx["verify_head"] != old {
			t.Fatal(ctx)
		}
		i.record(job, worker{skills: []string{"software-factory", "factory-coding"}}, "codex", attempt(i.entry, "coding")+1, 8, at(16), "")
		if i.entry["repair"] != nil || i.entry["verify_head"] != old {
			t.Fatal(i.entry)
		}
		f.plan(none)
	}
}
