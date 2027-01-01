package scan

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"maps"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"
)

// gh --paginate prints one JSON array per page. Never accept a partially
// decoded prefix. Unreadable approvals or comments must hold the whole gate.
func (e *engine) pages(path string) ([]row, error) {
	raw, err := e.gh("api", "--paginate", path)
	if err != nil {
		return nil, err
	}
	d := json.NewDecoder(bytes.NewReader(raw))
	d.UseNumber()
	var all []row
	for {
		var page []row
		err = d.Decode(&page)
		if err == io.EOF && all != nil {
			return all, nil
		}
		if err != nil || page == nil || slices.ContainsFunc(page, func(r row) bool { return r == nil }) {
			return nil, errors.New("invalid or incomplete GitHub response")
		}
		if all == nil {
			all = []row{}
		}
		all = append(all, page...)
	}
}
func (e *engine) read(args ...string) (row, error) {
	raw, err := e.gh(args...)
	if err != nil {
		return nil, err
	}
	var r row
	if decode(raw, &r) != nil || r == nil {
		return nil, errors.New("missing GitHub object")
	}
	return r, nil
}

const (
	addLabel   = "--add-label"
	repoOption = "--repo"
	jsonOption = "--json"
)

func (e *engine) owned(source, owner string) ([]row, error) {
	if source == "org" {
		return e.pages("orgs/" + owner + "/repos")
	}
	raw, err := e.gh("repo", "list", owner, "--limit", "1000", jsonOption, "nameWithOwner")
	var data []row
	if err != nil || decode(raw, &data) != nil {
		return nil, errors.New("listing failed")
	}
	return data, nil
}
func (e *engine) repositories() []string {
	repos := map[string]bool{}
	for _, source := range []string{"personal", "org"} {
		owner := field(e.cfg.Raw["owners"], source)
		if owner == "" {
			continue
		}
		data, err := e.owned(source, owner)
		if err != nil || data == nil {
			e.problem(source + " repositories unavailable")
			continue
		}
		for _, r := range data {
			name := str(r["full_name"])
			if source == "personal" {
				name = str(r["nameWithOwner"])
			}
			login, _, _ := strings.Cut(name, "/")
			if strings.EqualFold(login, owner) && issueKey.MatchString(name+"#1") {
				repos[name] = true
			}
		}
	}
	return slices.Sorted(maps.Keys(repos))
}

var teamRE = regexp.MustCompile(`^([\w-]+)/([\w.-]+)$`)
var loginRE = regexp.MustCompile(`^[a-z0-9][a-z0-9-]*$`)

func (e *engine) operator(login string) bool {
	login = strings.ToLower(login)
	if !loginRE.MatchString(login) {
		return false
	}
	if ok, found := e.members[login]; found {
		return ok
	}
	if e.cfg.Raw["operator_team"] == nil && e.cfg.Raw["worker_login"] == nil {
		return strings.EqualFold(login, str(e.cfg.Raw["gate_owner"]))
	}
	team := teamRE.FindStringSubmatch(str(e.cfg.Raw["operator_team"]))
	if team == nil {
		return false
	}
	info, err := e.read("api", "orgs/"+team[1]+"/teams/"+team[2]+"/memberships/"+login)
	e.members[login] = err == nil && info["state"] == "active"
	return e.members[login]
}

type issue struct {
	*engine
	ciPin                                     *string
	key, repo, author, phase, action, display string
	target                                    string
	num                                       int
	raw, entry, approved, meta, operatorMeta  row
	labels, prune, threads                    []string
	comments, events                          []row
	sig                                       signal
	pr                                        *pull
}

func labelsOf(r row) ([]string, error) {
	values, ok := r["labels"].([]any)
	if !ok {
		return nil, errors.New("missing label list")
	}
	labels := make([]string, 0, len(values))
	for _, item := range values {
		label := field(item, "name")
		if label == "" {
			return nil, errors.New("invalid label")
		}
		labels = append(labels, label)
	}
	slices.Sort(labels)
	return labels, nil
}
func (e *engine) issue(repo string, raw row) (*issue, error) {
	num := number(raw["number"])
	key := fmt.Sprintf("%s#%d", repo, num)
	labels, err := labelsOf(raw)
	if !issueKey.MatchString(key) || err != nil || raw["pull_request"] != nil {
		return nil, errors.New("invalid issue identity")
	}
	entry := e.ledger[key]
	if entry == nil {
		entry = row{}
	}
	return &issue{engine: e, key: key, repo: repo, num: num, raw: raw, author: field(raw["user"], "login"),
		labels: labels, entry: entry, approved: row{}, meta: row{}, action: none}, nil
}

func (e *engine) current(key string) (*issue, error) {
	parts := issueKey.FindStringSubmatch(key)
	if parts == nil {
		return nil, errors.New("invalid issue key")
	}
	raw, err := e.read("api", "repos/"+parts[1]+"/issues/"+parts[2])
	if err != nil || strconv.Itoa(number(raw["number"])) != parts[2] || (raw["state"] != "open" && raw["state"] != "closed") {
		return nil, errors.New("issue changed or unreadable")
	}
	return e.issue(parts[1], raw)
}
func (i *issue) endpoint() string { return "repos/" + i.repo + "/issues/" + strconv.Itoa(i.num) }
func (i *issue) edit(op string, labels ...string) error {
	args := []string{"issue", "edit", strconv.Itoa(i.num), repoOption, i.repo}
	for _, label := range labels {
		if label != "" && (op == addLabel) != slices.Contains(i.labels, label) {
			args = append(args, op, label)
		}
	}
	if len(args) == 5 {
		return nil
	}
	if _, err := i.gh(args...); err != nil {
		_ = i.log(row{"kind": "prune", "item": i.key, "status": "fail", "error": op + " " + strings.Join(labels, ",")})
		return fmt.Errorf("label update %s failed", op)
	}
	for _, label := range labels {
		if op == addLabel && !slices.Contains(i.labels, label) {
			i.labels = append(i.labels, label)
		}
		if op == "--remove-label" {
			i.labels = slices.DeleteFunc(i.labels, func(s string) bool { return s == label })
		}
	}
	slices.Sort(i.labels)
	return nil
}
func (i *issue) add(label string) error      { return i.edit(addLabel, label) }
func (i *issue) drop(labels ...string) error { return i.edit("--remove-label", labels...) }

const bot = "<!-- factory-bot -->"
const ping = "<!-- factory-bot ping -->"

func (i *issue) post(body, marker string) error {
	_, err := i.gh("issue", "comment", strconv.Itoa(i.num), repoOption, i.repo, "--body", body+"\n"+marker)
	return err
}
func timestamp(r row) time.Time {
	at := timeOf(r["created_at"])
	if at.IsZero() {
		at = timeOf(r["updated_at"])
	}
	return at
}
func actor(name string, r row) row {
	return row{"actor": name, "ts": timestamp(r).UTC().Format(time.RFC3339Nano)}
}
func latestBot(comments []row) time.Time {
	var latest time.Time
	for _, c := range comments {
		if strings.HasSuffix(strings.TrimSpace(str(c["body"])), bot) && timestamp(c).After(latest) {
			latest = timestamp(c)
		}
	}
	return latest
}
func (i *issue) labelActor(name string, last time.Time) row {
	for _, r := range slices.Backward(i.events) {
		if field(r["label"], "name") != name {
			continue
		}
		if r["event"] == "unlabeled" {
			return nil
		}
		if r["event"] != "labeled" {
			continue
		}
		who := field(r["actor"], "login")
		if who == "" {
			who = field(r["user"], "login")
		}
		if timestamp(r).After(last) && !timestamp(r).After(time.Now()) && i.operator(who) {
			return actor(who, r)
		}
		return nil
	}
	return nil
}

func (i *issue) gates() map[string]string {
	result := map[string]string{}
	for k, v := range obj(i.cfg.Raw["approve_labels"]) {
		result[k] = str(v)
	}
	if label := str(i.cfg.Raw["abort_label"]); label != "" {
		result["abort"] = label
	}
	return result
}
func (i *issue) approvals() error {
	var err error
	i.comments, err = i.pages(i.endpoint() + "/comments")
	if err != nil {
		return errors.New("unreadable issue comments")
	}
	// Only the configured worker can set a bot timestamp or contribute
	// evidence. Operator guidance and commands remain subject to membership.
	i.comments = slices.DeleteFunc(i.comments, func(c row) bool {
		return !authored(c, workerLogin(i.cfg)) && !i.human(c)
	})
	gates := i.gates()
	last := latestBot(i.comments)
	i.sig = i.command()
	if i.sig.kind == abortAction || i.needsEvents(gates) {
		i.events, err = i.pages(i.endpoint() + "/events")
		if err != nil {
			return errors.New("unreadable issue events")
		}
	}
	if err = i.labelApprovals(gates, last); err != nil {
		return err
	}
	i.commandApproval(last)
	if stage := str(i.entry["stage"]); i.approved[abortAction] != true && (stage == "coding" || reviewStage(stage) || i.entry["pr_repo"] != nil) {
		return i.bindDelivery()
	}
	return nil
}

func (i *issue) commandApproval(last time.Time) {
	if i.sig.kind == abortAction {
		// A worker can post after the stop request. Reopening the issue,
		// however, retires every previous abort comment.
		last = time.Time{}
		for _, event := range i.events {
			if event["event"] == "reopened" {
				last = timestamp(event)
			}
		}
	}
	if i.sig.at.After(last) && i.sig.at.After(timeOf(obj(i.meta[i.sig.kind])["ts"])) && slices.Contains([]string{"triage", "spec", "merge", abortAction}, i.sig.kind) {
		i.approved[i.sig.kind], i.meta[i.sig.kind] = true, i.sig.meta
	}
}

func (i *issue) labelApprovals(gates map[string]string, last time.Time) error {
	for gate, label := range gates {
		if !slices.Contains(i.labels, label) || slices.Contains(i.labels, working+gate) {
			continue
		}
		// A later worker report invalidates approvals, never a standing stop request.
		after := last
		if gate == abortAction {
			after = time.Time{}
		}
		if meta := i.labelActor(label, after); meta != nil {
			i.approved[gate], i.meta[gate] = true, meta
		} else if gate == abortAction {
			return errors.New("unverified abort label")
		}
	}
	return nil
}
func (i *issue) needsEvents(gates map[string]string) bool {
	if strings.HasSuffix(i.phase, inFlight) || i.phase == "escalated" {
		return true
	}
	for _, label := range gates {
		if slices.Contains(i.labels, label) {
			return true
		}
	}
	return false
}

type signal struct {
	kind, stage, notes string
	id                 int
	at                 time.Time
	meta               row
}

func (s signal) tuple() any {
	if s.kind == "" {
		return nil
	}
	tag := s.kind
	if s.kind == "revise" || s.kind == "rerun" {
		tag += ":" + s.stage + ":" + s.notes
	}
	return []any{tag, s.id}
}
func parseSignal(raw row, body string) signal {
	body = strings.TrimSpace(strings.ReplaceAll(body, "\r\n", "\n"))
	first, rest, _ := strings.Cut(body, "\n")
	first = strings.TrimSpace(first)
	if first == "" {
		return signal{}
	}
	for action, v := range obj(raw["approve_comments"]) {
		if strings.EqualFold(first, str(v)) {
			return signal{kind: action}
		}
	}
	if prefix := str(raw["revise_prefix"]); prefix != "" {
		re := regexp.MustCompile(`(?is)^` + regexp.QuoteMeta(prefix) + `(?:(?:-|[ \t]+)(triage|spec))?[ \t]*:(.*)$`)
		if m := re.FindStringSubmatch(body); m != nil && strings.TrimSpace(m[2]) != "" {
			return signal{kind: "revise", stage: strings.ToLower(m[1]), notes: strings.TrimSpace(m[2])}
		}
	}
	prefix := str(raw["rerun_prefix"])
	if prefix == "" || len(first) <= len(prefix) || !strings.EqualFold(first[:len(prefix)], prefix) {
		return signal{}
	}
	stage, notes, _ := strings.Cut(first[len(prefix):], ":")
	stage = strings.ToLower(strings.TrimSpace(stage))
	if !validStage(stage) {
		return signal{}
	}
	return signal{kind: "rerun", stage: stage, notes: strings.TrimSpace(strings.TrimSpace(notes) + " " + strings.TrimSpace(strings.ReplaceAll(rest, "\n", " ")))}
}
func (i *issue) human(c row) bool {
	body := str(c["body"])
	return body != "" && !strings.Contains(body, bot) && !strings.Contains(body, ping) && i.operator(field(c["user"], "login"))
}
func (i *issue) command() signal {
	for _, c := range slices.Backward(i.comments) {
		sig := parseSignal(i.cfg.Raw, str(c["body"]))
		if sig.kind == "" || !i.human(c) {
			continue
		}
		sig.id = number(c["id"])
		sig.at = timestamp(c)
		if sig.id <= 0 || sig.at.IsZero() || sig.at.After(time.Now()) {
			return signal{}
		}
		sig.meta = actor(field(c["user"], "login"), c)
		return sig
	}
	return signal{}
}
