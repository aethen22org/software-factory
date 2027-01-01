package scan

import (
	"encoding/base64"
	"strings"
	"testing"

	"software-factory/workflow"
)

func TestNewRepositoryBindingUsesTrustedTemplate(t *testing.T) {
	f := deliveryFixture(t)
	f.labels(working + "coding")
	f.cfg.Raw["new_repo_ci_release"] = head
	entry := f.ledger[key]
	entry["stage"], entry["run_started_at"] = "coding", at(1)
	f.comments = f.comments[:3]
	i := f.plan("collect-coding")
	if i.context(i.workItem(), worker{}, "coding")["ci_release"] != head || i.deliveryRepo() != destination {
		t.Fatal(i.target)
	}
	pin, err := workflow.Pin(i.deliveryConfig(), destination)
	rendered, _ := workflow.Render(head, "main", false)
	content := workflow.Content{Type: "file", Path: workflow.Path, Encoding: "base64", Content: base64.StdEncoding.EncodeToString(rendered)}
	if err != nil || workflow.Verify(content, pin) != nil || len(i.cfg.CIRepositories) != 0 {
		t.Fatal(err, pin)
	}
	content.Content = base64.StdEncoding.EncodeToString(append(rendered, ' '))
	if workflow.Verify(content, pin) == nil {
		t.Fatal("accepted a modified workflow")
	}
}

func TestAutoEnrollmentOnMain(t *testing.T) {
	f := setup(t)
	f.cfg.Raw["new_repo_ci_release"] = head
	caller, _ := workflow.Render(head, "main", false)
	f.github = func(args []string) (any, bool) {
		if len(args) != 2 || args[1] != "repos/"+repo+"/contents/"+workflow.Path+"?ref=main" {
			t.Fatal(args)
		}
		return workflow.Content{Type: "file", Path: workflow.Path, Encoding: "base64", Content: base64.StdEncoding.EncodeToString(caller)}, true
	}
	i := f.makeIssue()
	if !i.enrolled() {
		t.Fatal("expected approved caller")
	}
	if !i.enrolled() || len(f.calls) != 1 {
		t.Fatal(f.calls)
	}
	if _, err := workflow.Pin(i.deliveryConfig(), repo); err != nil {
		t.Fatal(err)
	}
	caller = append(caller, ' ')
	if f.makeIssue().enrolled() {
		t.Fatal("drift enrolled")
	}
	f.fail = "/contents/"
	if f.makeIssue().enrolled() {
		t.Fatal("unreadable workflow enrolled")
	}
	f.cfg.CIRepositories = map[string]string{repo: strings.Repeat("b", 64)}
	if pin, err := workflow.Pin(f.makeIssue().deliveryConfig(), repo); err != nil || pin != strings.Repeat("b", 64) {
		t.Fatal(pin, err)
	}
}

func TestExistingDeliveryRetainsApprovedPin(t *testing.T) {
	f := deliveryFixture(t)
	f.cfg.Raw["new_repo_ci_release"] = head
	f.cfg.CIRepositories = map[string]string{destination: workflow.GeneratedPin(old)}
	i := f.makeIssue()
	i.target = destination
	ctx := i.context(row{}, worker{}, "review")
	if ctx["pr_repo"] != destination || ctx["ci_quality"] != true || ctx["ci_release"] != nil {
		t.Fatal(ctx)
	}
	i.cfg.Installed = true
	i.cfg.Raw["repository_packages"] = row{destination: row{"example-tool-for-test": row{}}}
	i.action = toReview
	if i.prepareHandoff() == nil || i.checkWorkerTools("coding") == nil || i.checkWorkerTools("triage") != nil {
		t.Fatal("repository prerequisites not checked for delivery handoff")
	}
}
