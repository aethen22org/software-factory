package cleanup

import (
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
	"unicode/utf8"

	"software-factory/config"
	"software-factory/spawn"
)

const (
	heads    = "refs/heads/"
	origin   = "origin"
	dotGit   = ".git"
	head     = "HEAD"
	parse    = "rev-parse"
	listRefs = "for-each-ref"
	tree     = "worktree"
)

var (
	oid           = regexp.MustCompile(`^[0-9a-f]{40}$`)
	branchName    = regexp.MustCompile(`^[A-Za-z0-9._/-]{1,80}$`)
	errInvalidGit = errors.New("invalid Git evidence")
)

type refs struct{ ref, local, remote, base, defaultBranch string }

func git(dir string, args ...string) (string, error) {
	cmd := spawn.NoConsole(exec.Command("git", "--no-optional-locks", "--no-lazy-fetch", "--no-replace-objects"))
	cmd.Dir = dir
	cmd.Args = append(cmd.Args, args...)
	data, err := cmd.Output()
	if err != nil || !utf8.Valid(data) {
		return "", errInvalidGit
	}
	return strings.TrimRight(string(data), "\r\n"), nil
}

func (p *plan) location(root, expected string, args ...string) bool {
	path, err := p.git(root, append([]string{parse}, args...)...)
	return err == nil && config.Canonical(path) == config.Canonical(expected)
}
func (p *plan) origin(root, repo string) error {
	if _, err := directory(filepath.Join(root, dotGit)); err != nil {
		return err
	}
	if !p.location(root, root, "--show-toplevel") {
		return errInvalidGit
	}
	valid := regexp.MustCompile(`(?i)^(?:https://|ssh://git@|git@)github\.com[:/]` + regexp.QuoteMeta(repo) + `(?:\.git)?/?$`)
	for _, cmd := range [][]string{{"remote", "get-url", "--all", origin}, {"remote", "get-url", "--push", "--all", origin}} {
		url, err := p.git(root, cmd...)
		if err != nil || !valid.MatchString(url) {
			return errInvalidGit
		}
	}
	return nil
}

func (p *plan) remote(root, ref string) (refs, error) {
	output, err := p.git(root, "ls-remote", "--symref", origin, head, ref)
	if err != nil {
		return refs{}, err
	}
	r := refs{ref: ref}
	for _, line := range strings.Split(output, "\n") {
		value, name, ok := strings.Cut(strings.TrimSuffix(line, "\r"), "\t")
		if !ok || value == "" {
			return refs{}, errInvalidGit
		}
		switch {
		case name == head && strings.HasPrefix(value, "ref: "+heads) && r.defaultBranch == "":
			r.defaultBranch = strings.TrimPrefix(value, "ref: "+heads)
		case name == head && r.base == "" && oid.MatchString(value):
			r.base = value
		case name == ref && r.remote == "" && oid.MatchString(value):
			r.remote = value
		default:
			return refs{}, errInvalidGit
		}
	}
	if r.base == "" || !branchName.MatchString(r.defaultBranch) || strings.Contains(r.defaultBranch, "..") {
		return refs{}, errInvalidGit
	}
	return r, nil
}
func (p *plan) local(root, ref string) (string, error) {
	output, err := p.git(root, listRefs, "--format=%(refname) %(objectname) %(symref)", ref)
	if err != nil || output == "" {
		return "", err
	}
	fields := strings.Fields(output)
	if len(fields) != 2 || fields[0] != ref || !oid.MatchString(fields[1]) {
		return "", errInvalidGit
	}
	return fields[1], nil
}
func (p *plan) worktrees(root string) (map[string]string, error) {
	output, err := p.git(root, tree, "list", "--porcelain", "-z")
	if err != nil {
		return nil, err
	}
	trees := map[string]string{}
	for _, block := range strings.Split(strings.Trim(output, "\x00"), "\x00\x00") {
		fields := map[string]string{}
		for _, line := range strings.Split(block, "\x00") {
			key, value, _ := strings.Cut(line, " ")
			if _, duplicate := fields[key]; duplicate {
				return nil, errInvalidGit
			}
			fields[key] = value
		}
		name := config.Canonical(fields[tree])
		if _, duplicate := trees[name]; duplicate || !filepath.IsAbs(name) {
			return nil, errInvalidGit
		}
		trees[name] = fields["branch"]
	}
	return trees, nil
}
func (p *plan) unused(it item, except string) error {
	trees, err := p.worktrees(it.root)
	if err != nil {
		return err
	}
	for path, ref := range trees {
		if ref == it.refs.ref && path != config.Canonical(except) {
			return keep("branch checked out elsewhere")
		}
	}
	return nil
}

// Fetch missing ancestry only into an isolated repository. The user's object
// store, reflogs and tracking refs remain untouched during a preview.
func (p *plan) ancestry(it item, check func(string) error) error {
	if _, err := p.git(it.root, "cat-file", "-e", it.refs.base+"^{commit}"); err == nil {
		return check(it.root)
	}
	url, err := p.git(it.root, "ls-remote", "--get-url", origin)
	if err != nil {
		return err
	}
	evidence, err := os.MkdirTemp("", "factory-ancestry-*")
	if err != nil {
		return err
	}
	defer os.RemoveAll(evidence)
	if _, err = p.git(evidence, "init", "--bare", "-q"); err != nil {
		return err
	}
	if _, err = p.git(evidence, "fetch", "--no-tags", "--no-write-fetch-head", "-q", "--", url, heads+it.refs.defaultBranch+":refs/heads/evidence"); err != nil {
		return err
	}
	actual, err := p.git(evidence, parse, "refs/heads/evidence^{commit}")
	if err != nil || actual != it.refs.base {
		return errInvalidGit
	}
	return check(evidence)
}

func (p *plan) prove(evidence, base string, tips map[string]bool) error {
	for tip := range tips {
		if !oid.MatchString(tip) {
			return errInvalidGit
		}
		if _, err := p.git(evidence, "merge-base", "--is-ancestor", tip, base); err != nil {
			return keep("unverified commit")
		}
	}
	return nil
}
func (p *plan) branches(it *item, pr any) error {
	ref := heads + it.branch
	if _, err := p.git(it.root, "check-ref-format", ref); err != nil {
		return err
	}
	r, err := p.remote(it.root, ref)
	if err != nil {
		return err
	}
	if it.branch == r.defaultBranch {
		return keep("default branch")
	}
	if r.local, err = p.local(it.root, ref); err != nil {
		return err
	}
	it.refs = r
	merged, err := p.merged(*it, pr)
	if err != nil {
		return err
	}
	tips := map[string]bool{r.remote: true, r.local: true}
	if it.owner == it.root {
		tips[it.checkout.head] = true
	}
	delete(tips, "")
	delete(tips, merged)
	if len(tips) > 0 {
		if err = p.ancestry(*it, func(dir string) error { return p.prove(dir, r.base, tips) }); err != nil {
			return err
		}
	}
	return p.unused(*it, it.wt)
}

func (p *plan) deleteRemote(it item) error {
	r := it.refs
	if r.remote == "" {
		return nil
	}
	if p.apply {
		if _, err := p.git(it.root, "push", "--force-with-lease="+r.ref+":"+r.remote, origin, "--delete", r.ref); err != nil {
			return err
		}
		after, err := p.remote(it.root, r.ref)
		if err != nil || after.remote != "" {
			return errInvalidGit
		}
	}
	p.counts["branches_remote"]++
	return nil
}
func (p *plan) deleteLocal(it item) error {
	r := it.refs
	if r.local == "" {
		return nil
	}
	if p.apply {
		if err := p.unused(it, ""); err != nil {
			return err
		}
		if _, err := p.git(it.root, "update-ref", "--no-deref", "-d", r.ref, r.local); err != nil {
			return err
		}
		after, err := p.local(it.root, r.ref)
		if err != nil || after != "" {
			return errInvalidGit
		}
	}
	p.counts["branches_local"]++
	return nil
}
