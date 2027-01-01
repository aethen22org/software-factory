package cleanup

import (
	"bytes"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"software-factory/config"
)

const (
	key         = "org/sample#7"
	repo        = "org/sample"
	branch      = "factory-sample-7"
	remoteURL   = "https://github.com/org/sample.git"
	issueDone   = `{"number":7,"state":"CLOSED","labels":[{"name":"Factory:Done"}]}`
	issueEmpty  = `{"number":7,"state":"CLOSED","labels":[]}`
	dryBranch   = "refs/heads/factory-sample-7"
	logFile     = "progress.jsonl"
	ledgerFile  = "ledger.json"
	pendingFile = "pending.json"
	trackedFile = "tracked.md"
)

func must(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}
func write(t *testing.T, path, body string) string {
	t.Helper()
	must(t, config.WriteFile(path, []byte(body)))
	return path
}
func contents(t *testing.T, path string) string {
	t.Helper()
	data, err := read(path)
	must(t, err)
	return string(data)
}
func fakeGH(args ...string) ([]byte, error) {
	if args[0] == "issue" {
		return []byte(issueDone), nil
	}
	if args[0] == "api" && args[1] == "--paginate" {
		if args[2] == "--slurp" {
			return []byte("[[]]"), nil
		}
		return []byte("[]"), nil
	}
	return nil, errBadResponse
}
func planForTest(t *testing.T) *plan {
	t.Chdir(t.TempDir())
	t.Helper()
	root := t.TempDir()
	cfg := config.Config{Root: filepath.Join(root, "control"), State: filepath.Join(root, "state"), Runs: filepath.Join(root, "runs"), Progress: filepath.Join(root, logFile), Ledger: filepath.Join(root, ledgerFile), Paths: map[string]string{"local_root": root}, Raw: row{"owners": row{"org": "org"}}}
	p := newPlan(cfg, false)
	p.gh = fakeGH
	p.project = func(config.Config, string, row) (row, error) { return nil, errBadResponse }
	p.dead = func(n int) bool { return n == 135 || n == 246 }
	for _, k := range []string{"FACTORY_DAILY", "FACTORY_ORCHESTRATOR", "FACTORY_STAGE_WORKER", "GITHUB_ACTIONS"} {
		t.Setenv(k, "")
	}
	return p
}

func TestRetentionAndAuthority(t *testing.T) {
	p := planForTest(t)
	cfg := p.cfg
	if Authorized(cfg) || Run(cfg, []string{"--mode", "apply"}) == nil {
		t.Fatal("unprivileged cleanup")
	}
	t.Setenv("FACTORY_DAILY", "1")
	if !Authorized(cfg) {
		t.Fatal("daily denied")
	}
	for _, name := range []string{"FACTORY_STAGE_WORKER", "GITHUB_ACTIONS"} {
		t.Setenv(name, "1")
		if Authorized(cfg) {
			t.Fatal(name)
		}
		t.Setenv(name, "")
	}
	worker := cfg
	worker.Bin = filepath.Join(worker.Runs, "wt-abc", "bin")
	if Authorized(worker) {
		t.Fatal("worktree authorized")
	}
	for _, args := range [][]string{{"--mode", "unknown"}, {"--cleanup", "apply"}, {"surprise"}, {"--unexpected"}} {
		if Run(cfg, args) == nil {
			t.Fatal(args)
		}
	}
	const retained = "{invalid\n{}\r\n{\"ts\":\"bad\"}\n{\"ts\":\"2099-12-31T12:00:00Z\"}\n"
	const past = "{\"ts\":\"2020-12-31T12:00:00\"}\n{\"ts\":\"2020-12-31T12:00:00+05:00\"}\n"
	write(t, cfg.Progress, past+retained)
	cfg.Raw["retention_days"] = "bad"
	var out bytes.Buffer
	must(t, Execute(cfg, dryMode, &out))
	if !strings.Contains(out.String(), "kept=4 purged=2") || contents(t, cfg.Progress) != past+retained {
		t.Fatal(out.String())
	}
	must(t, Run(cfg, []string{"--cleanup", "dry"}))
	must(t, Execute(cfg, applyMode, &out))
	result := contents(t, cfg.Progress)
	if !strings.HasPrefix(result, retained) || !strings.Contains(result, "logs_purged=2") {
		t.Fatal(result)
	}
	cfg.Raw["retention_days"] = 3
	write(t, cfg.Ledger, "[]")
	if Run(cfg, []string{"--cleanup", "dry"}) == nil {
		t.Fatal("blocked preview reported success")
	}
	out.Reset()
	must(t, Execute(cfg, applyMode, &out))
	if !strings.Contains(out.String(), "blocked=1") || contents(t, cfg.Ledger) != "[]" {
		t.Fatal(out.String())
	}
	if Execute(cfg, applyMode, io.Discard) != nil {
		t.Fatal("blocked cleanup should report counts")
	}
}
func TestPendingAndBusy(t *testing.T) {
	p := planForTest(t)
	for _, entry := range []row{
		{}, {"pid": "135"}, {"pid": true}, {"worker_pid": 0}, {"windows_pids": []any{135, 55}}, {"attempt_pids": row{"coding": false}}, {"apids": "bad"}, {"pids": []any{7}},
		{"pid": 135, "lock": true}, {"pid": 135, "phase": "coding-in-flight"}, {"pid": 135, "phase": "blocked"}, {"pid": 135, "phase": "await-merge"}, {"pid": 135, "thread_ids": []any{1}}, {"pid": 135, "run_out": "a", "collected_out": "b"},
	} {
		p.ledger = row{key: entry}
		if p.eligible(key) == nil {
			t.Error(entry)
		}
	}
	p.ledger = row{key: row{"pid": 135, "run_out": "a", "collected_out": "a", "attempt_pids": row{"first": 246}}}
	must(t, p.eligible(key))
	for _, v := range []any{1, []any{row{}}, []any{""}} {
		if _, err := peerRows(p.ledger, row{"work": v}); err == nil {
			t.Fatal(v)
		}
	}
	if _, err := peerRows(row{key: 1}, nil); err == nil {
		t.Fatal("malformed ledger")
	}
	it := item{repo: repo, branch: branch, files: map[string]stamp{p.cfg.Progress: {}}}
	for _, r := range []row{
		{"key": key, "handoff": nil}, {"key": key, "pid": 3}, {"key": "org-sample-7"}, {"key": "org/sample#8", "branch": branch}, {"key": "another", "repo": repo}, {"key": "third", "run_out": p.cfg.Progress}, {"key": "fourth", "collected_out": "invalid"},
	} {
		peers, err := peerRows(p.ledger, row{"work": []any{r}})
		must(t, err)
		p.peers = peers
		if p.eligible(key) == nil && p.exclusive(key, it) == nil {
			t.Error(r)
		}
	}
}
func TestProjectAndScratch(t *testing.T) {
	const card = "project:org/8/card/ID"
	p := planForTest(t)
	if p.card(card) == nil {
		t.Fatal("no project")
	}
	state := "Done"
	p.project = func(_ config.Config, _ string, vars row) (row, error) {
		return row{"node": row{"id": vars["id"], "isArchived": false, "project": row{"number": 8.0, "owner": row{"login": "org"}}, "status": row{"name": state}}}, nil
	}
	for _, bad := range []string{"bad", "org/..#7", "other/sample#7", "project:other/8/card/ID", "project:org/1/card/ID"} {
		if _, _, err := p.target(bad, row{}); err == nil {
			t.Fatal(bad)
		}
	}
	state = "Todo"
	if p.card(card) == nil {
		t.Fatal("active card")
	}
	state = "Done"
	must(t, config.WriteJSON(p.cfg.Ledger, row{card: row{"pid": 135, "phase": "triage-in-flight"}}))
	must(t, config.WriteJSON(p.pendingPath, row{"work": []any{card, "other"}, "spawned": []any{row{"key": card, "pid": 135}}}))
	for _, suffix := range []string{"triage-1.stamp", "coding-1.md", "merge-evidence.md", "forge-ping.md", "review-turns-ping.md", "review-recheck-1.prompt"} {
		write(t, filepath.Join(p.cfg.State, safe(card)+"-"+suffix), "x")
	}
	pid := filepath.Join(p.cfg.State, safe(card)+"-review-2.pid")
	for _, text := range []string{"", "0135", "0", "1", "1.5", "bad"} {
		write(t, pid, text)
		if _, err := p.scratch(card); err == nil {
			t.Fatal(text)
		}
	}
	write(t, pid, "246\n")
	extra := write(t, filepath.Join(p.cfg.State, safe(card)+"-review-2.pid.bak"), "x")
	quality := write(t, filepath.Join(p.cfg.Runs, safe(card)+"-quality-1.json"), "{}")
	must(t, p.load())
	it, ok := p.items[card]
	if !ok || len(it.files) != 8 {
		t.Fatal(p.lines, it.files)
	}
	write(t, quality, "changed")
	if p.check(card, it) == nil {
		t.Fatal("scratch change ignored")
	}
	p.apply = true
	must(t, p.clean())
	if p.counts[filesRemoved] != 8 || p.counts["pending_purged"] != 2 || p.counts["ledger_purged"] != 1 || exists(quality) || !exists(extra) {
		t.Fatal(p.lines, p.counts)
	}
}
func TestLocksAndIdentity(t *testing.T) {
	p := planForTest(t)
	p.apply = true
	must(t, p.load())
	lock := filepath.Join(p.cfg.State, "scan.lock")
	must(t, config.WithLock(lock, 0, func() error {
		if !errors.Is(p.lock(p.dispose), config.ErrLocked) {
			t.Fatal("scan lock ignored")
		}
		return nil
	}))
	write(t, p.pendingPath, `{"work":[]}`)
	if p.lock(p.dispose) == nil {
		t.Fatal("state mutation ignored")
	}
	if direct("relative") == nil || direct(filepath.Dir(p.cfg.State)+string(filepath.Separator)+"..") == nil {
		t.Fatal("indirect paths accepted")
	}
	if decode([]byte("{} {}"), new(row)) == nil {
		t.Fatal("two objects")
	}
	if err := os.Link(p.pendingPath, p.cfg.Ledger); err != nil {
		t.Skip(err)
	}
	if _, err := file(p.cfg.Ledger); err == nil {
		t.Fatal("hardlink accepted")
	}
}

func TestRoutedDelivery(t *testing.T) {
	p := planForTest(t)
	const sourceKey = "org/intake#7"
	p.ledger = row{sourceKey: row{"pr_repo": repo}, key: row{}}
	entry := obj(p.ledger[sourceKey])
	p.gh = func(args ...string) ([]byte, error) {
		if args[0] != "issue" || args[4] != "org/intake" {
			t.Fatal(args)
		}
		return []byte(issueDone), nil
	}
	root := filepath.Join(p.cfg.Paths["local_root"], "sample")
	must(t, os.MkdirAll(filepath.Join(root, dotGit), 0700))
	p.git = func(dir string, args ...string) (string, error) {
		if dir != root {
			t.Fatal(dir)
		}
		if args[0] == parse {
			return root, nil
		}
		return remoteURL, nil
	}
	it, done, err := p.target(sourceKey, entry)
	if err != nil || !done || it.repo != repo || it.branch != "factory-intake-7" || it.root != root {
		t.Fatal(it, err)
	}
	if p.group(repo, map[string]bool{key: true}) != nil || len(p.group(repo, map[string]bool{key: true, sourceKey: true})) != 2 {
		t.Fatal("delivery clone belongs to both ledger items")
	}
	for _, bad := range []string{"", "org/..", "other/product", "org/../folder"} {
		entry["pr_repo"] = bad
		if _, _, err := p.target(sourceKey, entry); err == nil {
			t.Fatal(bad)
		}
	}
}

func TestRemoteEvidence(t *testing.T) {
	p := planForTest(t)
	it := item{repo: repo, num: "7", branch: branch, refs: refs{defaultBranch: "main"}}
	tip := strings.Repeat("a", 40)
	var issue, pulls, pr, comments string
	p.gh = func(args ...string) ([]byte, error) {
		switch args[0] {
		case "issue":
			return []byte(issue), nil
		case "pr":
			return []byte(pr), nil
		}
		if args[2] == "--slurp" {
			return []byte(pulls), nil
		}
		if strings.HasSuffix(args[2], "/comments") {
			return []byte(comments), nil
		}
		return []byte("[]"), nil
	}
	for _, issue = range []string{"null", "{}", issueEmpty, strings.Replace(issueDone, "CLOSED", "OPEN", 1), strings.Replace(issueDone, "Done", "Working", 1), strings.Replace(issueDone, "7", "1", 1), strings.Replace(issueDone, "Factory:Done", "", 1)} {
		if _, err := p.done(it, row{}); err == nil {
			t.Fatal(issue)
		}
	}
	issue = issueEmpty
	done, err := p.done(it, row{"phase": "terminal", "merge_sha": tip})
	if err != nil || done {
		t.Fatal(done, err)
	}
	if _, _, err = p.target(key, row{"branch": "other"}); err == nil {
		t.Fatal("unexpected branch")
	}
	for _, pulls = range []string{"", "{}", "[]", "[null]", "[[null]]", `[[{"labels":[{"name":"factory:spec"}]}]]`, `[[{"pull_request":{}}]]`} {
		if p.closed(repo) == nil {
			t.Error(pulls)
		}
	}
	for _, pulls = range []string{`[[{"number":3,"state":"open"}]]`, `[[{"number":1,"state":"closed"},{"number":3,"state":"closed"}]]`, `[[{"number":0,"state":"closed"}]]`} {
		if _, err = p.pullNumber(it, nil); err == nil {
			t.Error(pulls)
		}
	}
	pulls = `[[{"number":3,"state":"closed"}]]`
	if _, err = p.pullNumber(it, "3"); err == nil {
		t.Fatal("string PR number accepted")
	}
	if _, err = p.pullNumber(it, 5); err == nil {
		t.Fatal("stale PR")
	}
	pr = `{}`
	if _, err = p.merged(it, nil); err == nil {
		t.Fatal("empty PR")
	}
	pr = fmt.Sprintf(`{"number":3,"state":"MERGED","headRefOid":"%s","headRefName":"%s","baseRefName":"main","isCrossRepository":false}`, tip, branch)
	comments = `[{"id":5,"body":"open","created_at":"2026-01-02T03:04:05Z"}]`
	if _, err = p.merged(it, nil); err == nil {
		t.Fatal("unresolved review")
	}
	comments = "[]"
	if merged, err := p.merged(it, 3); err != nil || merged != tip {
		t.Fatal(merged, err)
	}
}
