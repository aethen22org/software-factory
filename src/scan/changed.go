package scan

import (
	"slices"
	"strings"
	"time"
)

const verifyHead = "verify_head"

func (i *issue) changedRepair() bool {
	repair := obj(i.entry["repair"])
	if repair == nil || repair["H"] == i.pr.head {
		return false
	}
	i.action = repairRequired
	if !i.pr.conflict() && i.repairDelivered(repair) {
		i.action = refreshCoding
		i.rememberProof(str(i.entry["stage"]))
	}
	return true
}

func (i *issue) retryTarget(stage string) bool {
	if i.entry["repair"] != nil {
		return i.lookup() == nil && i.requestedRepair() &&
			i.sig.id == number(i.entry["rerun_signal_id"]) && i.sig.stage == stage
	}
	if stage == "coding" && i.entry[verifyHead] != nil {
		return i.lookup() == nil && i.pr.data["state"] == "OPEN" && !i.pr.conflict() &&
			i.pr.head == i.entry[verifyHead] && i.pr.num == number(i.entry["pr"])
	}
	return true
}

func (i *issue) recordChange(job row, started string) {
	action := str(job["action"])
	if action == refreshCoding {
		delete(i.entry, "repair")
		i.entry[verifyHead] = job["head"]
		return
	}
	if stageFor(action) == "coding" && !isRetry(action) {
		delete(i.entry, verifyHead)
	}
	if i.requestedRepair() && stageFor(action) == i.sig.stage {
		obj(i.entry["repair"])["started"] = started
	}
}

// A repair may run on a conflicting PR only at the explicit request of a
// verified operator. It never grants a merge or counts as a coding delivery.
func (i *issue) requestedRepair() bool {
	repair := obj(i.entry["repair"])
	return i.pr != nil && i.pr.data["state"] == "OPEN" && i.pr.conflict() &&
		i.pr.head == repair["H"] && i.pr.num == number(repair["pr"]) &&
		i.sig.kind == "rerun" && (i.sig.stage == "coding" || i.sig.stage == "adversary") &&
		strings.HasPrefix(strings.ToLower(i.sig.notes), "repair ") &&
		i.approved["merge"] != true && !slices.Contains(i.labels, i.gates()["merge"])
}

func (i *issue) repairDelivered(repair row) bool {
	stage := str(i.entry["stage"])
	run := obj(obj(i.entry["review_runs"])[stage])
	start := timeOf(run["started"])
	if (stage != "coding" && stage != "adversary") || start.IsZero() || run["head"] != repair["H"] ||
		number(run["pr"]) != i.pr.num || run["started"] != repair["started"] {
		return false
	}
	for _, c := range i.comments {
		at := timeOf(c["created_at"])
		if !at.Before(start) && !at.After(time.Now()) && authored(c, workerLogin(i.cfg)) && !edited(c) && i.repaired(c, repair) {
			return true
		}
	}
	return false
}

// evidence has already verified the descendant push. Require the report and
// the separate issue receipt from that same attempt before requesting tests.
func (i *issue) fixedHead() bool {
	p := i.pr
	r := p.current
	run := obj(obj(i.entry["review_runs"])["adversary"])
	if r.stage != "adversary" || !r.success() || r.proof != p.head || len(p.unresolved) > 0 ||
		run["head"] != i.entry["spawn_head"] || run["head"] == p.head || number(run["pr"]) != p.num {
		return false
	}
	for _, vote := range r.votes {
		if vote == "fixed" {
			return i.fixReceipt(r)
		}
	}
	return false
}

func (i *issue) fixReceipt(r report) bool {
	for _, c := range i.comments {
		at := timeOf(c["created_at"])
		if at.Before(r.at) || at.After(time.Now()) || !authored(c, workerLogin(i.cfg)) || edited(c) {
			continue
		}
		stage, n, _ := i.pr.envelope(str(c["body"]))
		if stage == r.stage && n == r.attempt {
			return true
		}
	}
	return false
}
