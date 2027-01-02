// Package scan implements a single serialized Software Factory tick or handoff.
// The ledger is an open JSON document. Unknown fields belong to other commands
// and must survive a tick, even during a rolling upgrade.
package scan

import (
	"bytes"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"maps"
	"math"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"

	"software-factory/config"
	"software-factory/progress"
	"software-factory/spawn"
)

type row = map[string]any
type command func(...string) ([]byte, error)

type engine struct {
	cfg        config.Config
	gh, git    command
	graphql    func(string, row) (row, error)
	probe      func(int) string
	spawn      func(worker) (int, error)
	members    map[string]bool
	ledger     map[string]row
	watched    []string
	incomplete bool
	monitor    bool
	lines      []string
	work       []row
	errs       int
}

func Run(cfg config.Config, args []string) error {
	if len(args) == 2 && args[0] == "--verify-triage" {
		return verifyTriage(args[1], os.Stdin)
	}
	if len(args) == 2 && (args[0] == "--verify-spec" || args[0] == "--critique-spec") {
		return specCommand(cfg, args)
	}
	e := &engine{cfg: cfg, gh: ghCommand, git: gitCommand, probe: probePID, spawn: startWorker, members: map[string]bool{}}
	if cfg.Installed && slices.Equal(args, []string{"--monitor"}) {
		e.monitor = true
		args = nil
	}
	if len(args) != 0 && (len(args) != 3 || args[0] != "--launch-pending") {
		return errors.New("expected installed --monitor or --launch-pending KEY ACTION")
	}
	if os.Getenv("FACTORY_STAGE_WORKER") != "" || os.Getenv("GITHUB_ACTIONS") != "" {
		return errors.New("only the control plane may run the monitor")
	}
	if err := os.MkdirAll(cfg.State, 0700); err != nil {
		return err
	}
	return e.runLocked(args)
}

func (e *engine) runLocked(args []string) error {
	var wait time.Duration
	if len(args) > 0 {
		wait = handoffWait(e.cfg.Raw["handoff_lock_wait_seconds"])
	}
	err := config.WithLock(filepath.Join(e.cfg.State, "scan.lock"), wait, func() error {
		if err := e.load(); err != nil {
			return err
		}
		if len(args) > 0 {
			return e.pending(args[1], args[2])
		}
		return e.tick()
	})
	if len(args) > 0 && errors.Is(err, config.ErrLocked) {
		return fmt.Errorf("HANDOFF-FAILED %w", err)
	}
	return err
}

func handoffWait(v any) time.Duration {
	n, err := strconv.ParseFloat(fmt.Sprint(v), 64)
	if err != nil || n < 0 || math.IsNaN(n) {
		return 10 * time.Second
	}
	return time.Duration(min(120, n) * float64(time.Second))
}

func ghCommand(args ...string) ([]byte, error) {
	if len(args) == 0 || !slices.Contains([]string{"api", "repo", "pr", "issue"}, args[0]) {
		return nil, errors.New("unsupported GitHub command")
	}
	cmd := spawn.NoConsole(exec.Command("gh"))
	cmd.Args = append(cmd.Args, args...)
	data, err := cmd.Output()
	var failed *exec.ExitError
	if errors.As(err, &failed) && len(data) == 0 {
		return failed.Stderr, err
	}
	return data, err
}
func gitCommand(args ...string) ([]byte, error) {
	cmd := spawn.NoConsole(exec.Command("git", "--no-replace-objects"))
	cmd.Args = append(cmd.Args, args...)
	cmd.Env = append(os.Environ(), "GIT_TERMINAL_PROMPT=0", "GCM_INTERACTIVE=never")
	return cmd.Output()
}

func decode(data []byte, out any) error {
	d := json.NewDecoder(bytes.NewReader(data))
	d.UseNumber()
	if err := d.Decode(out); err != nil {
		return err
	}
	if d.Decode(new(any)) != io.EOF {
		return errors.New("unexpected trailing data")
	}
	return nil
}

func (e *engine) load() error {
	e.ledger = map[string]row{}
	data, err := os.ReadFile(e.cfg.Ledger)
	if errors.Is(err, os.ErrNotExist) {
		return nil
	}
	if err != nil {
		return err
	}
	if decode(data, &e.ledger) != nil || e.ledger == nil {
		return errors.New("malformed ledger, preserving previous state")
	}
	for k, v := range e.ledger {
		if v == nil || (!issueKey.MatchString(k) && !projectKey.MatchString(k)) {
			return fmt.Errorf("invalid ledger entry %q", k)
		}
	}
	return nil
}

func (e *engine) save() error { return config.WriteJSON(e.cfg.Ledger, e.ledger) }
func (e *engine) log(event row) error {
	if event["ts"] == nil {
		event["ts"] = now()
	}
	return progress.Append(e.cfg, event)
}
func (e *engine) problem(msg string) {
	e.lines = append(e.lines, "SCAN-ERROR "+msg)
	e.errs++
}

func (e *engine) tick() error {
	e.work = []row{}
	repos := e.repositories()
	e.watched, e.incomplete = repos, e.errs != 0
	e.lines = append(e.lines, fmt.Sprintf("REPOS %d", len(repos)))
	for _, repo := range repos {
		e.scanRepo(repo)
	}
	for key, entry := range e.ledger {
		if err := e.collect(key, entry); err != nil {
			e.problem(key + " summary unavailable")
		}
	}
	// Persist gate decisions before dispatch so a failed attempt cannot lose the
	// operator signal or authorize work on a different revision.
	if err := e.save(); err != nil {
		return err
	}
	spawned, merges := e.dispatch()
	// Read labels after dispatch, including fresh worker locks and closures.
	// This also queues draft cards for the same verified handoff as issues.
	if err := e.projects(true); err != nil {
		e.problem("projects " + err.Error())
	}
	e.work = slices.DeleteFunc(e.work, func(job row) bool { return job["action"] == abortAction })
	popped := e.purge(repos, merges)
	if err := e.save(); err != nil {
		return err
	}
	state := row{"work": e.work, "spawned": spawned, "merges": merges, "popped": popped, "capped": []row{}, "worktree_cleaned": []string{}}
	if err := config.WriteJSON(e.pendingPath(), state); err != nil {
		return err
	}
	if e.monitor {
		e.launchReady()
	}
	slices.Sort(e.lines)
	digest := strings.Join(e.lines, "\n")
	if err := e.log(row{"kind": "tick", "repos": len(repos), "actionable": len(e.work), "errors": e.errs, "digest_sha": fmt.Sprintf("%x", sha256.Sum256([]byte(digest)))[:12]}); err != nil {
		return err
	}
	if e.monitor {
		line, err := e.monitorResult(merges)
		if err != nil {
			return err
		}
		digest = line
	}
	if digest != "" {
		fmt.Println(digest)
	}
	return nil
}

func (e *engine) scanRepo(repo string) {
	issues, err := e.pages("repos/" + repo + "/issues")
	if err != nil {
		e.problem(repo + " issue list unavailable")
		return
	}
	open := map[string]bool{}
	for _, raw := range issues {
		if raw["pull_request"] != nil || raw["state"] != "open" {
			continue
		}
		item, err := e.issue(repo, raw)
		if err != nil {
			e.problem(repo + " invalid issue data")
			continue
		}
		open[item.key] = true
		if item.entry["landing"] != nil {
			continue
		}
		delete(item.entry, abortPending)
		if err = item.plan(false); errors.Is(err, errUnaccepted) {
			continue
		} else if err != nil {
			e.problem(item.key + " " + err.Error())
			continue
		}
		item.enqueue()
	}
	e.recoverTracked(repo, open)
}

func (e *engine) recoverTracked(repo string, open map[string]bool) {
	for _, key := range slices.Sorted(maps.Keys(e.ledger)) {
		if !strings.HasPrefix(key, repo+"#") {
			continue
		}
		if e.ledger[key]["landing"] != nil {
			e.recoverLanding(key)
		} else if !open[key] && e.ledger[key]["phase"] != "terminal" {
			e.closedAbort(key)
		}
	}
}

func (e *engine) dispatch() ([]row, []row) {
	spawned, merges := []row{}, []row{}
	for _, work := range e.work {
		a := str(work["action"])
		switch {
		case a == abortAction:
			e.result(work, abortAction, e.abort(work))
		case work["wait"] == waitWorkerExit: // Replan after the previous worker exits.
		case handoff(a): // Revalidate after persisting the complete pending queue.
		case a == mergeAction || a == "resume-landing":
			merges = append(merges, e.result(work, "merge", e.merge(work)))
		case stageFor(a) != "" && !strings.HasPrefix(a, "collect-"):
			if err := e.launch(work); !errors.Is(err, errLocalBusy) {
				spawned = append(spawned, e.result(work, "spawn", err))
			}
		}
	}
	return spawned, merges
}

func (e *engine) result(work row, kind string, err error) row {
	msg := "ok"
	if err != nil {
		e.problem(str(work["key"]) + " " + kind + " failed")
		msg = progress.Sanitize(err.Error(), 240)
		fmt.Fprintf(os.Stderr, "%s %s %s\n", kind, work["key"], msg)
		_ = e.log(row{"kind": kind, "item": work["key"], "stage": work["stage"], "status": "fail", "worker": "none", "error": msg})
	}
	return row{"key": work["key"], "ok": err == nil, "msg": msg}
}

func str(v any) string             { s, _ := v.(string); return s }
func obj(v any) row                { m, _ := v.(row); return m }
func field(v any, k string) string { return str(obj(v)[k]) }
func sub(m row, k string) row {
	if obj(m[k]) == nil {
		m[k] = row{}
	}
	return obj(m[k])
}
func number(v any) int {
	switch n := v.(type) {
	case int:
		return n
	case json.Number:
		i, _ := strconv.Atoi(n.String())
		return i
	case float64:
		if float64(int(n)) == n {
			return int(n)
		}
	}
	return 0
}
func stringList(v any) []string {
	if list, ok := v.([]string); ok {
		return list
	}
	values, _ := v.([]any)
	var out []string
	for _, item := range values {
		out = append(out, str(item))
	}
	return out
}
func timeOf(v any) time.Time { t, _ := time.Parse(time.RFC3339Nano, str(v)); return t }
func now() string            { return time.Now().UTC().Format(time.RFC3339Nano) }
func workerLogin(cfg config.Config) string {
	login := str(cfg.Raw["worker_login"])
	if login == "" {
		login = str(cfg.Raw["gate_owner"])
	}
	return login
}
func authored(r row, login string) bool {
	user := field(r["user"], "login")
	if r["user"] == nil {
		user = field(r["author"], "login")
	}
	return login != "" && strings.EqualFold(login, user)
}
func validOID(sha string) bool { return oid.MatchString(sha) && sha != strings.Repeat("0", 40) }

var (
	oid        = regexp.MustCompile("^[a-f0-9]{40}$")
	issueKey   = regexp.MustCompile(`^([a-zA-Z0-9_-]+/[a-zA-Z0-9_][a-zA-Z0-9_.-]*)#([1-9][0-9]*)$`)
	projectKey = regexp.MustCompile(`^project:[a-zA-Z0-9_-]+/[1-9][0-9]*/card/[a-zA-Z0-9_-]+$`)
)
