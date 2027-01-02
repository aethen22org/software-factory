package scan

import (
	"errors"
	"fmt"
	"maps"
	"slices"
	"strconv"
	"strings"
	"time"
)

const (
	awaitTriage    = "await-triage-approval"
	awaitSpec      = "await-spec-approval"
	queued         = "factory:queued"
	waiting        = "factory:waiting-acceptance"
	awaiting       = "factory:awaiting-approval"
	specApproval   = "factory:spec-approval"
	escalated      = "factory:escalated"
	reviewLabel    = "factory:review"
	ready          = "factory:ready-to-merge"
	working        = "factory:working-"
	done           = "factory:done"
	abortAction    = "abort"
	inFlight       = "-in-flight"
	none           = "none"
	mergeAction    = "approve-merge->merge"
	toSpec         = "approve-triage->spec"
	toCoding       = "approve-spec->coding"
	fixCI          = "ci-failed->coding"
	refreshCoding  = "changed-head->verify-coding"
	toReview       = "coding-delivered->review"
	toAdversary    = "review-delivered->adversary"
	toRecheck      = "adversary-delivered->recheck-review"
	newRepo        = "triage-new-repo"
	repairRequired = "repair-required"

	waitWorkerExit    = "worker-exit"
	waitLocalCapacity = "local-capacity"
)

func phase(labels []string) string {
	for _, l := range labels {
		if stage, ok := strings.CutPrefix(l, working); ok {
			return stage + inFlight
		}
	}
	for _, p := range [][2]string{{done, "terminal"}, {"factory:blocked", "terminal"}, {escalated, "escalated"}, {ready, "await-merge"}, {reviewLabel, "review"}, {"factory:coding", "coding"}, {specApproval, awaitSpec}, {"factory:spec", "spec"}, {awaiting, awaitTriage}, {"factory:triage", "triage"}, {waiting, "await-owner-acceptance"}, {queued, "queued"}} {
		if slices.Contains(labels, p[0]) {
			return p[1]
		}
	}
	return "untracked"
}
func reviewStage(stage string) bool {
	return stage == "review" || stage == "adversary" || stage == "review-recheck"
}
func validStage(stage string) bool {
	return stage == "triage" || stage == "spec" || stage == "coding" || reviewStage(stage)
}
func handoff(a string) bool {
	return slices.Contains([]string{newRepo, "revise-triage", "revise-spec", toReview, toAdversary, refreshCoding}, a)
}
func isRetry(a string) bool { return strings.HasPrefix(a, "orphan-") || strings.HasPrefix(a, "empty-") }
func stageFor(action string) string {
	switch action {
	case newRepo, "start-triage", "kickoff->triage", "revise-triage":
		return "triage"
	case toSpec, "revise-spec":
		return "spec"
	case toCoding, refreshCoding, fixCI:
		return "coding"
	case toReview:
		return "review"
	case toAdversary:
		return "adversary"
	case toRecheck:
		return "review-recheck"
	}
	for _, p := range []string{"orphan-", "empty-", "collect-", "rerun-"} {
		if s, ok := strings.CutPrefix(action, p); ok {
			stage, _, _ := strings.Cut(s, "->")
			if validStage(stage) {
				return stage
			}
		}
	}
	return ""
}
func attempt(entry row, stage string) int {
	for _, name := range []string{stage, strings.ReplaceAll(stage, "-", "_")} {
		if n := entry[name+"_attempt"]; n != nil {
			return number(n)
		}
	}
	if entry["stage"] == stage || entry["stage"] == nil && entry["lock"] == working+stage {
		return number(entry["run_attempt"])
	}
	return 0
}

var errUnaccepted = errors.New("waiting for operator acceptance")

func (i *issue) intake(readOnly bool) error {
	// A public issue is a suggestion until an operator accepts it. A recorded
	// launch keeps later stages independent of the original kickoff comment.
	needsKickoff := !validStage(str(i.entry["stage"])) && !i.operator(i.author)
	if needsKickoff && i.raw["comments"] != nil && number(i.raw["comments"]) == 0 && !slices.Contains(i.labels, i.gates()[abortAction]) {
		return errUnaccepted
	}
	i.phase = phase(i.labels)
	if err := i.approvals(); err != nil {
		return err
	}
	if i.approved[abortAction] == true {
		return nil
	}
	if needsKickoff && i.sig.kind != "kickoff" {
		return errUnaccepted
	}
	if !slices.ContainsFunc(i.labels, func(l string) bool { return strings.HasPrefix(l, "factory:") }) {
		if readOnly {
			return errors.New("no factory label")
		}
		if err := i.add(queued); err != nil {
			return err
		}
		i.phase = phase(i.labels)
	}
	return nil
}

func (i *issue) plan(readOnly bool) error {
	if err := i.intake(readOnly); err != nil {
		return err
	}
	switch {
	case i.approved[abortAction] == true:
		i.planAbort()
		return nil
	case i.unverifiedReport():
		if readOnly {
			return errChanged
		}
		stage := str(i.entry["stage"])
		return i.blocker(stage, map[string]string{"invalid-" + stage: "Worker report failed validation. Check the posted body and request factory: rerun " + stage + " with corrections."})
	case strings.HasSuffix(i.phase, inFlight):
		if readOnly {
			return errors.New("worker already holds a lock")
		}
		return i.running(strings.TrimSuffix(i.phase, inFlight))
	case i.entry["head_rewrite"] != nil || i.phase == "terminal":
		return nil
	case i.phase == "review":
		if err := i.review(readOnly); err != nil {
			return err
		}
	default:
		if !readOnly {
			if err := i.reconcileApproval(); err != nil {
				return err
			}
		}
		i.transition()
	}
	if i.sig.kind == "revise" {
		i.revision()
	}
	if i.sig.kind == "rerun" {
		if err := i.rerun(readOnly); err != nil {
			return err
		}
	}
	if reviewStage(stageFor(i.action)) {
		return i.qualify()
	}
	if i.action == toCoding {
		return i.bindDelivery()
	}
	return nil
}
func (i *issue) transition() {
	switch i.phase {
	case "queued", "await-owner-acceptance":
		if i.operator(i.author) {
			i.action, i.operatorMeta = "start-triage", actor(i.author, i.raw)
		} else if i.sig.kind == "kickoff" {
			i.action, i.operatorMeta = "kickoff->triage", i.sig.meta
		}
		i.prune = []string{queued, waiting}
	case awaitTriage:
		if i.triageApproved() {
			i.action, i.operatorMeta = toSpec, obj(i.meta["triage"])
			i.prune = []string{awaiting, "factory:triage", i.gates()["triage"]}
		}
	case awaitSpec:
		approval := obj(i.meta["spec"])
		if i.approved["spec"] != true {
			return
		}
		if i.entry["spec_local"] == true && !i.bindSpec(timeOf(approval["ts"])) {
			return
		}
		i.action, i.operatorMeta = toCoding, approval
		i.prune = []string{specApproval, "factory:spec", i.gates()["spec"]}
	case "await-merge":
		if i.approved["merge"] == true {
			i.action, i.operatorMeta = mergeAction, obj(i.meta["merge"])
		}
	case "untracked":
		i.action = "label-queue"
	}
}

func (i *issue) triageApproved() bool {
	if i.approved["triage"] != true {
		return false
	}
	start := timeOf(i.entry["run_started_at"])
	approvedAt := timeOf(obj(i.meta["triage"])["ts"])
	return start.IsZero() || i.proposalID(start, approvedAt, 0) > 0
}

func (i *issue) revision() {
	stage := map[string]string{awaitTriage: "triage", awaitSpec: "spec"}[i.phase]
	same := number(i.entry["revise_signal_id"]) == i.sig.id
	if stage == "" || i.sig.stage != "" && i.sig.stage != stage || i.action != none || slices.Contains(i.labels, i.gates()[stage]) {
		return
	}
	if same && (i.entry["revise_stage"] != stage || i.entry["revise_consumed"] == true) {
		return
	}
	target := number(i.entry["revise_attempt"])
	if !same || target <= 0 {
		maps.Copy(i.entry, row{"revise_signal_id": i.sig.id, "revise_stage": stage, "revise_attempt": attempt(i.entry, stage) + 1,
			"revise_consumed": false, "revise_prior_start": i.entry["run_started_at"]})
	} else if attempt(i.entry, stage) >= target && i.revisionDelivered(stage) {
		i.entry["revise_consumed"] = true
		delete(i.entry, "revise_notes")
		if i.entry["revise_owns_scope"] == true {
			delete(i.entry, "revise_owns_scope")
			delete(i.entry, "scope")
		}
		return
	}
	i.entry["revise_notes"] = i.sig.notes
	if str(i.entry["scope"]) == "" || i.entry["revise_owns_scope"] == true {
		i.entry["scope"], i.entry["revise_owns_scope"] = i.sig.notes, true
	}
	i.action, i.operatorMeta = "revise-"+stage, i.sig.meta
}

func (i *issue) revisionDelivered(stage string) bool {
	started := timeOf(i.entry["run_started_at"])
	if i.entry["stage"] != stage || started.Before(i.sig.at) || started.After(time.Now()) || started.Equal(timeOf(i.entry["revise_prior_start"])) {
		return false
	}
	if stage == "spec" {
		return i.bindSpec(time.Time{})
	}
	return i.proposalID(started, time.Time{}, 0) > 0
}

func (i *issue) rerunAllowed() bool {
	if i.phase != "escalated" {
		return true
	}
	if prior, ok := i.entry["blocker_escalation"]; ok && i.sig.id == number(prior) {
		return false
	}
	for _, r := range slices.Backward(i.events) {
		if field(r["label"], "name") == escalated && r["event"] == "labeled" {
			return !timestamp(r).IsZero() && i.sig.at.After(timestamp(r))
		}
	}
	return false
}
func (i *issue) rerun(readOnly bool) error {
	stage := i.sig.stage
	if i.action == mergeAction {
		i.lines = append(i.lines, i.key+" "+i.phase+" rerun-conflict "+stage)
		_ = i.log(row{"kind": "rerun-conflict", "item": i.key, "stage": stage, "status": "conflict", "worker": "none"})
		return nil
	}
	if !i.rerunAllowed() {
		return nil
	}
	if i.action == refreshCoding || i.entry["repair"] != nil && !i.requestedRepair() {
		return nil
	}
	target := number(i.entry["rerun_attempt"])
	if number(i.entry["rerun_signal_id"]) == i.sig.id && i.entry["rerun_stage"] == stage && target > 0 && target <= attempt(i.entry, stage) {
		consumed, err := i.consumed(stage)
		if err != nil {
			return err
		}
		if consumed {
			return i.finishRerun(readOnly)
		}
		if i.phase == "escalated" {
			return nil
		}
	}
	delete(i.entry, "revise_owns_scope")
	delete(i.entry, "rerun_proof")
	maps.Copy(i.entry, row{"scope": i.sig.notes, "rerun_signal_id": i.sig.id, "rerun_attempt": attempt(i.entry, stage) + 1})
	i.action, i.operatorMeta, i.prune = "rerun-"+stage, i.sig.meta, nil
	return nil
}

func (i *issue) finishRerun(readOnly bool) error {
	if i.entry["revise_owns_scope"] != true {
		delete(i.entry, "scope")
	}
	if !readOnly && i.phase == "escalated" {
		return i.clearBlocker()
	}
	return nil
}

func (i *issue) clearBlocker() error {
	if _, ok := i.entry["blocker_escalation"]; !ok {
		return nil
	}
	remove := []string{escalated}
	if i.entry["rerun_stage"] == "spec" {
		// The old review would otherwise outrank the revised spec's approval gate.
		if !slices.Contains(i.labels, specApproval) || !i.free(i.entry) {
			return nil
		}
		remove = append(remove, reviewLabel, ready)
		delete(i.entry, "ready_head")
	}
	if err := i.drop(remove...); err != nil {
		return err
	}
	clearHistory(i.entry)
	delete(i.entry, "blocker_escalation")
	i.entry["phase"], i.entry["lock"] = phase(i.labels), nil
	return nil
}

func (i *issue) consumed(stage string) (bool, error) {
	proof := obj(i.entry["rerun_proof"])
	if number(proof["signal_id"]) == i.sig.id && number(proof["attempt"]) == number(i.entry["rerun_attempt"]) && proof["stage"] == stage {
		return true, nil
	}
	if reviewStage(stage) && i.phase != "escalated" {
		return true, nil
	}
	ok, err := i.delivered(stage)
	if err != nil || !ok {
		return false, err
	}
	i.rememberProof(stage)
	return true, nil
}
func (i *issue) rememberProof(stage string) {
	if i.entry["rerun_stage"] != stage || number(i.entry["rerun_attempt"]) < 1 {
		return
	}
	i.entry["rerun_proof"] = row{"stage": stage, "signal_id": i.entry["rerun_signal_id"], "attempt": i.entry["rerun_attempt"], "kind": "delivered"}
}

func (i *issue) workItem() row {
	job := row{"key": i.key, "repo": i.repo, "number": i.num, "phase": i.phase, "action": i.action, "stage": stageFor(i.action),
		"operator": i.operatorMeta, "approval_meta": i.meta, "approved": i.approved, "signal": i.sig.tuple(), "labels": i.labels,
		"prune": i.prune, "thread_ids": i.threads, "repair": i.entry["repair"]}
	if i.pr != nil {
		job["pr"], job["head"] = i.pr.num, i.pr.head
	}
	if target := i.deliveryRepo(); target != i.repo {
		job[prRepo] = target
	}
	return job
}

func (i *issue) enqueue() {
	if len(i.entry) > 0 {
		// Record intent before the PATCH so a lost response cannot strand a lock.
		if i.action == abortAction {
			i.entry[abortPending] = i.operatorMeta
		}
		i.ledger[i.key] = i.entry
	}
	if i.action == "blocked" {
		i.lines = append(i.lines, i.key+" "+str(i.entry["blocker_stage"])+" blocked")
		return
	}
	if err := i.prepareHandoff(); err != nil {
		i.problem(i.key + " " + err.Error())
		return
	}
	display := i.action
	if display == none && i.display != "" {
		display = i.display
	}
	i.lines = append(i.lines, i.key+" "+i.phase+" "+display)
	if i.action != none {
		i.queue(i.workItem(), i.entry)
	}
}
func (e *engine) queue(job, entry row) {
	key, action := str(job["key"]), str(job["action"])
	process := e.workerState(entry)
	if stage := stageFor(action); stage != "" && process == alive {
		job["wait"] = waitWorkerExit
		e.lines = append(e.lines, key+" "+stage+" waiting-worker-exit")
	}
	if handoff(action) {
		state := "ready"
		if process != dead {
			state = "hold"
		}
		if entry["handoff_state"] != state {
			entry["handoff_state"] = state
			e.ledger[key] = entry
			_ = e.log(row{"kind": "handoff", "item": key, "stage": stageFor(action), "state": state, "worker": "none"})
		}
		e.lines = append(e.lines, key+" handoff "+action+" "+state)
		job["handoff"] = attempt(entry, stageFor(action)) + 1
	}
	e.work = append(e.work, job)
}

func (i *issue) branch() string {
	return "factory-" + strings.Split(i.repo, "/")[1] + "-" + strconv.Itoa(i.num)
}
func (i *issue) repair() {
	if i.entry["repair"] == nil {
		i.entry["repair"] = row{"H": i.pr.head, "pr": i.pr.num}
		delete(i.entry, "ready_head")
		_ = i.log(row{"kind": repairRequired, "item": i.key, "stage": i.phase, "status": "blocked", "worker": "none", "note": fmt.Sprintf("PR #%d requires authorized rebase", i.pr.num)})
	}
	i.action = repairRequired
}
