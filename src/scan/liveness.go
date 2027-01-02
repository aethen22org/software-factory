package scan

import (
	"errors"
	"fmt"
	"maps"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"time"

	"software-factory/config"
	"software-factory/progress"
)

const (
	alive   = "alive"
	dead    = "dead"
	unknown = "unknown"
)

func pids(entry row) []int {
	ids := map[int]bool{}
	if entry["pid"] != nil {
		ids[number(entry["pid"])] = true
	}
	if raw := entry["attempt_pids"]; raw != nil && obj(raw) == nil {
		ids[0] = true
	}
	for _, pid := range obj(entry["attempt_pids"]) {
		ids[number(pid)] = true
	}
	if raw := entry["windows_pids"]; raw != nil {
		children, ok := raw.([]any)
		if !ok {
			ids[0] = true
		}
		for _, pid := range children {
			ids[number(pid)] = true
		}
	}
	return slices.Sorted(maps.Keys(ids))
}
func (e *engine) free(entry row) bool {
	return e.workerState(entry) == dead
}

// Only known live processes justify waiting quietly. An unverifiable PID
// must still block a launch and surface the original error.
func (e *engine) workerState(entry row) string {
	// A released, collected attempt already passed the process-tree check.
	// The OS can reuse those PIDs. A new launch clears pid_state and sets run_out.
	if entry["lock"] == nil && entry["pid_state"] == dead && str(entry["run_out"]) != "" &&
		entry["collected_out"] == entry["run_out"] && progress.Finished(e.safeOutput(entry)) {
		return dead
	}
	state := dead
	for _, pid := range pids(entry) {
		if pid <= 0 {
			return unknown
		}
		switch e.probe(pid) {
		case dead:
		case alive:
			state = alive
		default:
			return unknown
		}
	}
	return state
}
func (i *issue) liveness(stage string) string {
	ids := pids(i.entry)
	if len(ids) == 0 {
		return unknown
	}
	states := map[int]string{}
	state := dead
	for _, pid := range ids {
		st := i.probe(pid)
		states[pid] = st
		if st == alive {
			state = alive
		} else if st != dead && state != alive {
			state = unknown
		}
	}
	if i.entry["pid_state"] != state {
		i.entry["pid_state"] = state
		_ = i.log(row{"kind": "liveness", "item": i.key, "stage": stage, "pid": i.entry["pid"], "state": state})
	}
	i.detectDuplicates(stage, states)
	return state
}

func (i *issue) detectDuplicates(stage string, states map[int]string) {
	live := map[int]int{}
	for name, pid := range obj(i.entry["attempt_pids"]) {
		suffix, ok := strings.CutPrefix(name, stage+"-")
		n, err := strconv.Atoi(suffix)
		if ok && err == nil && n > 0 && states[number(pid)] != dead {
			live[n] = number(pid)
		}
	}
	if pid := number(i.entry["pid"]); pid > 0 && states[pid] != dead {
		live[attempt(i.entry, stage)] = pid
	}
	if len(live) < 2 {
		return
	}
	distinct := slices.Compact(slices.Sorted(maps.Values(live)))
	if len(distinct) < 2 {
		return
	}
	count := number(i.entry["duplicate_count"]) + 1
	old := live[slices.Min(slices.Collect(maps.Keys(live)))]
	i.entry["duplicate_count"], i.entry["duplicate_stage"], i.entry["duplicate_pid"] = count, stage, old
	_ = i.log(row{"kind": "duplicate", "item": i.key, "stage": stage, "count": count, "duplicate_pid": old})
	if count >= 2 {
		_ = i.add(escalated)
	}
}

func (e *engine) safeOutput(entry row) string {
	path := filepath.Clean(str(entry["run_out"]))
	if filepath.Dir(path) != filepath.Clean(e.cfg.Runs) || !strings.HasSuffix(path, ".out") || config.Redirected(path) {
		return ""
	}
	return path
}
func (e *engine) collect(key string, entry row) error {
	stage := str(entry["stage"])
	out := e.safeOutput(entry)
	if !validStage(stage) || out == "" || entry["collected_out"] == entry["run_out"] || !e.free(entry) || !progress.Finished(out) {
		return nil
	}
	actions := stringList(entry["run_actions"])
	if pr := number(entry["pr"]); pr > 0 {
		actions = append(actions, "pr:"+strconv.Itoa(pr))
	}
	event := row{"kind": "worker-summary", "item": key, "stage": stage, "worker": entry["worker"], "attempt": attempt(entry, stage), "actions": actions, "ts": now()}
	for _, k := range []string{"provider", "model"} {
		if entry[k] != nil {
			event[k] = entry[k]
		}
	}
	if err := progress.AppendTranscript(e.cfg, event, out); err != nil {
		return err
	}
	entry["collected_out"] = entry["run_out"]
	return nil
}
func (i *issue) forged() []string {
	start, end := timeOf(i.entry["run_started_at"]), time.Now()
	last := latestBot(i.comments)
	if start.IsZero() || last.IsZero() {
		return nil
	}
	if info, err := os.Stat(i.safeOutput(i.entry)); err == nil {
		end = info.ModTime()
	}
	gates := slices.Collect(maps.Values(i.gates()))
	forged := map[string]bool{}
	for _, event := range i.events {
		label, at := field(event["label"], "name"), timestamp(event)
		if event["event"] == "labeled" && slices.Contains(gates, label) && !at.Before(start) && !at.After(end) && !at.After(last) {
			forged[label] = true
		}
	}
	return slices.Sorted(maps.Keys(forged))
}

func (i *issue) pause(stage string, extra ...string) error {
	if err := i.add(escalated); err != nil {
		return err
	}
	if err := i.drop(append(extra, working+stage)...); err != nil {
		return err
	}
	i.entry["phase"], i.entry["lock"] = "escalated", nil
	return nil
}
func (i *issue) running(stage string) error {
	if !validStage(stage) {
		return errors.New("unknown working label")
	}
	state := i.liveness(stage)
	if forged := i.forged(); len(forged) > 0 {
		if err := i.pause(stage, forged...); err != nil {
			return err
		}
		i.action = "forge-" + stage
		_ = i.post("The worker applied "+strings.Join(forged, ", ")+" during its own run. Removed the approvals and escalated to an operator.", ping)
		return i.log(row{"kind": "stage", "item": i.key, "stage": stage, "status": "escalated", "worker": "none", "error": "self-approval"})
	}
	if state != dead || i.entry["head_rewrite"] != nil {
		return nil
	}
	return i.deadWorker(stage)
}
func (i *issue) deadWorker(stage string) error {
	started := timeOf(i.entry["run_started_at"])
	if started.IsZero() || started.After(time.Now()) || i.entry["stage"] != stage {
		return errors.New("unverified worker identity")
	}
	finished := progress.Finished(i.safeOutput(i.entry))
	ciCoding := stage == "coding" && i.enrolled()
	delivered := false
	if finished || ciCoding {
		var err error
		delivered, err = i.delivered(stage)
		if err != nil {
			return err
		}
		if i.pr != nil && len(i.pr.current.blockers) > 0 {
			return i.blocker(stage, i.pr.current.blockers)
		}
	}
	if delivered {
		return i.finish(stage, ciCoding)
	}
	if !i.retryTarget(stage) {
		return errors.New("retry target or operator authorization changed")
	}
	prefix := "orphan-"
	if finished {
		prefix = "empty-"
	}
	i.action = prefix + stage + "->respawn"
	if reviewStage(stage) {
		return i.qualify()
	}
	return nil
}
func (i *issue) finish(stage string, ciCoding bool) error {
	if ciCoding {
		others := slices.DeleteFunc(slices.Clone(i.labels), func(l string) bool { return l == working+"coding" })
		if phase(append(others, reviewLabel)) != "review" {
			return nil
		}
		if err := i.add(reviewLabel); err != nil {
			return err
		}
	}
	if err := i.finishLabels(stage); err != nil {
		return err
	}
	// A stale GitHub read can repeat the label repair after we released it.
	held := i.entry["lock"] == working+stage
	i.entry["phase"], i.entry["lock"] = phase(i.labels), nil
	i.action = "collect-" + stage
	i.rememberProof(stage)
	if held {
		i.retireScratch(stage)
	}
	if held && (stage == "triage" || stage == "spec") {
		return i.log(row{"kind": "stage", "item": i.key, "stage": stage, "status": "ok",
			"worker": i.entry["worker"], "attempt": attempt(i.entry, stage)})
	}
	return nil
}

// A retry cannot grant permission to edit another file.
func needsScopeApproval(blockers map[string]string) bool {
	for _, reason := range blockers {
		if path, ok := strings.CutPrefix(reason, "expand approved scope to "); ok && strings.TrimSpace(path) != "" {
			return true
		}
	}
	return false
}

func (i *issue) blocker(stage string, blockers map[string]string) error {
	n := attempt(i.entry, stage)
	ids := slices.Sorted(maps.Keys(blockers))
	last := number(i.entry["blocker_attempt"])
	if i.entry["blocker_stage"] != stage {
		last = 0
	}
	if last != n {
		notes := []string{}
		for _, id := range ids {
			notes = append(notes, blockers[id])
		}
		event := row{"kind": "blocker", "status": "blocked", "item": i.key, "stage": stage, "attempt": n, "blocker_ids": ids, "worker": "none", "note": progress.Sanitize(strings.Join(notes, "; "), 1000)}
		if err := i.log(event); err != nil {
			return err
		}
		repeated := last == n-1 && slices.Equal(stringList(i.entry["blocker_ids"]), ids)
		maps.Copy(i.entry, row{"blocker_stage": stage, "blocker_attempt": n, "blocker_ids": ids, "blocker_repeat": repeated})
	}
	repeat := i.entry["blocker_repeat"] == true && slices.Equal(stringList(i.entry["blocker_ids"]), ids)
	if reviewStage(stage) && !repeat && !needsScopeApproval(blockers) {
		i.action = "empty-" + stage + "->respawn"
		return i.qualify()
	}
	if !i.free(i.entry) {
		return nil
	}
	if err := i.pause(stage); err != nil {
		return err
	}
	i.entry["blocker_escalation"] = i.sig.id
	i.action = "blocked"
	return i.log(row{"kind": "escalated", "item": i.key, "stage": stage, "attempt": n, "status": "escalated", "blocker_ids": ids, "worker": "none"})
}

func (e *engine) purge(repos []string, merges []row) []string {
	popped := []string{}
	// In current configurations daily cleanup owns all retirement.
	if e.cfg.Raw["cleanup_mode"] != "off" {
		return popped
	}
	for _, key := range slices.Sorted(maps.Keys(e.ledger)) {
		parts := issueKey.FindStringSubmatch(key)
		if parts == nil || !slices.Contains(repos, parts[1]) || slices.ContainsFunc(merges, func(m row) bool { return m["key"] == key }) {
			continue
		}
		v := e.ledger[key]
		if !e.retirable(v) {
			continue
		}
		i, err := e.current(key)
		if err != nil || i.raw["state"] != "closed" || strings.HasSuffix(phase(i.labels), inFlight) {
			continue
		}
		delete(e.ledger, key)
		popped = append(popped, key)
		_ = e.log(row{"kind": "ledger-purge", "item": key, "stage": v["stage"], "status": "ok", "worker": "none", "note": fmt.Sprintf("closed issue, phase=%s", v["phase"])})
	}
	return popped
}
func (e *engine) retirable(v row) bool {
	if v["landing"] != nil || str(v["lock"]) != "" || number(v["duplicate_count"]) > 0 || v["duplicate_pid"] != nil {
		return false
	}
	if v["phase"] != "blocked" && (v["phase"] != "terminal" || !validOID(str(v["merge_sha"]))) {
		return false
	}
	if v["run_out"] != nil && (v["run_out"] != v["collected_out"] || !progress.Finished(e.safeOutput(v))) {
		return false
	}
	return e.free(v)
}
