package scan

import (
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
)

func TestScannerCompletesVerifiedIssueOnce(t *testing.T) {
	for _, tt := range []struct {
		stage, body, phase string
		want               []string
	}{
		{"triage", triageBody, awaitTriage, []string{"complexity-medium", "enhancement", awaiting, "priority"}},
		{"spec", spec, awaitSpec, []string{"bugfix", "complexity-low", specApproval, "priority"}},
	} {
		t.Run(tt.stage, func(t *testing.T) {
			f := approvalRun(t, tt.stage, true)
			f.cfg.Raw["owners"] = row{"personal": "org"}
			f.labels(working+tt.stage, "priority", "bugfix", "complexity-low")
			f.comments = append(f.comments, post(author, 4, tt.body))
			entry := f.ledger[key]
			entry["worker"] = "strata"
			if tt.stage == "spec" {
				entry["spec_local"], entry["worktree"] = true, f.cfg.Root
				put(t, filepath.Join(f.cfg.Root, "docs", "specs", "issue-1.md"), payload)
			}
			i := f.plan("collect-" + tt.stage)
			if !slices.Equal(i.labels, tt.want) || entry["phase"] != tt.phase || entry["lock"] != nil {
				t.Fatal(i.labels, entry)
			}
			// A stale GitHub response still shows the old working label.
			f.plan("collect-" + tt.stage)
			f.labels(i.labels...)
			f.calls = nil
			for range 2 {
				if err := f.tick(); err != nil || len(f.work) != 0 || f.called("issue edit") || f.errs != 0 {
					t.Fatal(err, f.lines, f.calls)
				}
			}
			data, err := os.ReadFile(filepath.Clean(f.cfg.Progress))
			log := string(data)
			if err != nil || strings.Count(log, `"kind":"stage"`) != 1 || strings.Count(log, `"kind":"worker-summary"`) != 1 ||
				!strings.Contains(log, `"status":"ok"`) || !strings.Contains(log, `"attempt":6`) || entry["revise_consumed"] != true {
				t.Fatal(err, log, entry)
			}
		})
	}
}

func TestCompletionRejectsChangedSpec(t *testing.T) {
	f := approvalRun(t, "spec", true)
	f.labels(working + "spec")
	entry := f.ledger[key]
	entry["spec_local"], entry["worktree"] = true, f.cfg.Root
	put(t, filepath.Join(f.cfg.Root, "docs", "specs", "issue-1.md"), payload+" extra")
	f.comments = append(f.comments, post(author, 4, spec))
	f.plan("blocked")
	if f.called("--add-label "+specApproval) || entry["spec_comment"] != nil {
		t.Fatal(f.calls, entry)
	}
}

func TestCompletionRetainsLockOnLabelError(t *testing.T) {
	for stage, body := range map[string]string{"triage": triageBody, "spec": spec} {
		for _, fail := range []string{"--add-label", "--remove-label"} {
			f := approvalRun(t, stage, true)
			f.labels(working + stage)
			f.comments = append(f.comments, post(author, 4, body))
			f.fail = fail
			i := f.makeIssue()
			if i.plan(false) == nil || i.entry["lock"] != working+stage || i.action != none {
				t.Fatal(i.entry, f.calls)
			}
			f.labels(i.labels...)
			f.fail = ""
			f.plan("collect-" + stage)
			if f.ledger[key]["lock"] != nil {
				t.Fatal(f.calls)
			}
		}
	}
}

func TestTriageRejectsUnsafeClassification(t *testing.T) {
	for field, replacement := range map[string]string{"enhancement": approved, "medium": "low,factory:approve-spec"} {
		f := approvalRun(t, "triage", true)
		f.labels(working + "triage")
		body := strings.Replace(triageBody, field, replacement, 1)
		if verifyTriage("1", strings.NewReader(body)) == nil {
			t.Fatal("unsafe label passed verification")
		}
		f.comments = append(f.comments, post(author, 4, body))
		f.plan("blocked")
		if f.called("--add-label "+awaiting) || f.called(replacement) {
			t.Fatal(f.calls)
		}
	}
}
