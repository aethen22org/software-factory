package cleanup

import (
	"errors"
	"io"
	"path/filepath"
	"strings"
	"testing"

	"software-factory/config"
)

func TestReviewUsesPublishedSnapshot(t *testing.T) {
	f := localFixture(t, true)
	p := f.p
	prompt := write(t, filepath.Join(p.cfg.State, safe(key)+"-coding-2.prompt"), "Run data: {}\n")
	output := write(t, filepath.Join(p.cfg.Runs, safe(key)+"-coding-2.out"), "Resume this session with:\nSession: x\nDuration: 1m 2s\nMessages: 4 (1 user, 3 tool calls)")
	check := func(evidence map[string]Evidence) error {
		item := evidence[key]
		if !item.Worktree || !item.Clone || item.SpecBytes != 4 || len(item.Attempts) != 1 || item.Attempts[0].Duration != 62 ||
			!exists(f.wt) || !exists(f.root) || !exists(prompt) || !exists(output) {
			t.Fatalf("report must include the intact inputs: %+v", item)
		}
		return nil
	}
	must(t, p.review(dryMode, io.Discard, check))
	p.apply = true
	failure := errors.New("cannot publish")
	if !errors.Is(p.review(applyMode, io.Discard, func(data map[string]Evidence) error {
		must(t, check(data))
		return failure
	}), failure) {
		t.Fatal("missing publication error")
	}
	runGit(t, f.remote, "show-ref", "--verify", dryBranch)
	must(t, p.review(applyMode, io.Discard, func(data map[string]Evidence) error {
		must(t, check(data))
		write(t, prompt, "Run data: {}\nnew assignment")
		return nil
	}))
	if !exists(f.wt) || !exists(prompt) || !exists(output) || !exists(f.root) {
		t.Fatal("changed files were deleted")
	}
	runGit(t, f.remote, "show-ref", "--verify", dryBranch)
	must(t, p.review(applyMode, io.Discard, check))
	if exists(f.wt) || exists(f.root) || exists(prompt) || exists(output) || contents(t, p.cfg.Ledger) != "{}\n" {
		t.Fatal(p.lines)
	}
}

func TestReviewRetainsUnfinishedIssue(t *testing.T) {
	p := planForTest(t)
	p.apply = true
	p.gh = func(...string) ([]byte, error) { return []byte(`{"number":7,"state":"OPEN","labels":[]}`), nil }
	prompt := write(t, filepath.Join(p.cfg.State, safe(key)+"-triage-1.prompt"), "Run data: {}")
	output := write(t, filepath.Join(p.cfg.Runs, safe(key)+"-triage-1.out"), "partial")
	for _, locked := range []bool{false, true} {
		must(t, config.WriteJSON(p.cfg.Ledger, row{key: row{"pid": 135, "lock": locked}}))
		must(t, p.review(applyMode, io.Discard, func(data map[string]Evidence) error {
			if locked && len(data) > 0 || !locked && len(data[key].Attempts) != 1 {
				t.Fatal(data)
			}
			return nil
		}))
		if !exists(prompt) || !exists(output) || !strings.Contains(contents(t, p.cfg.Ledger), key) {
			t.Fatal("removed unfinished work")
		}
	}
	if Review(p.cfg, applyMode, io.Discard, nil) == nil || Review(p.cfg, "other", io.Discard, nil) == nil {
		t.Fatal("unprivileged cleanup")
	}
}

func TestReviewIncludesQueueWithoutInspectingLiveWork(t *testing.T) {
	p := planForTest(t)
	next := repo + "#8"
	must(t, config.WriteJSON(p.cfg.Ledger, row{key: row{"pid": 42, "lock": "factory:working-triage"}}))
	must(t, config.WriteJSON(p.pendingPath, row{"work": []row{
		{"key": key, "action": "approve-triage->spec", "wait": "worker-exit"},
		{"key": next, "action": "start-triage", "wait": "local-capacity"},
	}}))
	must(t, p.review("off", io.Discard, func(data map[string]Evidence) error {
		a, b := data[key], data[next]
		if a.Waiting == nil || a.Waiting.Stage != "spec" || a.Waiting.Reason != "worker-exit" || len(a.Attempts) != 0 ||
			b.Waiting == nil || b.Waiting.Stage != "triage" || b.Waiting.Reason != "local-capacity" {
			t.Fatal(data)
		}
		return nil
	}))
}
