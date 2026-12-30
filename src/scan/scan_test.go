package scan

import (
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"

	"software-factory/config"
)

const (
	repo     = "org/demo"
	key      = repo + "#1"
	head     = "0123456789012345678901234567890123456789"
	old      = "1123456789012345678901234567890123456789"
	author   = "owner"
	team     = "org/team"
	prNum    = 7
	approved = "factory:approve-triage"
)

type fixture struct {
	*engine
	t                                 *testing.T
	item, pr                          row
	comments, events, reviews, inline []row
	calls                             []string
	fail                              string
	member                            string
	github                            func([]string) (any, bool)
}

func setup(t *testing.T, labels ...string) *fixture {
	t.Helper()
	root := t.TempDir()
	cfg := config.Config{Root: root, State: filepath.Join(root, "state"), Home: filepath.Join(root, "profile"), Runs: filepath.Join(root, "runs"), Progress: filepath.Join(root, "logs", "progress.jsonl"), Ledger: filepath.Join(root, "state", "ledger.json"), File: filepath.Join(root, "config.yaml"),
		Raw: row{"operator_team": team, "gate_owner": author, "worker_login": author, "cleanup_mode": "apply", "approve_comments": row{"kickoff": "start", "triage": "approve", "spec": "go", "abort": "abort", "merge": "accept"}, "approve_labels": row{"triage": approved, "spec": "factory:approve-spec", "merge": "factory:approve-merge"}, "abort_label": "factory:abort", "rerun_prefix": "rerun", "revise_prefix": "revise"}}
	f := &fixture{engine: &engine{cfg: cfg, ledger: map[string]row{}, members: map[string]bool{}, probe: func(int) string { return dead }}, t: t, member: "active", comments: []row{}, events: []row{}, reviews: []row{}, inline: []row{}}
	f.gh = f.invoke
	f.spawn = func(worker) (int, error) { return 104, nil }
	f.item = row{"number": 1, "state": "open", "user": row{"login": author}, "labels": []any{}, "created_at": at(1)}
	f.labels(labels...)
	f.pr = row{"state": "OPEN", "number": prNum, "headRefName": "factory-demo-1", "headRefOid": head, "baseRefName": "main", "isCrossRepository": false, "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN"}
	return f
}
func (f *fixture) labels(labels ...string) {
	f.item["labels"] = []any{}
	for _, l := range labels {
		f.item["labels"] = append(f.item["labels"].([]any), row{"name": l})
	}
}
func at(s int) string { return time.Date(2025, 1, 1, 0, 0, s, 0, time.UTC).Format(time.RFC3339) }
func post(who string, n int, text string) row {
	return row{"user": row{"login": who}, "id": n, "created_at": at(n), "updated_at": at(n), "body": text}
}
func labeled(who string, n int, label string) row {
	return row{"event": "labeled", "actor": row{"login": who}, "created_at": at(n), "label": row{"name": label}}
}
func (f *fixture) invoke(args ...string) ([]byte, error) {
	f.t.Helper()
	call := strings.Join(args, " ")
	f.calls = append(f.calls, call)
	if f.fail != "" && strings.Contains(call, f.fail) {
		return nil, errors.New("temporary error")
	}
	if f.github != nil {
		if v, ok := f.github(args); ok {
			return json.Marshal(v)
		}
	}
	switch {
	case strings.HasPrefix(call, "api orgs/org/teams/team/"):
		return json.Marshal(row{"state": f.member})
	case call == "api repos/"+repo+"/issues/1":
		return json.Marshal(f.item)
	case strings.HasSuffix(call, "/issues/1/comments"):
		return json.Marshal(f.comments)
	case strings.HasSuffix(call, "/issues/1/events"):
		return json.Marshal(f.events)
	case strings.HasSuffix(call, "/issues"):
		return json.Marshal([]row{f.item})
	case strings.HasPrefix(call, "pr list "):
		return json.Marshal([]row{f.pr})
	case strings.HasPrefix(call, "pr view "):
		return json.Marshal(f.pr)
	case strings.HasSuffix(call, "/pulls/7/reviews"):
		return json.Marshal(f.reviews)
	case strings.HasSuffix(call, "/pulls/7/comments"):
		return json.Marshal(f.inline)
	case strings.HasPrefix(call, "pr checks "):
		return json.Marshal([]row{{"name": "test", "state": "SUCCESS", "bucket": "pass"}})
	case strings.HasPrefix(call, "repo view "):
		return json.Marshal(row{"defaultBranchRef": row{"name": "main"}, "rebaseMergeAllowed": true})
	case strings.HasPrefix(call, "pr merge "):
		f.pr["state"], f.pr["mergeCommit"] = "MERGED", row{"oid": old}
		return nil, nil
	case strings.Contains(call, "/compare/"):
		return json.Marshal(row{"status": "ahead", "merge_base_commit": row{"sha": old}})
	case strings.Contains(call, "/git/ref/heads/"):
		return json.Marshal(row{"object": row{"sha": head}})
	case strings.HasPrefix(call, "repo list "):
		return json.Marshal([]row{{"nameWithOwner": repo}})
	case strings.HasSuffix(call, "/repos"):
		return json.Marshal([]row{{"full_name": repo}})
	case strings.HasPrefix(call, "issue "):
		return nil, nil
	}
	f.t.Fatalf("unexpected command %s", call)
	return nil, errors.New("unexpected command")
}
func (f *fixture) makeIssue() *issue {
	f.t.Helper()
	i, err := f.issue(repo, f.item)
	if err != nil {
		f.t.Fatal(err)
	}
	return i
}
func (f *fixture) plan(want string) *issue {
	f.t.Helper()
	i := f.makeIssue()
	if err := i.plan(false); err != nil {
		f.t.Fatal(err)
	}
	if i.action != want {
		f.t.Fatalf("wanted %q got %q with %#v", want, i.action, i.entry)
	}
	i.enqueue()
	return i
}
func (f *fixture) called(part string) bool {
	return slices.ContainsFunc(f.calls, func(call string) bool { return strings.Contains(call, part) })
}

func TestHandoffLockExpiry(t *testing.T) {
	t.Setenv("FACTORY_STAGE_WORKER", "")
	t.Setenv("GITHUB_ACTIONS", "")
	f := setup(t)
	f.cfg.Raw["handoff_lock_wait_seconds"] = 0
	err := config.WithLock(filepath.Join(f.cfg.State, "scan.lock"), 0, func() error {
		err := Run(f.cfg, []string{"--launch-pending", key, toReview})
		if !errors.Is(err, config.ErrLocked) || !strings.HasPrefix(err.Error(), "HANDOFF-FAILED ") {
			t.Fatalf("missing handoff lock failure: %v", err)
		}
		if err := Run(f.cfg, nil); err != config.ErrLocked {
			t.Fatalf("ordinary tick lock failure changed: %v", err)
		}
		return nil
	})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(f.pendingPath()); !os.IsNotExist(err) {
		t.Fatalf("locked scan touched pending work: %v", err)
	}
}

func TestPhaseAndAttempts(t *testing.T) {
	for label, expected := range map[string]string{done: "terminal", escalated: "escalated", reviewLabel: "review", working + "review-recheck": "review-recheck-in-flight", ready: "await-merge", waiting: "await-owner-acceptance", specApproval: "await-spec-approval", "factory:triage": "triage", "factory:spec": "spec", "factory:coding": "coding"} {
		if phase([]string{queued, label}) != expected {
			t.Fatal(label)
		}
	}
	if phase([]string{"other"}) != "untracked" || phase([]string{done, working + "review"}) != "review-in-flight" {
		t.Fatal("priority")
	}
	for a, s := range map[string]string{newRepo: "triage", toReview: "review", toAdversary: "adversary", toRecheck: "review-recheck", "orphan-review-recheck->respawn": "review-recheck", "empty-coding->respawn": "coding", "collect-spec": "spec", "rerun-review": "review", "revise-spec": "spec", "unknown": ""} {
		if stageFor(a) != s {
			t.Fatal(a)
		}
	}
	entry := row{"stage": "spec", "run_attempt": 1000, "review_recheck_attempt": 32}
	if attempt(entry, "spec") != 1000 || attempt(entry, "review-recheck") != 32 || attempt(entry, "coding") != 0 {
		t.Fatal(entry)
	}
	for v, sec := range map[any]int{nil: 10, true: 10, -1: 10, 300: 120, "9": 9, 0: 0} {
		if handoffWait(v) != time.Duration(sec)*time.Second {
			t.Fatal(v)
		}
	}
}
func TestApprovals(t *testing.T) {
	f := setup(t, awaiting, approved)
	f.events = []row{labeled(author, 9, approved)}
	f.comments = []row{post(author, 9, "report\n"+bot)}
	f.plan(none)
	f.events[0]["created_at"] = at(10)
	f.plan(toSpec)
	f.events = append(f.events, row{"event": "unlabeled", "label": row{"name": approved}})
	f.plan(none)
	f.events = nil
	f.fail = "/events"
	if f.makeIssue().plan(false) == nil {
		t.Fatal("approved despite event outage")
	}
	f.fail = ""
	f.labels(awaiting)
	f.comments = append(f.comments, post("other", 11, "approve"), post(author, 12, "approve\n"+ping))
	f.member = "pending"
	clear(f.members)
	f.plan(none)
	f.member = "active"
	clear(f.members)
	f.comments = append(f.comments, post("OWNER", 13, "approve\ninstructions"))
	f.plan(toSpec)
	f.comments = append(f.comments, post(author, 14, "abort"))
	f.plan("abort")
	if f.operator("owner/invalid") {
		t.Fatal("malformed login")
	}
	f.cfg.Raw["operator_team"] = "bad"
	if f.operator("new") {
		t.Fatal("unknown team")
	}
}
func TestTransitionAndCommands(t *testing.T) {
	f := setup(t)
	f.plan("start-triage")
	if !f.called("--add-label " + queued) {
		t.Fatal(f.calls)
	}
	f.item["user"] = row{"login": "outsider"}
	f.member = "pending"
	f.plan(none)
	if !f.called("--add-label " + waiting) {
		t.Fatal(f.calls)
	}
	f.comments = []row{post(author, 2, "start")}
	f.plan("kickoff->triage")
	f.labels(specApproval)
	f.comments = []row{post(author, 2, "go")}
	f.plan(toCoding)
	f.labels(done)
	f.plan(none)
	f.labels("factory:custom")
	f.plan("label-queue")
	f.labels(awaiting)
	f.comments = []row{post(author, 5, "revise-triage: exactly\nthese notes")}
	i := f.plan("revise-triage")
	if i.entry["revise_notes"] != "exactly\nthese notes" || i.entry["revise_attempt"] != 1 {
		t.Fatal(i.entry)
	}
	f.plan("revise-triage")
	f.labels(specApproval)
	f.plan(none)
	f.comments = []row{post(author, 6, "ReRuN coding: work\nnow")}
	i = f.plan("rerun-coding")
	if i.entry["scope"] != "work now" || i.entry["rerun_attempt"] != 1 {
		t.Fatal(i.entry)
	}
	for _, text := range []string{"", "go later", "rerun nonsense", "revise: ", "revise triage tomorrow: no", "context\ngo"} {
		if parseSignal(f.cfg.Raw, text).kind != "" {
			t.Fatal(text)
		}
	}
}
func TestPages(t *testing.T) {
	f := setup(t)
	for _, raw := range []string{"", "null", "[null]", "{}", "[] [", "[] {}", "[1]"} {
		f.gh = func(...string) ([]byte, error) { return []byte(raw), nil }
		if _, err := f.pages("data"); err == nil {
			t.Fatal(raw)
		}
	}
	f.gh = func(...string) ([]byte, error) { return []byte("[{}]\n[{\"id\":9007199254740993}]"), nil }
	r, err := f.pages("data")
	if err != nil || len(r) != 2 || number(r[1]["id"]) != 9007199254740993 {
		t.Fatal(r, err)
	}
	if decode([]byte("{} {}"), new(row)) == nil {
		t.Fatal("trailing data accepted")
	}
}
func TestFailedLaunchInTick(t *testing.T) {
	f := setup(t, specApproval)
	f.cfg.Raw["owners"] = row{"personal": "org", "org": "org"}
	f.graphql = func(string, row) (row, error) { return nil, errors.New("unavailable") }
	f.comments = []row{post(author, 4, "go")}
	f.install("coding")
	f.spawn = func(worker) (int, error) { return 0, errors.New("worker path 123 unavailable") }
	if err := f.tick(); err != nil {
		t.Fatal(err)
	}
	want := []string{"REPOS 1", "SCAN-ERROR " + key + " spawn failed", "SCAN-ERROR projects unavailable", key + " " + awaitSpec + " " + toCoding}
	if !slices.Equal(f.lines, want) {
		t.Fatal(f.lines)
	}
	data, err := os.ReadFile(f.pendingPath())
	var pending row
	if err != nil || decode(data, &pending) != nil {
		t.Fatal(err, string(data))
	}
	failed := rows(pending["spawned"])
	if len(failed) != 1 || failed[0]["ok"] != false || failed[0]["msg"] != "worker path 123 unavailable" {
		t.Fatal(failed)
	}
	data, err = os.ReadFile(filepath.Clean(f.cfg.Progress))
	if err != nil {
		t.Fatal(err)
	}
	lines := strings.Split(strings.TrimSpace(string(data)), "\n")
	var tick row
	hash := sha256.Sum256([]byte(strings.Join(want, "\n")))
	if err := decode([]byte(lines[len(lines)-1]), &tick); err != nil || tick["kind"] != "tick" || number(tick["errors"]) != 2 || tick["digest_sha"] != fmt.Sprintf("%x", hash[:6]) {
		t.Fatal(err, tick)
	}
}

func TestFailedMergeInDispatch(t *testing.T) {
	f, _ := mergeFixture(t)
	f.fail = "pr merge"
	_, merges := f.dispatch()
	if len(merges) != 1 || merges[0]["ok"] != false || f.errs != 1 || !slices.Contains(f.lines, "SCAN-ERROR "+key+" merge failed") {
		t.Fatal(merges, f.errs, f.lines)
	}
}

func TestMonitorAndLedger(t *testing.T) {
	f := setup(t, done)
	f.cfg.Raw["owners"] = row{"personal": "org", "org": "org"}
	f.graphql = func(string, row) (row, error) { return row{}, nil }
	if err := f.load(); err != nil {
		t.Fatal(err)
	}
	if err := f.tick(); err != nil {
		t.Fatal(err)
	}
	if len(f.work) != 0 || !slices.Contains(f.lines, "REPOS 1") || !slices.Contains(f.lines, key+" terminal none") {
		t.Fatal(f.lines)
	}
	if _, err := os.Stat(f.pendingPath()); err != nil {
		t.Fatal(err)
	}
	f.fail = "/issues"
	if err := f.tick(); err != nil || f.errs == 0 {
		t.Fatal(f.lines, err)
	}
	for _, bad := range []string{"null", "[", "{\"x\":{}}", "{\"org/demo#1\":null}"} {
		put(t, f.cfg.Ledger, bad)
		if f.load() == nil {
			t.Fatal("accepted", bad)
		}
	}
	f.ledger = map[string]row{key: {"unknown": true}}
	if f.save() != nil || f.load() != nil || f.ledger[key]["unknown"] != true {
		t.Fatal("ledger field lost")
	}
	f.cfg.Raw["cleanup_mode"] = "off"
	f.fail = ""
	f.item["state"] = "closed"
	f.ledger[key] = row{"phase": "terminal", "merge_sha": head, "pid": 123}
	if out := f.purge([]string{repo}, nil); len(out) != 1 || out[0] != key {
		t.Fatal(out)
	}
	for _, v := range []row{{"phase": "terminal"}, {"phase": "terminal", "lock": "working"}, {"phase": "escalated"}, {"phase": "blocked", "duplicate_count": 1}, {"phase": "blocked", "run_out": "unfinished.out"}} {
		if f.retirable(v) {
			t.Fatal(v)
		}
	}
}
func put(t *testing.T, path, text string) {
	t.Helper()
	if err := config.WriteFile(path, []byte(text)); err != nil {
		t.Fatal(err)
	}
}

const payload = "## Scope\nThis change must use the active project and the configured branch. Verify every revision against the authorized user.\n## Acceptance criteria\nTests must cover required checks, exact approval evidence and malformed input in all cases."
const spec = "Spec #1 delivered\n" + payload + "\n" + bot

func TestSpecAndProposal(t *testing.T) {
	f := setup(t, specApproval)
	path := filepath.Join(f.cfg.Root, "docs", "specs", "issue-1.md")
	put(t, path, strings.ReplaceAll(payload, "\n", "\r\n"))
	if !matchesDraft(f.cfg.Root, "1", spec) || matchesDraft(f.cfg.Root, "1", strings.Replace(spec, "active", "different", 1)) {
		real, err := filepath.EvalSymlinks(path)
		t.Fatal("draft comparison", localSpec(spec, "1"), path, real, err, config.Redirected(path))
	}
	for _, bad := range []string{"", spec + bot, spec + ping, strings.Replace(spec, "Scope", "Other", 1), strings.Replace(spec, "## Acceptance criteria", "## Scope", 1), strings.Replace(spec, "#1", "#10", 1), "Spec #1 delivered\n## Scope\nx\n## Acceptance criteria\nhttps://example.com\n" + bot} {
		if localSpec(bad, "1") {
			t.Fatal(bad)
		}
	}
	f.ledger[key] = row{"spec_local": true, "stage": "spec", "worktree": f.cfg.Root, "run_started_at": at(3)}
	f.comments = []row{post(author, 4, spec), post(author, 6, "go")}
	i := f.plan(toCoding)
	if i.entry["spec_comment"] != key+"#issuecomment-4" {
		t.Fatal(i.entry)
	}
	f.comments[0]["updated_at"] = at(5)
	f.plan(none)
	f.comments[0] = post("other", 4, spec)
	f.plan(none)
	proposalBody := "Triage proposal #1\n" + strings.Repeat("\x60", 3) + "json\n" + `{"type":"enhancement","complexity":"low","repo_action":"code","target_repo":"org/demo","scope":"scope","files_touched":[],"risks":[],"test_plan":["test"]}` + "\n" + strings.Repeat("\x60", 3) + "\n" + bot
	if !proposal(proposalBody, 1) || proposal(proposalBody, 2) || proposal(strings.Replace(proposalBody, "tests", "", 1), 3) {
		t.Fatal("proposal shape")
	}
	i.comments = []row{post(author, 3, proposalBody), post(author, 5, "revise: anew")}
	if i.proposalID(time.Time{}, time.Time{}, 5) != 3 || i.proposalID(time.Time{}, timeOf(at(2)), 0) != 0 {
		t.Fatal("proposal ordering")
	}
}
func TestProcessAndCollection(t *testing.T) {
	if probePID(os.Getpid()) != alive || probePID(0) != unknown {
		t.Fatal("unexpected liveness")
	}
	f := setup(t, working+"coding")
	entry := row{"stage": "coding", "coding_attempt": 9876, "pid": 1, "run_started_at": at(1), "attempt_pids": row{"coding-9876": 1, "coding-9875": 2}, "windows_pids": []any{3, 4}}
	f.ledger[key] = entry
	f.probe = func(pid int) string {
		if pid == 2 {
			return unknown
		}
		return alive
	}
	f.plan(none)
	f.plan(none)
	if entry["duplicate_count"] != 2 || !f.called("--add-label "+escalated) {
		t.Fatal(entry, f.calls)
	}
	f.probe = func(pid int) string {
		if pid == 3 {
			return unknown
		}
		return dead
	}
	f.plan(none)
	f.probe = func(int) string { return dead }
	f.plan("orphan-coding->respawn")
	if f.free(row{"windows_pids": "bad"}) || f.free(row{"attempt_pids": "bad"}) {
		t.Fatal("bad PID accepted")
	}
	path := filepath.Join(f.cfg.Runs, "run.out")
	put(t, path, "Resume this session with:\nSession: ok\nDuration: 1m 1s\nMessages: 4 (1 user, 3 tool calls)")
	entry["run_out"] = path
	if err := f.collect(key, entry); err != nil || entry["collected_out"] != path {
		t.Fatal(entry, err)
	}
	f.plan("collect-coding")
}
func TestForgeryGuard(t *testing.T) {
	f := setup(t, working+"triage", approved)
	f.ledger[key] = row{"stage": "triage", "pid": 77, "run_started_at": at(2)}
	f.events = []row{labeled(author, 3, approved)}
	f.comments = []row{post(author, 3, "proposal\n"+bot)}
	f.plan("forge-triage")
	if !f.called("--remove-label "+approved) || !f.called("--add-label "+escalated) || !f.called("issue comment") {
		t.Fatal(f.calls)
	}
}
func TestLockAndDispatchContracts(t *testing.T) {
	f := setup(t)
	t.Setenv("FACTORY_STAGE_WORKER", "")
	t.Setenv("GITHUB_ACTIONS", "")
	for _, args := range [][]string{{"--bad"}, {"--launch-pending", "only"}, {"--launch-pending", key, "unsolicited"}, {"--verify-spec", "../42"}, {"--critique-spec", "0"}} {
		if err := Run(f.cfg, args); err == nil {
			t.Fatal(args)
		}
	}
	t.Setenv("FACTORY_STAGE_WORKER", "1")
	if Run(f.cfg, nil) == nil {
		t.Fatal("stage worker must not scan")
	}
	for _, i := range []int{1, 2, 3} {
		if number(json.Number(strconv.Itoa(i))) != i {
			t.Fatal(i)
		}
	}
	if fmt.Sprint(number(float64(2))) != "2" || number(1.1) != 0 {
		t.Fatal("integer conversion")
	}
}
