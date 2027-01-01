package scan

import (
	"errors"
	"fmt"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"
)

const prRepo = "pr_repo"

// The issue owns the approvals, receipts and branch name. Only a verified
// new_repo proposal can direct PR operations to another repository.
func (i *issue) deliveryRepo() string {
	if i.target != "" {
		return i.target
	}
	if bound := str(i.entry[prRepo]); bound != "" {
		return bound
	}
	return i.repo
}

func (i *issue) routingError(msg string) error {
	_ = i.log(row{"kind": "quality", "item": i.key, "stage": i.entry["stage"], "status": "fail", "worker": "none", "error": msg})
	return errors.New(msg)
}

func (i *issue) bindDelivery() error {
	target, err := i.proposedTarget()
	if err != nil {
		return err
	}
	if bound := i.entry[prRepo]; bound != nil && bound != target {
		return i.routingError("delivery repository changed")
	}
	i.target = target
	return nil
}

func (i *issue) proposedTarget() (string, error) {
	ref := str(i.entry["spec_comment"])
	if ref == "" {
		return i.repo, nil
	}
	var proposal, data row
	for _, c := range i.comments {
		if !authored(c, workerLogin(i.cfg)) {
			continue
		}
		body := str(c["body"])
		if fmt.Sprintf("%s#issuecomment-%d", i.key, number(c["id"])) == ref {
			return i.verifyTarget(c, proposal, data)
		}
		if parsed := triage(body, i.num); parsed != nil {
			proposal, data = c, parsed
		}
	}
	return "", i.routingError("recorded spec unavailable")
}

func (i *issue) verifyTarget(spec, proposal, data row) (string, error) {
	if data["repo_action"] != "new_repo" {
		return i.repo, nil
	}
	target, body := str(data["target_repo"]), str(spec["body"])
	if edited(spec) || !localSpec(body, strconv.Itoa(i.num)) || !i.allowedTarget(target, body) || !i.approvedProposal(proposal, timestamp(spec)) {
		return "", i.routingError("unverified delivery repository")
	}
	return target, nil
}

func (i *issue) allowedTarget(target, specBody string) bool {
	owner, _, _ := strings.Cut(target, "/")
	owners := i.cfg.Raw["owners"]
	watched := strings.EqualFold(owner, field(owners, "org")) || strings.EqualFold(owner, field(owners, "personal"))
	if !issueKey.MatchString(target+"#1") || !watched {
		return false
	}
	return regexp.MustCompile("(?i)(^|[^a-z0-9_./-])" + regexp.QuoteMeta(target) + "($|[^a-z0-9_./-]|\\.(?:$|\\s))").MatchString(specBody)
}

// A consumed label no longer appears on the issue. Verify the original
// operator event or command against the last proposal before that approval.
func (i *issue) approvedProposal(c row, before time.Time) bool {
	id := number(c["id"])
	if id < 1 || edited(c) {
		return false
	}
	matches := func(signal row) bool {
		at := timestamp(signal)
		return at.After(timestamp(c)) && at.Before(before) && i.proposalID(time.Time{}, at, 0) == id
	}
	for _, cmd := range i.comments {
		if number(cmd["id"]) > 0 && !edited(cmd) && i.human(cmd) && parseSignal(i.cfg.Raw, str(cmd["body"])).kind == "triage" && matches(cmd) {
			return true
		}
	}
	if i.events == nil {
		var err error
		i.events, err = i.pages(i.endpoint() + "/events")
		if err != nil {
			return false
		}
	}
	for _, event := range i.events {
		if event["event"] == "labeled" && field(event["label"], "name") == i.gates()["triage"] && matches(event) && i.operator(field(event["actor"], "login")) {
			return true
		}
	}
	return false
}

func (i *issue) lookupDelivery() error {
	if i.watched == nil {
		start := i.errs
		i.watched = i.repositories()
		i.incomplete = i.errs != start
	}
	if i.incomplete || !slices.Contains(i.watched, i.repo) {
		return i.routingError("unverified delivery watch scope")
	}
	var match *pull
	for _, repo := range i.watched {
		pr, err := i.pullIn(repo)
		if errors.Is(err, errNoPR) {
			continue
		}
		if err != nil || !strings.EqualFold(repo, i.deliveryRepo()) || match != nil {
			return i.routingError("ambiguous or unreadable delivery PR")
		}
		match = pr
	}
	if match == nil {
		if i.entry[prRepo] != nil {
			return i.routingError("bound delivery PR missing")
		}
		return errNoPR
	}
	i.pr = match
	i.entry[prRepo] = i.deliveryRepo()
	return nil
}
