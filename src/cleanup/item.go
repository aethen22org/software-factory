package cleanup

import (
	"path/filepath"
	"reflect"
	"strings"

	"software-factory/config"
)

type item struct {
	repo, num, root, branch, owner, wt string
	files                              map[string]stamp
	refs                               refs
	checkout                           checkout
}
type checkout struct {
	head, branch, id       string
	spec, binary, coverage stamp
}

func (p *plan) registered(it item) error {
	trees, err := p.worktrees(it.owner)
	if err != nil {
		return err
	}
	_, exists := trees[config.Canonical(it.wt)]
	if !exists || !p.location(it.wt, it.wt, "--show-toplevel") || !p.location(it.wt, filepath.Join(it.owner, dotGit), "--path-format=absolute", "--git-common-dir") {
		return errInvalidGit
	}
	return nil
}
func (p *plan) worktree(it *item, key string, entry row) error {
	path := filepath.Join(p.cfg.Runs, "wt-"+safe(key))
	if err := direct(path); err != nil {
		return err
	}
	claimed := str(entry[tree])
	if set(entry[tree]) && (direct(claimed) != nil || config.Canonical(claimed) != config.Canonical(path)) {
		return errInvalidFile
	}
	if !exists(path) {
		return nil
	}
	if _, err := file(filepath.Join(path, dotGit)); err != nil || claimed == "" {
		return errInvalidFile
	}
	owner := it.root
	if owner == "" {
		owner = p.cfg.Root
	}
	if set(entry["worktree_repo"]) {
		owner = str(entry["worktree_repo"])
	}
	if direct(owner) != nil || config.Canonical(owner) != config.Canonical(p.cfg.Root) && config.Canonical(owner) != config.Canonical(it.root) {
		return errInvalidFile
	}
	for _, critical := range []string{p.cfg.Root, p.cfg.Paths["local_root"], p.cfg.Runs, p.cfg.State} {
		if config.Within(path, critical) {
			return errInvalidFile
		}
	}
	it.owner, it.wt = owner, path
	if config.Canonical(owner) == config.Canonical(it.root) {
		it.owner = it.root
	}
	return p.registered(*it)
}

func (p *plan) spec(it item) (string, stamp, error) {
	if it.num == "" {
		return "", stamp{}, nil
	}
	rel := "docs/specs/issue-" + it.num + ".md"
	path := filepath.Join(it.wt, rel)
	if err := direct(path); err != nil {
		return "", stamp{}, err
	}
	if !exists(path) {
		return "", stamp{}, nil
	}
	for _, query := range [][]string{{"ls-files", "--cached", "--", rel}, {"ls-tree", "--name-only", head, "--", rel}} {
		out, err := p.git(it.wt, query...)
		if err != nil || out != "" {
			return "", stamp{}, keep("tracked or invalid spec")
		}
	}
	info, err := file(path)
	return rel, info, err
}

func (p *plan) cleanTree(path, spec string) error {
	return p.inspectTree(path, spec, nil)
}

func (p *plan) inspectTree(path, spec string, outputs *checkout) error {
	index, err := p.git(path, "ls-files", "-v", "--stage", "-z")
	if err != nil {
		return err
	}
	for _, line := range strings.Split(index, "\x00") {
		if line != "" && (!strings.HasPrefix(line, "H ") || strings.HasPrefix(line, "H 160000 ")) {
			return keep("index hides local work")
		}
		_, name, _ := strings.Cut(line, "\t")
		if outputs != nil && (name == coverageFile || name == binaryFile) {
			return keep("tracked factory output")
		}
	}
	status, err := p.git(path, "status", "--porcelain=v1", "-z", "--ignored", "--untracked-files=all", "--ignore-submodules=none")
	if err != nil {
		return err
	}
	return checkStatus(path, status, spec, outputs)
}
func (p *plan) checkout(it item) (checkout, error) {
	if it.wt == "" {
		return checkout{}, nil
	}
	id, err := directory(it.wt)
	if err != nil {
		return checkout{}, err
	}
	if err = p.registered(it); err != nil {
		return checkout{}, err
	}
	tip, err := p.git(it.wt, parse, head)
	if err != nil || !oid.MatchString(tip) {
		return checkout{}, errInvalidGit
	}
	branch, err := p.git(it.wt, parse, "--symbolic-full-name", head)
	if err != nil || branch != head && (it.owner != it.root || branch != heads+it.branch) {
		return checkout{}, keep("different worktree branch")
	}
	rel, spec, err := p.spec(it)
	if err != nil {
		return checkout{}, err
	}
	c := checkout{head: tip, branch: branch, id: id, spec: spec}
	var outputs *checkout
	if it.num != "" && it.repo == "aethen22org/software-factory" && it.owner == it.root && config.Canonical(it.root) == config.Canonical(p.cfg.Root) {
		outputs = &c
	}
	if err = p.inspectTree(it.wt, rel, outputs); err != nil {
		return checkout{}, err
	}
	if it.owner != it.root {
		if _, err = p.git(it.owner, "merge-base", "--is-ancestor", tip, "refs/remotes/origin/HEAD"); err != nil {
			return checkout{}, err
		}
	}
	return c, nil
}

func (p *plan) prepare(key string) (item, error) {
	if err := p.eligible(key); err != nil {
		return item{}, err
	}
	entry := obj(p.ledger[key])
	it, done, err := p.target(key, entry)
	if err != nil {
		return item{}, err
	}
	if err = p.worktree(&it, key, entry); err != nil {
		return item{}, err
	}
	if it.files, err = p.scratch(key); err != nil {
		return item{}, err
	}
	if !done && (it.wt != "" || len(it.files) > 0 || config.Canonical(it.root) != config.Canonical(p.cfg.Root)) {
		return item{}, keep("Done required for disposal")
	}
	if err = p.exclusive(key, it); err != nil {
		return item{}, err
	}
	if it.checkout, err = p.checkout(it); err != nil {
		return item{}, err
	}
	if it.repo != "" {
		if err = p.branches(&it, entry["pr"]); err != nil {
			return item{}, err
		}
		if !done && (it.refs.local != "" || it.refs.remote != "") {
			return item{}, keep("Done required for branch disposal")
		}
	}
	return it, nil
}
func (p *plan) check(key string, it item) error {
	checkout, err := p.checkout(it)
	if err != nil {
		return err
	}
	if checkout != it.checkout {
		return keep("worktree changed")
	}
	return p.activity(key, it.files)
}
func (p *plan) removeWorktree(key string, it item) error {
	if it.wt == "" {
		return nil
	}
	args := []string{tree, "remove"}
	if it.checkout.spec.id != "" {
		args = append(args, "--force")
	}
	if p.apply {
		if err := p.check(key, it); err != nil {
			return err
		}
		if _, err := p.git(it.owner, append(args, it.wt)...); err != nil {
			return err
		}
		if exists(it.wt) {
			return errInvalidFile
		}
	}
	p.counts["worktrees_removed"]++
	for _, f := range []stamp{it.checkout.spec, it.checkout.binary, it.checkout.coverage} {
		if f.id != "" {
			p.counts[filesRemoved]++
		}
	}
	return nil
}
func (p *plan) recheck(key string, it item) error {
	fresh, err := p.prepare(key)
	if err != nil {
		return err
	}
	if !reflect.DeepEqual(fresh, it) {
		return errInvalidFile
	}
	if it.repo != "" {
		return p.origin(it.root, it.repo)
	}
	return nil
}
func (p *plan) execute(key string, it item) error {
	if p.apply {
		if err := p.recheck(key, it); err != nil {
			return err
		}
	}
	if err := p.check(key, it); err != nil {
		return err
	}
	if err := p.deleteRemote(it); err != nil {
		return err
	}
	if err := p.removeWorktree(key, it); err != nil {
		return err
	}
	if err := p.activity(key, it.files); err != nil {
		return err
	}
	if err := p.deleteLocal(it); err != nil {
		return err
	}
	if err := p.activity(key, it.files); err != nil {
		return err
	}
	return p.removeFiles(it.files)
}
