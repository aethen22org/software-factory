package scan

import (
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"testing"

	"software-factory/config"
)

func (f *fixture) install(stage string) {
	t := f.t
	role := "factory-" + strings.TrimSuffix(stage, "-recheck")
	f.cfg.Raw["stage_skills"] = row{stage: []any{role}}
	f.cfg.Raw["sync_surface"] = row{}
	f.cfg.Raw["paths"] = row{}
	put(t, f.cfg.File, "approved\n")
	blobs := map[string]string{"config.yaml": "approved\n"}
	for _, name := range []string{"software-factory", role} {
		prefix := "skills/" + name
		sub(f.cfg.Raw, "sync_surface")[prefix] = name
		sub(f.cfg.Raw, "paths")[name] = "{hermes_home}/" + prefix
		body := "---\nname: " + name + "\n---\n"
		if name == "software-factory" {
			body += strings.Repeat("\x60", 3) + "factory-worker\n{stage} {key} {attempt}\n{context}\n{revision}\n{guidance}\n{scope}\n" + strings.Repeat("\x60", 3) + "\n"
		}
		blobs[prefix+"/SKILL.md"] = body
		put(t, filepath.Join(f.cfg.Home, prefix, "SKILL.md"), body)
	}
	registered := ""
	f.git = func(args ...string) ([]byte, error) {
		if args[0] != "-C" || args[1] != f.cfg.Root {
			t.Fatal(args)
		}
		switch args[2] {
		case "ls-remote":
			return []byte("ref: refs/heads/main\tHEAD\n" + head + "\tHEAD\n"), nil
		case "show":
			return []byte(blobs[strings.TrimPrefix(args[3], head+":")]), nil
		case "worktree":
			if args[3] == "add" {
				registered = args[5]
				return nil, os.MkdirAll(registered, 0700)
			}
			return []byte("worktree " + filepath.ToSlash(registered) + "\x00detached\x00\x00"), nil
		}
		t.Fatal(args)
		return nil, errors.New("unexpected command")
	}
}

func TestWorkerTransition(t *testing.T) {
	f := setup(t, specApproval)
	f.comments = []row{post(author, 4, "go")}
	f.install("coding")
	f.plan(toCoding)
	f.spawn = func(w worker) (int, error) {
		if w.provider != "openai-codex" || w.worktree == f.cfg.Root || len(w.skills) != 2 || !f.called("--add-label "+working+"coding") {
			t.Fatal(w, f.calls)
		}
		data, err := os.ReadFile(filepath.Clean(w.prompt))
		if err != nil || !strings.Contains(string(data), "coding org/demo#1 1") || !strings.Contains(string(data), "factory-demo-1") {
			t.Fatal(string(data), err)
		}
		if !strings.HasPrefix(w.scratch, ".factory-tmp-coding-1-") || !strings.Contains(string(data), `"scratch":"`+w.scratch+`"`) {
			t.Fatal("missing assigned scratch", string(data))
		}
		return 32, nil
	}
	spawned, merged := f.dispatch()
	if len(spawned) != 1 || spawned[0]["ok"] != true || len(merged) > 0 {
		t.Fatal(spawned, merged)
	}
	if !f.called("--remove-label " + specApproval) {
		t.Fatal(f.calls)
	}
	if err := f.load(); err != nil {
		t.Fatal(err)
	}
	e := f.ledger[key]
	if id, err := scratchIdentity(filepath.Join(str(e["worktree"]), str(e["scratch"]))); err != nil || id != e["scratch_id"] {
		t.Fatal("missing scratch identity", e, err)
	}
	if !slices.Equal(stringList(e["run_actions"]), []string{"gate:approve-spec", "gate:4", "label-add:" + working + "coding"}) {
		t.Fatal(e["run_actions"])
	}
	if e["stage"] != "coding" || number(e["pid"]) != 32 || attempt(e, "coding") != 1 || field(obj(e["review_runs"])["coding"], "started") == "" {
		t.Fatal(e)
	}
	f.probe = func(int) string { return alive }
	if err := f.launch(f.work[0]); err == nil {
		t.Fatal("duplicate launch")
	}
}
func TestRefusedWorkerAndSkillDrift(t *testing.T) {
	f := setup(t, specApproval)
	f.comments = []row{post(author, 4, "go")}
	f.install("coding")
	f.plan(toCoding)
	job := f.work[0]
	f.member = "pending"
	if f.launch(job) == nil || f.called("issue edit") {
		t.Fatal("revoked operator launched")
	}
	f.member = "active"
	f.spawn = func(worker) (int, error) { return 0, errors.New("missing binary") }
	if f.launch(job) == nil || !f.called("--remove-label "+working+"coding") || f.called("--remove-label "+specApproval) {
		t.Fatal(f.calls)
	}
	files, err := filepath.Glob(filepath.Join(f.cfg.Runs, "wt-*", ".factory-tmp-*"))
	if err != nil || len(files) != 0 {
		t.Fatal("failed launch left scratch", files, err)
	}
	put(t, filepath.Join(f.cfg.Home, "skills", "factory-coding", "SKILL.md"), "unreviewed")
	if _, _, err := f.skills("coding"); err == nil {
		t.Fatal("drift accepted")
	}
	f.install("coding")
	put(t, f.cfg.File, "tampered")
	if _, _, err := f.skills("coding"); err == nil {
		t.Fatal("bad config")
	}
	if _, _, err := f.skills("spec"); err == nil {
		t.Fatal("missing skills")
	}
	f.install("spec")
	sub(f.cfg.Raw, "stage_skills")["spec"] = []string{"factory-spec", "factory-spec"}
	if _, _, err := f.skills("spec"); err == nil {
		t.Fatal("duplicate skills")
	}
	path := filepath.Join(f.cfg.Runs, "wt-foreign")
	if err := os.MkdirAll(path, 0700); err != nil {
		t.Fatal(err)
	}
	if f.worktree(path) == nil {
		t.Fatal("unregistered checkout reused")
	}
}
func TestPendingReviewBoundToEvidence(t *testing.T) {
	for _, stage := range []string{"review", "adversary"} {
		f := reviewed(t)
		delete(f.ledger[key], "adversary_attempt")
		f.ledger[key]["stage"] = "coding"
		count, action := 1, toReview
		if stage == "adversary" {
			count, action = 2, toAdversary
		}
		f.comments = f.comments[:count]
		f.install(stage)
		f.plan(action)
		path := f.pendingPath()
		state := row{"work": f.work, "spawned": []row{}}
		if err := config.WriteJSON(path, state); err != nil {
			t.Fatal(err)
		}
		f.pr["headRefOid"] = old
		if f.pending(key, action) == nil {
			t.Fatal("stale handoff accepted")
		}
		f.pr["headRefOid"] = head
		if err := f.pending(key, action); err != nil {
			t.Fatal(stage, err, f.work, f.calls)
		}
		if f.pending(key, action) == nil {
			t.Fatal("replayed handoff")
		}
		if !f.called("--add-label "+working+stage) || f.ledger[key]["stage"] != stage {
			t.Fatal(f.calls)
		}
	}
}
func TestPendingErrors(t *testing.T) {
	f := setup(t, awaiting)
	f.comments = []row{post(author, 6, "revise: please address {stage}")}
	i := f.plan("revise-triage")
	job := f.work[0]
	if _, err := f.revalidate(job); err != nil {
		t.Fatal(err)
	}
	if err := f.launch(job); err == nil {
		t.Fatal("missing installed skill")
	}
	f.install("triage")
	if err := f.launch(job); err == nil {
		t.Fatal("missing local profile accepted")
	}
	w := worker{worktree: f.cfg.Root}
	if s := i.prompt("revision {revision}\nscope {scope}", job, w, "triage", 1); s != "revision please address {stage}" {
		t.Fatal(s)
	}
	if s := i.prompt("revision {revision}\nscope {scope}", row{"action": "orphan-triage->respawn"}, w, "triage", 2); s != "" {
		t.Fatal("leaked scope")
	}
	bad := []row{{}, {"spawned": []any{job}, "work": []any{job}}, {"spawned": []any{}, "work": []any{job, job}}}
	for _, r := range bad {
		if _, err := outstanding(r, key, "revise-triage"); err == nil {
			t.Fatal(r)
		}
	}
	job["handoff"] = 5
	if err := config.WriteJSON(f.pendingPath(), row{"work": []row{job}, "spawned": []row{}}); err != nil {
		t.Fatal(err)
	}
	if f.pending(key, "revise-triage") == nil {
		t.Fatal("stale attempt")
	}
}
func TestRetryKeepsLockAndIncrements(t *testing.T) {
	f := setup(t, working+"coding")
	f.install("coding")
	f.ledger[key] = row{"pid": 34, "stage": "coding", "coding_attempt": 40000, "run_started_at": at(3), "rerun_stage": "coding", "scope": "scope here"}
	f.plan("orphan-coding->respawn")
	if err := f.launch(f.work[0]); err != nil {
		t.Fatal(err, f.calls)
	}
	if attempt(f.ledger[key], "coding") != 40001 || f.called("issue edit") {
		t.Fatal(f.calls, f.ledger)
	}
}
func TestRecheckRounds(t *testing.T) {
	f := reviewed(t)
	f.install("review-recheck")
	f.inline = []row{post(author, 234, "inline")}
	f.plan(toRecheck)
	if err := f.launch(f.work[0]); err != nil {
		t.Fatal(err, f.calls)
	}
	if obj(f.ledger[key]["finding_rounds"])["234"] != 1 || f.ledger[key]["spawn_head"] != head {
		t.Fatal(f.ledger)
	}
}
func TestProjectsAndGraph(t *testing.T) {
	f := boardFixture(t)
	card := row{"id": "abc", "type": "DRAFT_ISSUE", "isArchived": false, "createdAt": at(2), "creator": row{"login": author}, "content": row{"title": "Build X"}}
	item := row{"id": "i", "type": "ISSUE", "isArchived": false, "content": boardIssue(reviewLabel)}
	f.graphql = func(query string, variables row) (row, error) {
		switch query {
		case listProjects:
			return row{"organization": row{"projectsV2": boardPage("", row{"id": "p", "number": 3, "closed": false})}}, nil
		case projectItems:
			return boardItems(boardPage("", card, item)), nil
		}
		t.Fatal("draft revalidation must never write a linked issue", query)
		return nil, nil
	}
	if err := f.projects(false); err != nil || len(f.work) != 1 || f.work[0]["title"] != "Build X" {
		t.Fatal(f.lines, err)
	}
	if _, err := f.revalidate(f.work[0]); err != nil {
		t.Fatal(err)
	}
	card["isArchived"] = true
	if _, err := f.revalidate(f.work[0]); err == nil {
		t.Fatal("archived request")
	}
	t.Setenv("GH_PROJECTS_TOKEN", "")
	f.graphql = nil
	if err := f.projects(true); err == nil {
		t.Fatal("no credentials")
	}
	put(t, filepath.Join(f.cfg.Home, ".env"), "GH_TOKEN=fallback\nGH_PROJECTS_TOKEN=project\n")
	if projectToken(f.cfg) != "project" {
		t.Fatal("project precedence")
	}
	t.Setenv("GH_PROJECTS_TOKEN", "override")
	if projectToken(f.cfg) != "override" {
		t.Fatal("env precedence")
	}
}
func TestReviewRerunProof(t *testing.T) {
	f := setup(t, awaiting)
	f.comments = []row{post(author, 2, "rerun triage"), post(author, 4, triageBody)}
	f.ledger[key] = row{"stage": "triage", "triage_attempt": 5, "rerun_stage": "triage", "rerun_signal_id": 2, "rerun_attempt": 5, "run_started_at": at(3)}
	f.plan(none)
	if obj(f.ledger[key]["rerun_proof"])["stage"] != "triage" {
		t.Fatal(f.ledger)
	}
	f.plan(none)
	if len(f.work) != 0 {
		t.Fatal("consumed signal replayed")
	}
}
func TestUnattendedCallsUseFixedRouting(t *testing.T) {
	f := setup(t)
	for _, stage := range []string{"triage", "spec", "other"} {
		name, provider, model := route(f.cfg, stage)
		if name != "strata" || provider != localProvider || model != localModel {
			t.Fatal(stage)
		}
	}
	if _, err := ghCommand("auth", "token"); err == nil {
		t.Fatal("unsupported command")
	}
	if _, err := startWorker(worker{output: filepath.Join(f.cfg.Root, "missing", "test.out")}); err == nil {
		t.Fatal("invalid output accepted")
	}
	for _, bad := range []string{"", "../other", "org/demo#0", "org/demo#12/a"} {
		if _, err := f.current(bad); err == nil {
			t.Fatal(bad)
		}
	}
	if !slices.Equal(stringList([]string{"abc"}), []string{"abc"}) {
		t.Fatal("list")
	}
	data, _ := json.Marshal(row{"attempt": 43})
	var v row
	if decode(data, &v) != nil || strconv.Itoa(number(v["attempt"])) != "43" {
		t.Fatal(v)
	}
}
