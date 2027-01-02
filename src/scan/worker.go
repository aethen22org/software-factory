package scan

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"

	"go.yaml.in/yaml/v3"
	"software-factory/config"
	"software-factory/install"
	"software-factory/provision"
	"software-factory/spawn"
	"software-factory/workflow"
)

const localProvider = "strata-local"
const localModel = "gyro-gyro-s"

type worker struct {
	cfg                                       config.Config
	worktree, prompt, output, provider, model string
	scratch, scratchID                        string
	skills                                    []string
}

func startWorker(w worker) (int, error) {
	if config.Redirected(w.output) {
		return 0, errors.New("output redirected")
	}
	out, err := os.OpenFile(filepath.Clean(w.output), os.O_CREATE|os.O_WRONLY|os.O_TRUNC, 0600)
	if err != nil {
		return 0, err
	}
	defer out.Close()
	args := []string{"chat", "--query-file", w.prompt, "--oneshot"}
	for _, name := range w.skills {
		args = append(args, "-s", name)
	}
	args = append(args, "--provider", w.provider, "--model", w.model)
	cmd := spawn.Detached(exec.Command("hermes"))
	cmd.Args = append(cmd.Args, args...)
	cmd.Dir = w.worktree
	cmd.Env = append(os.Environ(), "FACTORY_STAGE_WORKER=1", "HERMES_HOME="+w.cfg.Home, "FACTORY_REPO="+w.cfg.Root, "FACTORY_PROGRESS="+w.cfg.Progress, "PATH="+w.cfg.Bin+string(os.PathListSeparator)+provision.WorkerPath(w.cfg.Root))
	cmd.Stdout, cmd.Stderr = out, out
	if err = cmd.Start(); err != nil {
		return 0, err
	}
	pid := cmd.Process.Pid
	_ = cmd.Process.Release()
	return pid, nil
}

func route(cfg config.Config, stage string) (string, string, string) {
	if stage == "coding" || reviewStage(stage) || stage == "spec-critique" {
		model := field(cfg.Raw["worker"], "astra_model")
		if model == "" {
			model = "gpt-6.3-astra"
		}
		return "codex", "openai-codex", model
	}
	return "strata", localProvider, localModel
}

var skillName = regexp.MustCompile(`^[a-z0-9][a-z0-9_-]{0,63}$`)
var safeName = regexp.MustCompile(`[^a-zA-Z0-9._-]`)
var workerTemplate = regexp.MustCompile(`(?ms)^\x60{3}factory-worker\n(.*?)\n\x60{3}$`)

func (e *engine) rootGit(args ...string) ([]byte, error) {
	return e.git(append([]string{"-C", e.cfg.Root}, args...)...)
}
func (e *engine) skills(stage string) ([]string, string, error) {
	names := stringList(obj(e.cfg.Raw["stage_skills"])[stage])
	expected := "factory-" + strings.TrimSuffix(stage, "-recheck")
	if len(names) == 0 || names[0] != expected {
		return nil, "", errors.New("missing stage skills")
	}
	names = append([]string{"software-factory"}, names...)
	tip, err := e.mergedConfig()
	if err != nil {
		return nil, "", err
	}
	return e.verifiedSkills(names, tip)
}
func (e *engine) mergedConfig() (string, error) {
	remote, err := e.rootGit("ls-remote", "--symref", "origin", "HEAD")
	fields := strings.Fields(string(remote))
	if err != nil || len(fields) != 5 || fields[0] != "ref:" || fields[1] != "refs/heads/main" || fields[2] != "HEAD" || !validOID(fields[3]) || fields[4] != "HEAD" {
		return "", errors.New("cannot establish remote default branch")
	}
	merged, err := e.rootGit("show", fields[3]+":config.yaml")
	local, readErr := os.ReadFile(filepath.Clean(e.cfg.File))
	if err != nil || readErr != nil || !bytes.Equal(bytes.ReplaceAll(local, []byte("\r\n"), []byte("\n")), merged) {
		return "", errors.New("unverified factory configuration")
	}
	return fields[3], nil
}
func (e *engine) verifiedSkills(names []string, tip string) ([]string, string, error) {
	var template string
	for n, name := range names {
		if !skillName.MatchString(name) || slices.Contains(names[:n], name) {
			return nil, "", errors.New("invalid or duplicate skill")
		}
		text, err := e.skill(name, tip)
		if err != nil {
			return nil, "", err
		}
		if n == 0 {
			parts := workerTemplate.FindAllStringSubmatch(text, -1)
			if len(parts) != 1 || strings.TrimSpace(parts[0][1]) == "" {
				return nil, "", errors.New("missing or ambiguous worker template")
			}
			template = parts[0][1]
		}
	}
	return names, template, nil
}
func (e *engine) skill(name, sha string) (string, error) {
	prefix := "skills/" + name
	dest := field(e.cfg.Raw["sync_surface"], prefix)
	path := filepath.Join(e.cfg.Home, prefix, "SKILL.md")
	resolved, err := filepath.EvalSymlinks(path)
	if dest == "" || field(e.cfg.Raw["paths"], dest) != "{hermes_home}/"+prefix || config.Redirected(path) || err != nil || !samePath(resolved, path) {
		return "", fmt.Errorf("unsafe installed skill %s", name)
	}
	data, err := os.ReadFile(filepath.Clean(path))
	merged, gitErr := e.rootGit("show", sha+":"+prefix+"/SKILL.md")
	if err != nil || gitErr != nil || !bytes.Equal(data, merged) {
		return "", fmt.Errorf("stale installed skill %s", name)
	}
	text := strings.ReplaceAll(string(data), "\r\n", "\n")
	front, _, ok := strings.Cut(text, "\n---\n")
	var meta row
	if !ok || !strings.HasPrefix(front, "---\n") || yaml.Unmarshal([]byte(front), &meta) != nil || meta["name"] != name {
		return "", fmt.Errorf("invalid skill name %s", name)
	}
	return text, nil
}

func (e *engine) worktree(path string) error {
	if !filepath.IsAbs(path) || e.cfg.Root == "" || config.Redirected(filepath.Dir(path)) || config.Redirected(path) {
		return errors.New("invalid worktree path")
	}
	if _, err := os.Lstat(path); errors.Is(err, os.ErrNotExist) {
		// Use the remote-tracking default, never a worker's current branch.
		if _, err = e.rootGit("worktree", "add", "--detach", path, "origin/main"); err != nil {
			return errors.New("worktree creation failed")
		}
	} else if err != nil {
		return err
	}
	return e.registeredWorktree(path)
}

func (e *engine) registeredWorktree(path string) error {
	raw, err := e.rootGit("worktree", "list", "--porcelain", "-z")
	if err != nil {
		return errors.New("cannot verify worktree registration")
	}
	for part := range strings.SplitSeq(string(raw), "\x00") {
		if p, ok := strings.CutPrefix(part, "worktree "); ok && samePath(filepath.Clean(p), filepath.Clean(path)) {
			return nil
		}
	}
	return errors.New("unregistered worktree preserved for inspection")
}

func (i *issue) guidance() string {
	for _, r := range slices.Backward(i.comments) {
		body := str(r["body"])
		sig := parseSignal(i.cfg.Raw, body)
		if sig.kind != "revise" && sig.kind != "rerun" && i.human(r) {
			runes := []rune(body)
			return string(runes[:min(len(runes), 1200)])
		}
	}
	return ""
}

// A CI repair and its retries share the original failed revision. Ordinary
// coding starts without a PR, and verification-only work uses verify_head.
func (i *issue) failedHead(job row) string {
	if job["action"] == fixCI {
		return str(job["head"])
	}
	if isRetry(str(job["action"])) {
		return str(i.entry["spawn_head"])
	}
	return ""
}

func (i *issue) deliveryContext(ctx row) {
	ctx["branch"], ctx["ci_quality"] = i.branch(), i.enrolled()
	target := i.deliveryRepo()
	if target == i.repo {
		return
	}
	ctx[prRepo] = target
	release := str(i.cfg.Raw["new_repo_ci_release"])
	if pin, err := workflow.Pin(i.cfg, target); err != nil || pin == workflow.GeneratedPin(release) {
		ctx["ci_release"] = release
	}
}

func (i *issue) context(job row, w worker, stage string) row {
	ctx := row{}
	for _, key := range []string{"project", "card", "title", "pr", "head", "approved_scope", "artifacts", "repair", "thread_ids"} {
		v := job[key]
		if v == nil {
			v = i.entry[key]
		}
		if v != nil {
			ctx[key] = v
		}
	}
	if i.repo == "" {
		return ctx
	}
	if w.scratch != "" {
		ctx["scratch"] = w.scratch
	}
	i.deliveryContext(ctx)
	if failed := i.failedHead(job); stage == "coding" && failed != "" {
		ctx["ci_failed_head"] = failed
	}
	if job["action"] == refreshCoding {
		delete(ctx, "repair")
		ctx[verifyHead] = job["head"]
	} else if stage == "coding" && isRetry(str(job["action"])) && i.entry[verifyHead] != nil {
		ctx[verifyHead] = i.entry[verifyHead]
	}
	path := filepath.Join(w.worktree, "docs", "specs", fmt.Sprintf("issue-%d.md", i.num))
	if _, err := draft(w.worktree, strconv.Itoa(i.num)); err == nil {
		ctx["spec"] = filepath.ToSlash(path)
	}
	if val := str(i.entry["spec_comment"]); val != "" {
		ctx["spec_comment"] = val
	}
	if stage == "spec" || stage == "triage" {
		i.addProposal(ctx, job)
	}
	return ctx
}

func (i *issue) addProposal(ctx, job row) {
	approval := obj(obj(job["approval_meta"])["triage"])
	at := timeOf(approval["ts"])
	signalID := i.sig.id
	if !at.IsZero() {
		signalID = 0
	}
	if id := i.proposalID(time.Time{}, at, signalID); id > 0 {
		ctx["triage_comment"] = fmt.Sprintf("%s#issuecomment-%d", i.key, id)
		if !at.IsZero() {
			ctx["triage_approval"] = approval
		}
	}
}

func (i *issue) prompt(template string, job row, w worker, stage string, n int) string {
	name, _, _ := route(i.cfg, stage)
	context, _ := json.Marshal(i.context(job, w, stage))
	action := str(job["action"])
	values := map[string]string{"key": i.key, "stage": stage, "attempt": strconv.Itoa(n), "worker": name, "worktree": filepath.ToSlash(w.worktree), "context": string(context), "guidance": i.guidance()}
	retry := isRetry(action) && i.entry["stage"] == stage
	if i.entry["revise_stage"] == stage && i.entry["revise_consumed"] != true && (action == "revise-"+stage || retry && number(i.entry["revise_attempt"]) > 0) {
		values["revision"] = str(i.entry["revise_notes"])
	} else if action == "rerun-"+stage || retry && i.entry["rerun_stage"] == stage {
		values["scope"] = str(i.entry["scope"])
	}
	return substitute(template, values)
}

var placeholder = regexp.MustCompile(`\{([a-z_]+)\}`)

func substitute(template string, values map[string]string) string {
	var lines []string
	for line := range strings.SplitSeq(template, "\n") {
		omit := false
		result := placeholder.ReplaceAllStringFunc(line, func(key string) string {
			v := values[key[1:len(key)-1]]
			if v == "" {
				omit = true
			}
			return v
		})
		if !omit {
			lines = append(lines, result)
		}
	}
	return strings.Join(lines, "\n")
}

func (i *issue) launchTarget(stage string) (string, error) {
	if stage != "adversary" && stage != "review-recheck" {
		return "", nil
	}
	root := "repos/" + i.deliveryRepo() + "/git/ref/heads/" + i.branch()
	ref, err := i.read("api", root)
	head := field(ref["object"], "sha")
	if err != nil || !validOID(head) || i.pr == nil || head != i.pr.head {
		return "", errors.New("branch changed before launch")
	}
	old := str(i.entry["spawn_head"])
	if old != "" && old != head {
		err = i.descendant(old, head)
	}
	return head, err
}

// A manual handoff verifies packages but cannot install them. Have the
// enabled tick prepare them before offering the handoff to the orchestrator.
func (i *issue) prepareHandoff() error {
	if !i.cfg.Installed || !handoff(i.action) || !i.free(i.entry) {
		return nil
	}
	return i.checkWorkerTools(stageFor(i.action))
}

var errLocalBusy = errors.New("waiting for local model capacity")

func (e *engine) localBusy(stage string) bool {
	slots := number(obj(e.cfg.Raw["worker"])["local_parallelism"])
	if slots <= 0 || stage != "triage" && stage != "spec" {
		return false
	}
	for _, entry := range e.ledger {
		// Once collected, this PID can belong to an unrelated process.
		if entry["run_out"] != nil && entry["collected_out"] == entry["run_out"] {
			continue
		}
		if entry["provider"] == localProvider && !e.free(entry) {
			slots--
			if slots == 0 {
				return true
			}
		}
	}
	return false
}

func (e *engine) launch(job row) error {
	key, a := str(job["key"]), str(job["action"])
	stage := stageFor(a)
	if !validStage(stage) || !e.free(e.ledger[key]) {
		return errors.New("unknown stage or surviving process")
	}
	if e.localBusy(stage) {
		job["wait"] = waitLocalCapacity
		e.lines = append(e.lines, key+" "+stage+" waiting-local")
		return errLocalBusy
	}
	clear(e.members)
	i, err := e.revalidate(job)
	if err != nil {
		return err
	}
	if job["operator"] != nil && obj(job["operator"]) != nil && !e.operator(field(job["operator"], "actor")) {
		return errors.New("operator membership changed")
	}
	if slot := field(e.cfg.Raw["working_labels"], stage); slot != "" && slot != working+stage {
		return errors.New("invalid working label")
	}
	skills, template, err := e.skills(stage)
	if err != nil {
		return err
	}
	name, provider, model := route(e.cfg, stage)
	if provider == localProvider && install.CheckStrata(e.cfg) != nil {
		return errors.New("unsafe or unavailable local model")
	}
	if err = e.collect(key, i.entry); err != nil {
		return err
	}
	if !e.free(i.entry) {
		return errors.New("worker still active")
	}
	if err := i.checkWorkerTools(stage); err != nil {
		return err
	}
	return i.start(job, worker{cfg: e.cfg, skills: skills, provider: provider, model: model}, template, name)
}

func (i *issue) checkWorkerTools(stage string) error {
	if stage == "coding" || reviewStage(stage) {
		return provision.ForRepository(i.cfg, i.deliveryRepo())
	}
	return nil
}

func (i *issue) start(job row, w worker, template, name string) error {
	a := str(job["action"])
	stage := stageFor(a)
	n := attempt(i.entry, stage) + 1
	safe := safeName.ReplaceAllString(i.key, "-")
	base := fmt.Sprintf("%s-%s-%d", safe, stage, n)
	w.worktree = filepath.Join(i.cfg.Runs, "wt-"+safe)
	w.output = filepath.Join(i.cfg.Runs, base+".out")
	w.prompt = filepath.Join(i.cfg.State, base+".prompt")
	if err := os.MkdirAll(i.cfg.Runs, 0700); err != nil {
		return err
	}
	if err := i.worktree(w.worktree); err != nil {
		return err
	}
	head, err := i.launchTarget(stage)
	if err != nil {
		return err
	}
	var pid int
	if i.repo != "" {
		if err = w.prepareScratch(stage, n); err != nil {
			return err
		}
		defer func() {
			if pid == 0 {
				_ = removeEmptyScratch(filepath.Join(w.worktree, w.scratch), w.scratchID)
			}
		}()
	}
	if err = config.WriteFile(w.prompt, []byte(i.prompt(template, job, w, stage, n))); err != nil {
		return err
	}
	fresh := i.repo != "" && !isRetry(a)
	if fresh {
		if err = i.add(working + stage); err != nil {
			return err
		}
	}
	started := now()
	pid, err = i.spawn(w)
	if err != nil {
		if fresh && i.free(i.entry) {
			_ = i.drop(working + stage)
		}
		return err
	}
	i.record(job, w, name, n, pid, started, head)
	if err = i.save(); err != nil {
		return err
	}
	return i.pruneAfter(job)
}

func (i *issue) record(job row, w worker, name string, n, pid int, started, head string) {
	stage := stageFor(str(job["action"]))
	entry := i.entry
	delete(entry, "windows_pids")
	delete(entry, "pid_state")
	i.recordChange(job, started)
	if entry["blocker_stage"] != stage {
		clearHistory(entry)
	}
	if job["action"] == "rerun-"+stage {
		entry["rerun_stage"] = stage
		delete(entry, "revise_attempt")
	}
	if stage == "spec" {
		entry["spec_local"] = true
	}
	if stage == "coding" {
		head = i.failedHead(job)
		delete(entry, "review_runs")
		delete(entry, "pr")
	}
	if stage == "review" {
		delete(obj(entry["review_runs"]), "adversary")
	}
	if stage == "coding" || reviewStage(stage) {
		sub(entry, "review_runs")[stage] = row{"started": started, "pr": job["pr"], "head": job["head"]}
		delete(entry, "ready_head")
	}
	if number(job["pr"]) > 0 {
		entry["pr"] = job["pr"]
	}
	entry["run_actions"] = i.spawnActions(stage)
	if i.repo != "" {
		entry["branch"], entry["lock"] = i.branch(), working+stage
		entry["scratch"], entry["scratch_id"] = w.scratch, w.scratchID
	}
	if stage == "review-recheck" {
		for _, id := range stringList(job["thread_ids"]) {
			rounds := sub(entry, "finding_rounds")
			rounds[id] = number(rounds[id]) + 1
		}
	}
	maps.Copy(entry, row{"key": i.key, "stage": stage, "phase": stage + inFlight, "pid": pid, "attempt_pids": row{fmt.Sprintf("%s-%d", stage, n): pid},
		stage + "_attempt": n, strings.ReplaceAll(stage, "-", "_") + "_attempt": n,
		"worker": name, "provider": w.provider, "model": w.model, "worktree": filepath.ToSlash(w.worktree), "worktree_repo": filepath.ToSlash(i.cfg.Root),
		"spawn_repo": i.repo, "spawn_head": head, "run_out": filepath.ToSlash(w.output), "run_started_at": started, "thread_ids": job["thread_ids"]})
	i.ledger[i.key] = entry
	_ = i.log(row{"kind": "spawn", "status": "ok", "item": i.key, "stage": stage, "worker": name, "provider": w.provider, "model": w.model,
		"attempt": n, "skills": w.skills[1:], "worktree": entry["worktree"], "approved_by": field(job["operator"], "actor"), "approved_at": field(job["operator"], "ts"), "note": fmt.Sprintf("detached attempt %d, pid %d", n, pid)})
}
func (i *issue) spawnActions(stage string) []string {
	actions := []string{}
	for _, gate := range slices.Sorted(maps.Keys(i.meta)) {
		actions = append(actions, "gate:approve-"+gate)
	}
	if i.sig.id > 0 {
		actions = append(actions, "gate:"+strconv.Itoa(i.sig.id))
	}
	if i.repo != "" && !isRetry(i.action) {
		actions = append(actions, "label-add:"+working+stage)
	}
	return actions
}
func clearHistory(entry row) {
	for _, key := range []string{"blocker_stage", "blocker_attempt", "blocker_ids", "blocker_repeat"} {
		delete(entry, key)
	}
}
func (i *issue) pruneAfter(job row) error {
	protect := stringList(i.cfg.Raw["keep_labels"])
	var labels []string
	for _, l := range stringList(job["prune"]) {
		if l != "" && !slices.Contains(protect, l) && !strings.HasPrefix(l, "complexity-") && !strings.HasPrefix(l, working) && slices.Contains(i.labels, l) {
			labels = append(labels, l)
		}
	}
	if slices.Contains(i.labels, reviewLabel) && slices.Contains(i.labels, ready) && (reviewStage(stageFor(i.action)) || stageFor(i.action) == "coding") {
		labels = append(labels, ready)
	}
	if len(labels) == 0 {
		return nil
	}
	if err := i.drop(labels...); err != nil {
		return err
	}
	i.entry["labels_pruned"] = labels
	return i.save()
}
