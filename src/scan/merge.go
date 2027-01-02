package scan

import (
	"errors"
	"fmt"
	"maps"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"

	"software-factory/install"
)

func (e *engine) recoverLanding(key string) {
	i, err := e.current(key)
	if err != nil {
		e.problem(key + " landing issue unreadable")
		return
	}
	if strings.HasSuffix(phase(i.labels), inFlight) {
		e.lines = append(e.lines, key+" await-merge none")
		return
	}
	e.lines = append(e.lines, key+" await-merge resume-landing")
	i.action, i.phase = "resume-landing", "await-merge"
	job := i.workItem()
	job["closed"] = i.raw["state"] == "closed"
	job["approval_meta"] = obj(i.entry["landing"])["approval_meta"]
	e.work = append(e.work, job)
}

func (e *engine) merge(job row) error {
	i, err := e.current(str(job["key"]))
	if err != nil {
		return err
	}
	if strings.HasSuffix(phase(i.labels), inFlight) {
		return errors.New("worker holds lock")
	}
	landing := obj(i.entry["landing"])
	if landing != nil {
		if landing[prRepo] != i.entry[prRepo] {
			return errors.New("landing repository changed")
		}
		if err = i.lookup(); err != nil {
			return err
		}
		return i.recover(landing)
	}
	if job["action"] != mergeAction || i.raw["state"] != "open" || phase(i.labels) != "await-merge" {
		return errors.New("gate no longer current")
	}
	clear(e.members)
	if err = i.approvals(); err != nil {
		return err
	}
	if !i.authorizedMerge() {
		return errors.New("merge approval missing, stale or unverifiable")
	}
	if err = i.lookup(); err != nil {
		return err
	}
	if err = i.readyForMerge(); err != nil {
		return err
	}
	return i.submit()
}

func (i *issue) authorizedMerge() bool {
	if i.approved["abort"] == true || i.approved["merge"] != true || i.entry["head_rewrite"] != nil {
		return false
	}
	at := timeOf(obj(i.meta["merge"])["ts"])
	if at.IsZero() || at.After(time.Now()) {
		return false
	}
	for _, c := range i.comments {
		if strings.Contains(str(c["body"]), bot) && (timestamp(c).IsZero() || !timestamp(c).Before(at)) {
			return false
		}
	}
	return true
}
func (i *issue) recover(landing row) error {
	if number(landing["pr"]) != i.pr.num || landing["head"] != i.pr.head {
		return errors.New("landing identity changed")
	}
	if i.pr.data["state"] != "MERGED" {
		// An ambiguous prior write cannot authorize another merge. An open PR
		// with an unsubmitted intent must qualify afresh on a later tick.
		if landing["submitted"] != true && i.raw["state"] == "open" && i.pr.data["state"] == "OPEN" {
			delete(i.entry, "landing")
		}
		return errors.New("landing not confirmed")
	}
	return i.confirm()
}
func (i *issue) unready() error {
	delete(i.entry, "ready_head")
	if slices.Contains(i.labels, reviewLabel) {
		_ = i.drop(ready)
	}
	return errors.New("new readiness required for current head")
}
func (i *issue) readyForMerge() error {
	p := i.pr
	if p.data["state"] != "OPEN" {
		return errors.New("PR not open")
	}
	if p.conflict() {
		i.repair()
		return i.unready()
	}
	if err := i.evidence(); err != nil {
		return err
	}
	if i.entry["ready_head"] != p.head || i.nextReview() != "" || attempt(i.entry, "adversary") < 1 {
		return i.unready()
	}
	if len(p.unresolved) > 0 {
		_ = i.add(escalated)
		return fmt.Errorf("unresolved findings %d", len(p.unresolved))
	}
	if !clean(p.data) || !p.current.success() || !slices.Contains([]string{"adversary", "review-recheck"}, p.current.stage) {
		return errors.New("incomplete terminal evidence")
	}
	policy, err := i.read("repo", "view", i.deliveryRepo(), jsonOption, "rebaseMergeAllowed,defaultBranchRef")
	if err != nil || policy["rebaseMergeAllowed"] != true || field(policy["defaultBranchRef"], "name") != "main" {
		return errors.New("rebase unavailable or unexpected default branch")
	}
	if err = i.quality("merge"); err != nil {
		return err
	}
	if err = i.checks(); err != nil {
		return err
	}
	final, err := i.viewPR()
	if err != nil || !clean(final) {
		return errors.New("PR changed after checks")
	}
	return nil
}

var noChecks = regexp.MustCompile(`(?i)^no checks reported(?: on the '.+' branch)?$`)

func (i *issue) checks() error {
	raw, err := i.gh("pr", "checks", strconv.Itoa(i.pr.num), repoOption, i.deliveryRepo(), jsonOption, "bucket,name,state")
	if err != nil && !i.enrolled() && noChecks.MatchString(strings.TrimSpace(string(raw))) {
		return nil
	}
	var checks []row
	if err != nil || decode(raw, &checks) != nil || len(checks) == 0 {
		return errors.New("checks unavailable")
	}
	aggregate := false
	for _, c := range checks {
		if c["bucket"] != "pass" && c["bucket"] != "skipping" {
			return errors.New("required check did not pass")
		}
		if c["name"] == "quality / factory-quality" && c["bucket"] == "pass" && c["state"] == "SUCCESS" {
			aggregate = true
		}
	}
	if i.enrolled() && !aggregate {
		return errors.New("missing successful aggregate quality check")
	}
	return nil
}
func (i *issue) viewPR() (row, error) {
	final, err := i.read("pr", "view", strconv.Itoa(i.pr.num), repoOption, i.deliveryRepo(), jsonOption, prFields+",mergeCommit")
	if err != nil || !i.validPR(final) || number(final["number"]) != i.pr.num || final["headRefOid"] != i.pr.head {
		return nil, errors.New("changed or unreadable PR")
	}
	return final, nil
}
func (i *issue) submit() error {
	landing := row{"pr": i.pr.num, "head": i.pr.head, "checks": "pass", "approval_meta": i.meta}
	if i.entry[prRepo] != nil {
		landing[prRepo] = i.entry[prRepo]
	}
	i.entry["landing"] = landing
	i.ledger[i.key] = i.entry
	if err := i.save(); err != nil {
		return err
	}
	_, err := i.gh("pr", "merge", "--rebase", "--match-head-commit", i.pr.head, repoOption, i.deliveryRepo(), strconv.Itoa(i.pr.num))
	if err != nil {
		_ = i.post(fmt.Sprintf("GitHub refused the rebase of PR #%d at %s. The approval came from %s. All checks passed with zero open findings. Issue and labels remain unchanged pending confirmation.", i.pr.num, i.pr.head, field(i.meta["merge"], "actor")), bot)
		return errors.New("rebase refused or unconfirmed")
	}
	landing["submitted"] = true
	if err = i.save(); err != nil {
		return err
	}
	return i.confirm()
}
func (i *issue) confirm() error {
	state, err := i.viewPR()
	sha := field(state["mergeCommit"], "oid")
	if err != nil || state["state"] != "MERGED" || !validOID(sha) {
		return errors.New("expected merge commit not confirmed")
	}
	if i.raw["state"] != "closed" {
		if _, err = i.gh("issue", "close", strconv.Itoa(i.num), repoOption, i.repo); err != nil {
			return errors.New("issue closure pending")
		}
	}
	if err = i.add(done); err != nil {
		return err
	}
	if err = i.drop(reviewLabel, ready, i.gates()["merge"]); err != nil {
		return err
	}
	landing := obj(i.entry["landing"])
	approval := obj(obj(landing["approval_meta"])["merge"])
	if i.cfg.Installed && i.repo == "aethen22org/software-factory" && i.deliveryRepo() == i.repo {
		if landing["checks"] != "pass" || str(approval["actor"]) == "" || timeOf(approval["ts"]).IsZero() {
			return errors.New("missing factory release approval or checks")
		}
		if err = install.QueueRefresh(i.cfg, sha); err != nil {
			return err
		}
	}
	delete(i.entry, "landing")
	delete(i.entry, "repair")
	maps.Copy(i.entry, row{"phase": "terminal", "lock": nil, "pr": i.pr.num, "merge_sha": sha, "thread_ids": []string{}})
	return i.log(row{"kind": "merge", "item": i.key, "stage": "merge", "status": "ok", "worker": "hermes", "approved_by": approval["actor"],
		"approved_at": approval["ts"], "note": fmt.Sprintf("merged pr=%d sha=%s", i.pr.num, sha)})
}
