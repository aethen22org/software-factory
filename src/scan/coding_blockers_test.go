package scan

import (
	"slices"
	"strings"
	"testing"
)

const codingBlock = "Factory findings:\nFactory blocker: QUALITY trusted scanner missing"

func codingBlockFixture(t *testing.T) *fixture {
	t.Helper()
	f := scopeFixture(t, "coding", codingBlock)
	f.labels(working + "coding")
	f.cfg.CIRepositories = map[string]string{repo: strings.Repeat("b", 64)}
	f.ledger[key]["review_runs"] = row{"coding": row{"started": at(7)}}
	return f
}
func TestCodingOperatorBlock(t *testing.T) {
	f := codingBlockFixture(t)
	i := f.plan("blocked")
	if i.entry["phase"] != "escalated" || len(f.work) != 0 || !slices.Equal(stringList(i.entry["blocker_ids"]), []string{"QUALITY"}) || !f.called("--remove-label factory:working-coding") {
		t.Fatal(i.entry, f.calls)
	}
	f.labels(escalated)
	f.events = []row{labeled(author, 9, escalated)}
	f.plan(none)
	f.comments = []row{post(author, 10, "rerun coding: installed scanner")}
	f.plan("rerun-coding")
	ids := map[string]bool{}
	if _, err := inventory(f.reviews, ids); err != nil || len(ids) != 0 {
		t.Fatal(ids, err)
	}
}

func TestLateCodingBlockerAndRetry(t *testing.T) {
	f := codingBlockFixture(t)
	reports := f.reviews
	f.reviews = []row{}
	job := f.plan("empty-coding->respawn").workItem()
	f.reviews = reports
	if _, err := f.revalidate(job); err == nil {
		t.Fatal("late coding blocker ignored")
	}
	for _, change := range []func(row){
		func(r row) { r["user"] = row{"login": "someone"} },
		func(r row) { r["commit_id"] = old },
		func(r row) { r["submitted_at"] = at(1) },
		func(r row) { r["body"] = strings.Replace(str(r["body"]), "Attempt 1", "Attempt 4", 1) },
		func(r row) { r["body"] = receipt("coding") + "Factory findings:\n" + bot },
	} {
		f = codingBlockFixture(t)
		change(f.reviews[0])
		f.plan("empty-coding->respawn")
	}
	f = codingBlockFixture(t)
	f.fail = "/reviews"
	if f.makeIssue().plan(false) == nil {
		t.Fatal("unreadable reports should prevent dispatch")
	}
}

func TestCodingBlockedLocalTools(t *testing.T) {
	f := codingBlockFixture(t)
	f.cfg.CIRepositories = nil
	f.cfg.Raw["quality"] = row{}
	f.comments = []row{post(author, 8, "Factory quality: blocked N="+head+"\nFactory head: "+head+"\nLanguages: terraform\nCoverage: terraform=exempt\nTools: semgrep=blocked,tflint=blocked,trivy=blocked\nExceptions: 0\nCommand: quality-gate\n"+bot)}
	entry := f.plan("blocked").entry
	if !slices.Equal(stringList(entry["blocker_ids"]), []string{"semgrep", "tflint", "trivy"}) || f.called("/reviews") {
		t.Fatal(entry, f.calls)
	}
}
