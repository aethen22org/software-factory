package scan

import (
	"strings"
	"testing"
)

func TestPublicIssueRequiresKickoff(t *testing.T) {
	f := setup(t)
	f.item["user"] = row{"login": "outside"}
	f.item["comments"] = 0
	f.scanRepo(repo)
	if f.called("/comments") || f.called("issue edit") || len(f.lines)+len(f.work)+len(f.ledger) != 0 {
		t.Fatal(f.calls, f.lines)
	}
	f.item["comments"] = 2
	f.comments = []row{post("outside", 2, "start"), post("outside", 3, "rerun coding: unrelated")}
	f.scanRepo(repo)
	if f.called("issue edit") || len(f.lines)+len(f.work)+len(f.ledger) != 0 {
		t.Fatal(f.calls, f.lines)
	}
	f.comments = append(f.comments, post(author, 4, "start"), post("outside", 5, "abort"))
	i := f.plan("kickoff->triage")
	if !f.called("--add-label "+queued) || i.operatorMeta["actor"] != author || i.guidance() != "start" {
		t.Fatal(f.calls, i.operatorMeta)
	}
	f.labels(queued)
	if _, err := f.revalidate(f.work[0]); err != nil {
		t.Fatal(err)
	}
	f.comments = f.comments[:2]
	if _, err := f.revalidate(f.work[0]); err == nil {
		t.Fatal("kickoff removed before dispatch")
	}
	f.labels(waiting)
	f.comments = append(f.comments, post(author, 6, "start"))
	f.plan("kickoff->triage")
	f.ledger[key] = row{"stage": "triage"}
	f.labels(awaiting)
	f.comments = []row{post(author, 7, "approve"), post("outside", 8, "fake\n"+bot)}
	f.plan(toSpec)
}

func TestOnlyTrustedReviewEvidence(t *testing.T) {
	f, job := mergeFixture(t)
	f.comments = append(f.comments, post("outside", 14, "later\n"+bot), post("outside", 15, "abort"))
	reply := post(author, 18, "thanks for the suggestion")
	reply["in_reply_to_id"] = 16
	f.inline = []row{post("outside", 16, "inline"), reply}
	bogus := reviewRow("review", 17, "Factory findings: F2 sample.go:2")
	bogus["user"] = row{"login": "outside"}
	f.reviews = append(f.reviews, bogus)
	if err := Reviewed(f.cfg, repo, prNum, head, f.gh); err != nil {
		t.Fatal(err)
	}
	if err := f.merge(job); err != nil || !f.called("pr merge") {
		t.Fatal(err, f.calls)
	}
	f = reviewed(t)
	f.inline = []row{post("operator", 12, "trusted finding"), post("outside", 20, "inline")}
	if i := f.plan(toRecheck); len(i.threads) != 1 || i.threads[0] != "12" {
		t.Fatal(i.threads)
	}
	if Reviewed(f.cfg, repo, prNum, head, f.gh) == nil {
		t.Fatal("trusted finding was ignored in cleanup")
	}
}

func TestIgnoreSameNamedForkBranch(t *testing.T) {
	f := reviewed(t)
	f.github = func(args []string) (any, bool) {
		if !strings.HasPrefix(strings.Join(args, " "), "pr list ") {
			return nil, false
		}
		fork := row{"number": prNum + 1, "headRefName": f.pr["headRefName"], "isCrossRepository": true}
		return []row{fork, f.pr}, true
	}
	i := f.plan(none)
	if i.pr.num != prNum || !f.called("--add-label "+ready) {
		t.Fatal(f.calls)
	}
}
