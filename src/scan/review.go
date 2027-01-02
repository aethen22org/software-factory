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

	"software-factory/checks"
)

const prFields = "number,state,headRefName,headRefOid,baseRefName,isCrossRepository,mergeable,mergeStateStatus"

type pull struct {
	num             int
	head            string
	data            row
	reviews, inline []row
	reports         []report
	current         report
	unresolved      []string
}

var errNoPR = errors.New("no matching PR")

func (i *issue) lookup() error {
	if i.pr != nil {
		return nil
	}
	if i.deliveryRepo() != i.repo {
		return i.lookupDelivery()
	}
	pr, err := i.pullIn(i.repo)
	i.pr = pr
	return err
}

func (i *issue) pullIn(repo string) (*pull, error) {
	raw, err := i.gh("pr", "list", repoOption, repo, "--head", i.branch(), "--state", "all", jsonOption, prFields, "--limit", "50")
	var prs []row
	if err != nil || decode(raw, &prs) != nil || prs == nil {
		return nil, errors.New("unreadable PR list")
	}
	expected := number(obj(i.entry["landing"])["pr"])
	var match *pull
	for _, r := range prs {
		if expected != 0 && number(r["number"]) != expected || r["headRefName"] != i.branch() || r["isCrossRepository"] == true {
			continue
		}
		if !i.validPR(r) || match != nil {
			return nil, errors.New("unexpected PR identity")
		}
		match = &pull{num: number(r["number"]), head: str(r["headRefOid"]), data: r}
	}
	if match == nil {
		return nil, errNoPR
	}
	return match, nil
}
func (i *issue) validPR(r row) bool {
	return r["baseRefName"] == "main" && r["isCrossRepository"] == false && r["headRefName"] == i.branch() && number(r["number"]) > 0 && validOID(str(r["headRefOid"]))
}
func (p *pull) conflict() bool {
	return p.data["mergeable"] == "CONFLICTING" || p.data["mergeStateStatus"] == "DIRTY"
}
func clean(r row) bool {
	return r["state"] == "OPEN" && r["mergeable"] == "MERGEABLE" && r["mergeStateStatus"] == "CLEAN"
}
func (i *issue) qualityRequest(stage string) checks.Request {
	return checks.Request{Repo: i.deliveryRepo(), Num: i.num, PR: i.pr.num, Head: i.pr.head, Stage: stage, Entry: i.entry, Comments: i.comments}
}
func (i *issue) quality(stage string) error {
	p := i.pr
	err := checks.Verify(i.deliveryConfig(), i.qualityRequest(stage), i.gh)
	ev := row{"kind": "quality", "item": i.key, "stage": stage, "head": p.head, "status": "ok", "worker": "none"}
	if err != nil {
		ev["status"], ev["error"] = "fail", err.Error()
		i.display = "ci-blocked"
		if errors.Is(err, checks.ErrWaiting) {
			ev["status"], i.display = "waiting", "waiting-for-ci"
		}
	}
	_ = i.log(ev)
	return err
}
func (i *issue) qualify() error {
	if err := i.lookup(); err != nil {
		return err
	}
	if stageFor(i.action) == "adversary" && i.requestedRepair() {
		return nil
	}
	if i.pr.data["state"] != "OPEN" || i.pr.conflict() {
		i.action = none
		return nil
	}
	if err := i.quality(stageFor(i.action)); err != nil {
		if errors.Is(err, checks.ErrFailed) && i.canFixCI() {
			i.action = fixCI
		} else {
			i.action = none
		}
	}
	return nil
}

// Only a delivered coding attempt may return to coding. A worker that
// re-reports its unchanged failing head must not launch itself in a loop.
func (i *issue) canFixCI() bool {
	return i.action == toReview && i.phase == "review" && i.pr.data["mergeable"] == "MERGEABLE" &&
		i.approved["merge"] != true && !slices.Contains(i.labels, i.gates()["merge"]) &&
		i.entry["spawn_head"] != i.pr.head && str(i.entry["lock"]) == "" && i.free(i.entry)
}

func (i *issue) delivered(stage string) (bool, error) {
	switch stage {
	case "triage":
		start := timeOf(i.entry["run_started_at"])
		return slices.Contains(i.labels, awaiting) && !start.IsZero() && i.proposalID(start, time.Time{}, 0) > 0, nil
	case "spec":
		return i.bindSpec(time.Time{}), nil
	}
	if err := i.lookup(); err != nil {
		if errors.Is(err, errNoPR) && stage == "coding" {
			return false, nil
		}
		return false, err
	}
	if i.pr.data["state"] != "OPEN" {
		return false, errors.New("PR is not open")
	}
	if repair := obj(i.entry["repair"]); repair != nil && repair["H"] != i.pr.head {
		if !i.repairDelivered(repair) {
			return false, errors.New("changed repair head requires an authenticated receipt")
		}
		return true, nil
	}
	if stage == "coding" {
		return i.codingDelivered()
	}
	return i.reviewDelivered(stage)
}

func (i *issue) reviewDelivered(stage string) (bool, error) {
	if err := i.evidence(); err != nil {
		return false, err
	}
	current := i.pr.current
	if current.stage != stage || !current.success() {
		return false, nil
	}
	return stage == "review" || len(i.pr.unresolved) == 0, nil
}

func (i *issue) codingDelivered() (bool, error) {
	if target := i.entry[verifyHead]; target != nil && target != i.pr.head {
		return false, errors.New("verification target changed")
	}
	err := i.quality("coding")
	if errors.Is(err, checks.ErrUnreadable) || errors.Is(err, checks.ErrWaiting) {
		return false, err
	}
	if err == nil {
		return true, nil
	}
	return false, i.codingBlockers()
}

func (i *issue) codingBlockers() error {
	if !i.enrolled() {
		blockers := checks.BlockedTools(i.cfg, i.qualityRequest("coding"))
		if len(blockers) > 0 {
			i.pr.current.blockers = blockers
			return nil
		}
	}
	reports, err := i.pages(fmt.Sprintf("repos/%s/pulls/%d/reviews", i.deliveryRepo(), i.pr.num))
	if err != nil {
		return err
	}
	for _, raw := range reports {
		if !authored(raw, workerLogin(i.cfg)) {
			continue
		}
		r := i.pr.parseReview(raw)
		if r.stage == "coding" && r.attempt == attempt(i.entry, "coding") && r.at.After(timeOf(i.entry["run_started_at"])) {
			i.pr.current = r
		}
	}
	return nil
}

func (i *issue) review(readOnly bool) error {
	if err := i.lookup(); err != nil {
		return err
	}
	p := i.pr
	if p.data["state"] != "OPEN" {
		return errors.New("PR is not open")
	}
	if p.head != i.entry["ready_head"] {
		delete(i.entry, "ready_head")
	}
	if i.changedRepair() {
		return nil
	}
	if p.conflict() {
		i.repair()
		return nil
	}
	if err := i.evidence(); err != nil {
		return err
	}
	return i.afterReview(readOnly)
}

func (i *issue) afterReview(readOnly bool) error {
	p := i.pr
	if len(p.current.blockers) > 0 {
		return nil
	}
	if !readOnly && reviewStage(str(i.entry["stage"])) {
		if err := i.reconcile(i.phase); err != nil {
			return err
		}
	}
	if i.fixedHead() {
		i.action = refreshCoding
		return nil
	}
	if next := i.nextReview(); next != "" {
		i.action = next
		if !readOnly && next == toReview && i.entry["stage"] == "coding" {
			return i.reconcile(i.phase)
		}
		return nil
	}
	return i.reviewReady(readOnly)
}

func (i *issue) reviewReady(readOnly bool) error {
	p := i.pr
	i.threads = p.unresolved
	if !p.current.success() || !slices.Contains([]string{"adversary", "review-recheck"}, p.current.stage) {
		return nil
	}
	if len(i.threads) > 0 {
		i.action = toRecheck
		return nil
	}
	if readOnly || !clean(p.data) || attempt(i.entry, "adversary") < 1 || i.quality("review") != nil {
		return nil
	}
	if err := i.add(ready); err != nil {
		return err
	}
	i.entry["ready_head"] = p.head
	return nil
}

type report struct {
	stage                     string
	at                        time.Time
	attempt                   int
	votes, blockers, findings map[string]string
	proof                     string
	prose                     bool
}

func (r report) success() bool {
	if r.stage == "" || len(r.blockers) > 0 {
		return false
	}
	for _, vote := range r.votes {
		if vote == "deferred" || vote == "withdrawn" && !r.prose {
			return false
		}
	}
	return true
}

var (
	headerPattern  = regexp.MustCompile(`^Factory (coding|review|adversary|review-recheck): N=([0-9a-f]{40})$`)
	attemptPattern = regexp.MustCompile(`^Attempt ([1-9]\d*): PR #([1-9]\d*)$`)
	findingPattern = regexp.MustCompile(`^Factory findings:(?: ([\w-]+) (\S+:[1-9]\d*))?$`)
	votePattern    = regexp.MustCompile(`^Factory verdict:\s*([\w-]+)\s+(fixed|withdrawn|deferred)$`)
	blockerPattern = regexp.MustCompile(`^Factory blocker:\s*([\w-]+)\s+(\S.*)$`)
	headPattern    = regexp.MustCompile(`^Factory head:\s*([a-f0-9]{40})$`)
)

func (p *pull) envelope(body string) (string, int, []string) {
	lines := reportLines(body)
	if len(lines) < 3 {
		return "", 0, nil
	}
	header, n := headerPattern.FindStringSubmatch(lines[0]), attemptPattern.FindStringSubmatch(lines[1])
	if header == nil || header[2] != p.head || n == nil || n[2] != strconv.Itoa(p.num) {
		return "", 0, nil
	}
	a, _ := strconv.Atoi(n[1])
	return header[1], a, lines[2:]
}

func (r *report) fields(lines []string) bool {
	declaration := false
	for _, line := range lines {
		switch {
		case findingPattern.MatchString(line):
			f := findingPattern.FindStringSubmatch(line)
			declaration = true
			if f[1] != "" {
				r.findings[f[1]] = f[2]
			}
		case votePattern.MatchString(line):
			v := votePattern.FindStringSubmatch(line)
			if r.votes[v[1]] != "" {
				v[2] = "deferred"
			}
			r.votes[v[1]] = v[2]
		case blockerPattern.MatchString(line):
			m := blockerPattern.FindStringSubmatch(line)
			r.blockers[m[1]] = m[2]
		case headPattern.MatchString(line):
			if r.proof != "" {
				return false
			}
			r.proof = headPattern.FindStringSubmatch(line)[1]
		case strings.HasPrefix(line, "Factory "):
			return false
		case strings.TrimSpace(line) != "":
			r.prose = true
		}
	}
	return declaration
}

func (p *pull) parseReview(raw row) report {
	if raw["state"] != "COMMENTED" || raw["commit_id"] != p.head {
		return report{}
	}
	at := timeOf(raw["submitted_at"])
	if at.IsZero() || at.After(time.Now()) {
		return report{}
	}
	stage, n, lines := p.envelope(str(raw["body"]))
	r := report{stage: stage, attempt: n, at: at, findings: map[string]string{}, votes: map[string]string{}, blockers: map[string]string{}}
	if n < 1 || !r.fields(lines) || stage == "coding" && len(r.blockers) == 0 {
		return report{}
	}
	if len(r.votes) > 0 && r.proof != p.head && len(r.blockers) == 0 {
		return report{}
	}
	return r
}

func (i *issue) evidence() error {
	p := i.pr
	if p.reviews != nil && p.inline != nil {
		return nil
	}
	var err error
	p.inline, p.reviews, err = i.reviewEvidence(i.deliveryRepo(), p.num)
	if err != nil {
		return err
	}
	required := map[string]bool{}
	if err := inlineRoots(p.inline, required); err != nil {
		return err
	}
	if err := i.reviewFindings(required); err != nil {
		return err
	}
	if err := i.verifyPush(); err != nil {
		return err
	}
	for _, id := range slices.Sorted(maps.Keys(required)) {
		vote := p.current.votes[id]
		if !p.current.success() || vote != "fixed" && vote != "withdrawn" {
			p.unresolved = append(p.unresolved, id)
		}
	}
	return nil
}

func (i *issue) reviewFindings(required map[string]bool) error {
	for _, raw := range i.pr.reviews {
		if _, ok := raw["body"].(string); !ok {
			return errors.New("unreadable PR body")
		}
		// Preserve declarations across revisions, but only one complete,
		// current, authenticated report may retire them.
		if codingReport(str(raw["body"])) {
			continue
		}
		for _, line := range reportLines(str(raw["body"])) {
			registerFinding(line, required)
		}
		i.foldReport(i.pr.parseReview(raw), required)
	}
	return nil
}
func (i *issue) foldReport(r report, required map[string]bool) {
	if r.stage == "" {
		return
	}
	i.pr.reports = append(i.pr.reports, r)
	for id := range r.votes {
		required[id] = true
	}
	for id := range r.blockers {
		required[id] = true
	}
	started := timeOf(i.entry["run_started_at"])
	if started.IsZero() || r.at.Before(started) || i.entry["stage"] != r.stage || r.at.Before(i.pr.current.at) || r.attempt != attempt(i.entry, r.stage) {
		return
	}
	i.pr.current = r
	actions := append(stringList(i.entry["run_actions"]), fmt.Sprintf("pr:%d", i.pr.num))
	if len(r.findings) > 0 {
		actions = append(actions, "findings:"+strings.Join(slices.Sorted(maps.Keys(r.findings)), ","))
	}
	for id, v := range r.votes {
		actions = append(actions, "verdict:"+id+" "+v)
	}
	for id := range r.blockers {
		actions = append(actions, "blocker:"+id)
	}
	slices.Sort(actions)
	i.entry["run_actions"] = slices.Compact(actions)
}
func (i *issue) verifyPush() error {
	old, head := str(i.entry["spawn_head"]), i.pr.head
	fixed := slices.Contains(slices.Collect(maps.Values(i.pr.current.votes)), "fixed")
	if !validOID(old) || old == head {
		if fixed {
			return errors.New("fixed verdict lacks a pushed descendant")
		}
		return nil
	}
	return i.descendant(old, head)
}

func (i *issue) descendant(old, head string) error {
	if !validOID(old) || !validOID(head) {
		return errors.New("unverified commit")
	}
	data, err := i.read("api", "repos/"+i.deliveryRepo()+"/compare/"+old+"..."+head)
	if err != nil {
		return errors.New("unverified ancestry")
	}
	if data["status"] == "ahead" && field(data["merge_base_commit"], "sha") == old {
		return nil
	}
	if data["status"] == "diverged" || data["status"] == "behind" {
		i.entry["head_rewrite"] = true
		i.ledger[i.key] = i.entry
		_ = i.log(row{"kind": "head-rewrite", "item": i.key, "stage": i.entry["stage"], "status": "fail", "error": "non-descendant push"})
		if err := i.add(escalated); err == nil && i.free(i.entry) {
			_ = i.drop(str(i.entry["lock"]))
		}
	}
	return errors.New("branch history requires verification")
}

func (i *issue) reported(stage string, n int, start, end time.Time) bool {
	for _, r := range slices.Backward(i.pr.reports) {
		if r.stage == stage && r.attempt == n && !r.at.Before(start) && !r.at.After(end) {
			return r.success()
		}
	}
	return false
}

// nextReview folds issue receipts chronologically. Returning "" requires the
// complete coding -> review -> adversary chain at the same live PR head.
func (i *issue) nextReview() string {
	if i.entry["repair"] != nil {
		return repairRequired
	}
	next := none
	var upstream time.Time
	for _, c := range i.comments {
		if !authored(c, workerLogin(i.cfg)) || edited(c) {
			continue
		}
		created := timeOf(c["created_at"])
		if created.IsZero() || created.After(time.Now()) {
			continue
		}
		if nextAction, ok := i.receipt(str(c["body"]), next, created, upstream); ok {
			next, upstream = nextAction, created
		}
	}
	return next
}
func (i *issue) receipt(body, next string, created, upstream time.Time) (string, bool) {
	stage, n, _ := i.pr.envelope(body)
	if stage == "" || attempt(i.entry, stage) != n || n < 1 {
		return "", false
	}
	record := obj(obj(i.entry["review_runs"])[stage])
	start := timeOf(record["started"])
	if start.IsZero() || created.Before(start) || start.Before(upstream) || record["pr"] != nil && number(record["pr"]) != i.pr.num {
		return "", false
	}
	if stage == "coding" {
		return toReview, i.entry[verifyHead] == nil || i.entry[verifyHead] == i.pr.head
	}
	if record["head"] != nil && record["head"] != i.pr.head || !i.reported(stage, n, start, created) {
		return "", false
	}
	if stage == "review" && next == toReview {
		return toAdversary, true
	}
	return "", stage == "adversary" && next == toAdversary
}
func (i *issue) repaired(c, repair row) bool {
	lines := reportLines(str(c["body"]))
	h := str(repair["H"])
	if len(lines) < 2 || !validOID(h) || h == i.pr.head || number(repair["pr"]) != i.pr.num || !strings.HasPrefix(lines[1], "Tests passed: ") {
		return false
	}
	m := regexp.MustCompile(`^Factory repair: H=([a-f0-9]{40}) B=([a-f0-9]{40}) N=([a-f0-9]{40})$`).FindStringSubmatch(lines[0])
	return m != nil && m[1] == h && validOID(m[2]) && m[3] == i.pr.head
}
