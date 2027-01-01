package scan

import (
	"errors"
	"fmt"
	"slices"
	"strconv"
	"strings"
	"time"

	"software-factory/config"
)

// The live review gate and post-merge cleanup use the same trust boundary.
// Only worker reports can supply verdicts. Operators may also raise inline findings.
func (e *engine) reviewEvidence(repo string, pr int) ([]row, []row, error) {
	base := fmt.Sprintf("repos/%s/pulls/%d", repo, pr)
	inline, err := e.pages(base + "/comments")
	if err != nil {
		return nil, nil, errors.New("unreadable PR threads")
	}
	reviews, err := e.pages(base + "/reviews")
	if err != nil {
		return nil, nil, errors.New("unreadable PR reports")
	}
	worker := workerLogin(e.cfg)
	ignored := map[int]bool{}
	for _, c := range inline {
		login := field(c["user"], "login")
		if login == "" || number(c["id"]) < 1 {
			return nil, nil, errors.New("unattributed inline finding")
		}
		if !authored(c, worker) && !e.operator(login) {
			ignored[number(c["id"])] = true
		}
	}
	// A maintainer can reply to public feedback without adopting that thread.
	inline = slices.DeleteFunc(inline, func(c row) bool {
		return ignored[number(c["id"])] || ignored[number(c["in_reply_to_id"])]
	})
	reviews = slices.DeleteFunc(reviews, func(r row) bool { return !authored(r, worker) })
	return inline, reviews, nil
}

// Reviewed verifies evidence for a merged tip without touching labels or the
// ledger. A missing branch does not invalidate a report on the merged PR.
func Reviewed(cfg config.Config, repo string, pr int, tip string, gh func(...string) ([]byte, error)) error {
	if !issueKey.MatchString(repo+"#1") || pr < 1 || !validOID(tip) {
		return errors.New("invalid PR identity")
	}
	e := engine{cfg: cfg, gh: gh, members: map[string]bool{}}
	inline, reviews, err := e.reviewEvidence(repo, pr)
	if err != nil {
		return err
	}
	ids := map[string]bool{}
	if err = inlineRoots(inline, ids); err != nil {
		return err
	}
	at, err := inventory(slices.Concat(inline, reviews), ids)
	if err != nil || len(ids) == 0 {
		return err
	}
	if err = lastDiscussion(inline, at); err != nil {
		return err
	}
	p := pull{num: pr, head: tip}
	return p.retired(reviews, ids, at, workerLogin(cfg))
}
func inlineRoots(inline []row, ids map[string]bool) error {
	for _, r := range inline {
		if r["in_reply_to_id"] == nil {
			ids[strconv.Itoa(number(r["id"]))] = true
		}
	}
	for _, r := range inline {
		if parent := r["in_reply_to_id"]; parent != nil && !ids[strconv.Itoa(number(parent))] {
			return errors.New("missing inline parent")
		}
	}
	return nil
}
func reportTime(r row) time.Time {
	if r["submitted_at"] != nil {
		return timeOf(r["submitted_at"])
	}
	return timeOf(r["created_at"])
}

// Coding prerequisites are consumed before handoff. They are never review
// findings that an adversary must fix in the product.
func codingReport(body string) bool {
	return strings.HasPrefix(body, "Factory coding: N=") || strings.HasPrefix(body, "Coding attempt ")
}

func inventory(all []row, ids map[string]bool) (time.Time, error) {
	var latest time.Time
	for _, r := range all {
		body, ok := r["body"].(string)
		at := reportTime(r)
		if !ok || at.IsZero() {
			return latest, errors.New("unreadable review")
		}
		if codingReport(body) {
			continue
		}
		for _, line := range reportLines(body) {
			if registerFinding(line, ids) && at.After(latest) {
				latest = at
			}
		}
	}
	return latest, nil
}
func registerFinding(line string, ids map[string]bool) bool {
	for _, pattern := range []func(string) []string{findingPattern.FindStringSubmatch, votePattern.FindStringSubmatch, blockerPattern.FindStringSubmatch} {
		if f := pattern(line); f != nil {
			if f[1] != "" {
				ids[f[1]] = true
			}
			return true
		}
	}
	return false
}
func lastDiscussion(inline []row, at time.Time) error {
	for _, c := range inline {
		updated := reportTime(c)
		if c["updated_at"] != nil {
			updated = timeOf(c["updated_at"])
		}
		if updated.IsZero() || !updated.Before(at) || !reportTime(c).Before(at) {
			return errors.New("inline discussion after verdict")
		}
	}
	return nil
}
func (p *pull) retired(reviews []row, ids map[string]bool, at time.Time, owner string) error {
	var chosen row
	for _, r := range reviews {
		if !reportTime(r).Equal(at) {
			continue
		}
		if chosen != nil {
			return errors.New("ambiguous review verdict")
		}
		chosen = r
	}
	verdict := p.parseReview(chosen)
	if !authored(chosen, owner) || !verdict.success() || verdict.proof != p.head || !slices.Contains([]string{"adversary", "review-recheck"}, verdict.stage) {
		return errors.New("missing terminal review verdict")
	}
	for id := range ids {
		if strings.HasPrefix(id, "unattributed-") || !slices.Contains([]string{"fixed", "withdrawn"}, verdict.votes[id]) {
			return errors.New("unresolved review finding")
		}
	}
	return nil
}
