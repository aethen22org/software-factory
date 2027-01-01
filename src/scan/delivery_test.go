package scan

import (
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

const destination = "org/product"

func deliveryFixture(t *testing.T) *fixture {
	t.Helper()
	f := reviewed(t)
	f.cfg.Raw["owners"] = row{"org": "org"}
	f.ledger[key]["spec_comment"] = key + "#issuecomment-14"
	f.ledger[key]["spawn_repo"] = repo
	proposalBody := "## Triage proposal\n\x60\x60\x60json\n" +
		"{\"type\":\"enhancement\",\"complexity\":\"low\",\"repo_action\":\"new_repo\",\"target_repo\":\"org/product\",\"scope\":\"create repository\",\"files_touched\":[],\"risks\":[],\"test_plan\":[\"test\"]}" + "\n\x60\x60\x60\n" + bot
	proposal := post(author, -4, proposalBody)
	proposal["id"] = 12
	s := post(author, -1, strings.Replace(spec, "active project", destination, 1))
	s["id"] = 14
	f.comments = append([]row{proposal, s}, f.comments...)
	f.events = []row{labeled(author, -2, approved)}
	f.github = func(args []string) (any, bool) {
		if strings.HasSuffix(args[len(args)-1], "/repos") {
			return []row{{"full_name": repo}, {"full_name": destination}}, true
		}
		if args[0] == "pr" && args[1] == "list" && args[3] != destination {
			return []row{}, true
		}
		return nil, false
	}
	return f
}

func TestDeliveryCodingAndReview(t *testing.T) {
	f := deliveryFixture(t)
	f.labels(working + "coding")
	f.cfg.CIRepositories = map[string]string{destination: strings.Repeat("a", 64)}
	entry := f.ledger[key]
	entry["stage"], entry["run_started_at"] = "coding", at(1)
	f.comments = f.comments[:3]
	i := f.plan("collect-coding")
	if !i.enrolled() || entry[prRepo] != destination || entry["spawn_repo"] != repo || !f.called("issue edit 1 --repo "+repo+" --add-label "+reviewLabel) {
		t.Fatal(entry, f.calls)
	}
	ctx := i.context(i.workItem(), worker{}, "review")
	if ctx[prRepo] != destination || ctx["branch"] != "factory-demo-1" || ctx["ci_quality"] != true {
		t.Fatal(ctx)
	}
	f.labels(reviewLabel)
	f.fail = destination + "/actions/runs"
	f.plan(none)
	if !f.called("repos/"+destination+"/pulls/7/reviews") || !f.called(destination+"/actions/runs") || f.called("repos/"+repo+"/pulls/") {
		t.Fatal(f.calls)
	}
	if _, err := i.launchTarget("adversary"); err != nil || !f.called("repos/"+destination+"/git/ref/heads/factory-demo-1") {
		t.Fatal(f.calls, err)
	}
	if err := i.descendant(old, head); err != nil || !f.called("repos/"+destination+"/compare/") {
		t.Fatal(f.calls, err)
	}
}

func TestNewDeliveryHandoff(t *testing.T) {
	f := deliveryFixture(t)
	f.labels(specApproval)
	f.comments = append(f.comments[:2], post(author, 4, "go"))
	f.ledger[key]["stage"] = "spec"
	f.install("coding")
	i := f.plan(toCoding)
	if i.workItem()[prRepo] != destination || i.entry[prRepo] != nil {
		t.Fatal(i.workItem(), i.entry)
	}
	f.watched = []string{repo}
	if !errors.Is(i.lookup(), errNoPR) {
		t.Fatal("new repository should be allowed before first push")
	}
	f.comments[0]["updated_at"] = at(13)
	if _, err := f.revalidate(f.work[0]); err == nil || f.called("issue edit") {
		t.Fatal("amended proposal launched work")
	}
}

func TestDeliveryRoutingRefusesAmbiguousOrUnapprovedTarget(t *testing.T) {
	for name, breakBinding := range map[string]func(*fixture){
		"branch collision":             func(f *fixture) { f.watched = []string{repo, destination}; f.github = nil },
		"invalid watch":                func(f *fixture) { f.fail = "/repos" },
		"changed binding":              func(f *fixture) { f.ledger[key][prRepo] = "org/different" },
		"unknown owner":                func(f *fixture) { f.cfg.Raw["owners"] = row{"org": "elsewhere"} },
		"missing spec":                 func(f *fixture) { f.comments = f.comments[:1] },
		"edited spec":                  func(f *fixture) { f.comments[1]["updated_at"] = at(5) },
		"edited proposal":              func(f *fixture) { f.comments[0]["updated_at"] = at(1) },
		"revoked operator":             func(f *fixture) { f.member = "pending" },
		"unapproved proposal":          func(f *fixture) { f.events = []row{} },
		"unavailable events":           func(f *fixture) { f.fail = "/events" },
		"unreadable second repository": func(f *fixture) { f.fail = "pr list --repo " + destination },
		"missing bound repository":     func(f *fixture) { f.ledger[key][prRepo] = destination; f.watched = []string{repo} },
		"missing in scope":             func(f *fixture) { f.comments[1]["body"] = spec },
	} {
		t.Run(name, func(t *testing.T) {
			f := deliveryFixture(t)
			breakBinding(f)
			i := f.makeIssue()
			err := i.plan(false)
			data, readErr := os.ReadFile(filepath.Clean(f.cfg.Progress))
			var event row
			if err == nil || readErr != nil || f.called("issue edit") || decode(data, &event) != nil || event["kind"] != "quality" || event["status"] != "fail" {
				t.Fatal(err, readErr, f.calls, string(data))
			}
		})
	}
}

func TestDeliveryMergeUsesBoundTargetAndOriginalIssue(t *testing.T) {
	f := deliveryFixture(t)
	run := row{"status": "completed", "conclusion": "success"}
	ci := ciDelivery(t, run)
	run["repository"], run["head_repository"] = row{"full_name": destination}, row{"full_name": destination}
	f.cfg.CIRepositories = map[string]string{destination: ci.cfg.CIRepositories[repo]}
	routes := f.github
	f.github = func(args []string) (any, bool) {
		if args[0] == "pr" && args[1] == "checks" {
			return []row{{"name": "quality / factory-quality", "bucket": "pass", "state": "SUCCESS"}}, true
		}
		if result, ok := ci.github(args); ok {
			return result, true
		}
		return routes(args)
	}
	f.events = []row{}
	cmd := post(author, -2, "approve")
	cmd["id"] = 13
	f.comments = append(f.comments, cmd, post(author, 13, "accept"))
	f.labels(ready, reviewLabel)
	f.ledger[key]["ready_head"] = head
	i := f.plan(mergeAction)
	if err := f.merge(i.workItem()); err != nil {
		t.Fatal(err, f.calls)
	}
	for _, wanted := range []string{"repo view " + destination, "pr checks 7 --repo " + destination, "pr merge --rebase --match-head-commit " + head + " --repo " + destination, "issue close 1 --repo " + repo} {
		if !f.called(wanted) {
			t.Fatal(wanted, f.calls)
		}
	}
}
