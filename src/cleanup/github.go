package cleanup

import (
	"errors"
	"fmt"
	"net/url"
	"os/exec"
	"path/filepath"
	"regexp"
	"software-factory/scan"
	"software-factory/spawn"
	"strconv"
	"strings"
)

const (
	doneLabel = "factory:done"
	prefix    = "factory:"
)

var (
	issueKey       = regexp.MustCompile(`^([\w-]+/([\w.-]+))#([1-9]\d*)$`)
	cardKey        = regexp.MustCompile(`^project:([\w-]+)/(\d+)/card/([\w-]+)$`)
	errBadResponse = errors.New("invalid GitHub data")
)

func github(args ...string) ([]byte, error) {
	cmd := spawn.NoConsole(exec.Command("gh"))
	cmd.Args = append(cmd.Args, args...)
	return cmd.Output()
}

func (p *plan) view(kind, repo, num, fields string) (row, error) {
	raw, err := p.gh(kind, "view", num, "--repo", repo, "--json", fields)
	var data row
	if err != nil || decode(raw, &data) != nil || data == nil {
		return nil, errBadResponse
	}
	return data, nil
}
func (p *plan) pages(endpoint string) ([]row, error) {
	raw, err := p.gh("api", "--paginate", "--slurp", endpoint)
	var pages [][]row
	if err != nil || decode(raw, &pages) != nil || len(pages) == 0 {
		return nil, errBadResponse
	}
	var out []row
	for _, page := range pages {
		if page == nil {
			return nil, errBadResponse
		}
		for _, r := range page {
			if r == nil {
				return nil, errBadResponse
			}
			out = append(out, r)
		}
	}
	return out, nil
}
func labels(issue row) (map[string]bool, error) {
	list, ok := issue["labels"].([]any)
	if !ok {
		return nil, errBadResponse
	}
	found := map[string]bool{}
	for _, v := range list {
		name := strings.ToLower(str(obj(v)["name"]))
		if name == "" {
			return nil, errBadResponse
		}
		if strings.HasPrefix(name, prefix) {
			found[name] = true
		}
	}
	return found, nil
}
func (p *plan) closed(repo string) error {
	issues, err := p.pages("repos/" + repo + "/issues?state=open&per_page=100")
	if err != nil {
		return err
	}
	for _, issue := range issues {
		if _, pr := issue["pull_request"]; pr {
			return keep("open pull request")
		}
		list, err := labels(issue)
		if err != nil {
			return err
		}
		if len(list) > 0 {
			return keep("open factory item")
		}
	}
	return nil
}

func (p *plan) done(it item, entry row) (bool, error) {
	issue, err := p.view("issue", it.repo, it.num, "number,state,labels")
	if err != nil {
		return false, err
	}
	list, err := labels(issue)
	if err != nil {
		return false, err
	}
	done := list[doneLabel]
	delete(list, doneLabel)
	if strconv.Itoa(number(issue["number"])) != it.num || issue["state"] != "CLOSED" || len(list) > 0 {
		return false, keep("issue active or locked")
	}
	if !done && (entry["phase"] != "terminal" || !oid.MatchString(str(entry["merge_sha"]))) {
		return false, keep("terminal proof missing")
	}
	return done, nil
}
func (p *plan) card(key string) error {
	m := cardKey.FindStringSubmatch(key)
	if m == nil || m[1] != obj(p.cfg.Raw["owners"])["org"] {
		return keep("unknown project")
	}
	const query = `query($id: ID!) { node(id: $id) { ... on ProjectV2Item { id isArchived
 project { number owner { ... on Organization { login } } }
 status: fieldValueByName(name: "Status") { ... on ProjectV2ItemFieldSingleSelectValue { name } } } } }`
	result, err := p.project(p.cfg, query, row{"id": m[3]})
	node := obj(result["node"])
	board := obj(node["project"])
	owner, status := obj(board["owner"]), obj(node["status"])
	if err != nil || board == nil || owner == nil || status == nil {
		return errBadResponse
	}
	if node["id"] != m[3] || node["isArchived"] != false || fmt.Sprint(board["number"]) != m[2] || owner["login"] != m[1] || status["name"] != "Done" {
		return keep("card not done")
	}
	return nil
}

func (p *plan) watched(repo string) bool {
	owner, _, _ := strings.Cut(repo, "/")
	for _, v := range obj(p.cfg.Raw["owners"]) {
		if strings.EqualFold(str(v), owner) {
			return true
		}
	}
	return false
}

// Keep issue closure checks on the origin. Branch, PR and clone ownership
// follow the scanner's verified delivery repository.
func delivery(key string, entry row) string {
	if repo, present := entry["pr_repo"]; present {
		return str(repo)
	}
	repo, _, _ := strings.Cut(key, "#")
	return repo
}

func (p *plan) deliveryRoot(key string, entry row) (string, string, error) {
	m := issueKey.FindStringSubmatch(delivery(key, entry) + "#1")
	if m == nil || !filepath.IsLocal(m[2]) || m[2] == "." || !p.watched(m[1]) {
		return "", "", keep("invalid or unwatched delivery repo")
	}
	return m[1], filepath.Join(p.cfg.Paths["local_root"], m[2]), nil
}

func (p *plan) target(key string, entry row) (item, bool, error) {
	m := issueKey.FindStringSubmatch(key)
	if m == nil {
		return item{}, true, p.card(key)
	}
	if !filepath.IsLocal(m[2]) || m[2] == "." || !p.watched(m[1]) {
		return item{}, false, keep("invalid or unwatched repo")
	}
	it := item{repo: m[1], num: m[3], branch: "factory-" + m[2] + "-" + m[3]}
	if set(entry["branch"]) && entry["branch"] != it.branch {
		return item{}, false, keep("branch ownership ambiguous")
	}
	done, err := p.done(it, entry)
	if err != nil {
		return item{}, false, err
	}
	it.repo, it.root, err = p.deliveryRoot(key, entry)
	if err != nil {
		return item{}, false, err
	}
	if err = p.available(it.root); err != nil {
		return item{}, false, err
	}
	return it, done, p.origin(it.root, it.repo)
}

func (p *plan) pullNumber(it item, pr any) (int, error) {
	owner, _, _ := strings.Cut(it.repo, "/")
	matches, err := p.pages("repos/" + it.repo + "/pulls?state=all&head=" + url.QueryEscape(owner+":"+it.branch) + "&per_page=100")
	if err != nil {
		return 0, err
	}
	n := number(pr)
	if set(pr) && n < 1 {
		return 0, errBadResponse
	}
	if n == 0 && len(matches) == 1 {
		n = number(matches[0]["number"])
	}
	for _, match := range matches {
		if match["state"] == "open" {
			return 0, keep("open pull request")
		}
		if match["state"] != "closed" || n <= 0 || number(match["number"]) != n {
			return 0, errBadResponse
		}
	}
	return n, nil
}

func (p *plan) merged(it item, pr any) (string, error) {
	n, err := p.pullNumber(it, pr)
	if err != nil || n == 0 {
		return "", err
	}
	data, err := p.view("pr", it.repo, strconv.Itoa(n), "number,state,isCrossRepository,headRefName,headRefOid,baseRefName")
	if err != nil {
		return "", err
	}
	if number(data["number"]) != n || data["state"] != "MERGED" || data["isCrossRepository"] != false || data["headRefName"] != it.branch || data["baseRefName"] != it.refs.defaultBranch {
		return "", keep("unverified merge")
	}
	tip := str(data["headRefOid"])
	if !oid.MatchString(tip) {
		return "", errBadResponse
	}
	return tip, scan.Reviewed(p.cfg, it.repo, n, tip, p.gh)
}
