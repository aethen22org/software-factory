package cleanup

import (
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strings"

	"software-factory/config"
)

var errQuarantined = errors.New("occupied clone quarantine")

const movedName = "checkout"

type receipt struct {
	Repo  string `json:"repo"`
	Slot  string `json:"slot"`
	Clone string `json:"clone"`
	Git   string `json:"git"`
}
type snapshot struct {
	clone, git, head, refs string
}

func (p *plan) reservation(root string) (string, string) {
	return root + ".quarantine", filepath.Join(p.cfg.State, "clone-quarantine-"+filepath.Base(root)+".json")
}
func (p *plan) available(root string) error {
	slot, journal := p.reservation(root)
	for _, path := range []string{root, slot, journal} {
		if err := direct(path); err != nil {
			return err
		}
	}
	if exists(slot) || exists(journal) {
		return errQuarantined
	}
	return nil
}
func identities(repo, slot, path string) (receipt, error) {
	var err error
	r := receipt{Repo: repo}
	if r.Slot, err = directory(slot); err != nil {
		return receipt{}, err
	}
	if r.Clone, err = directory(path); err != nil {
		return receipt{}, err
	}
	r.Git, err = directory(filepath.Join(path, dotGit))
	return r, err
}

func (p *plan) recover(key string) error {
	if err := p.eligible(key); err != nil {
		return err
	}
	m := issueKey.FindStringSubmatch(key)
	if m == nil || !filepath.IsLocal(m[2]) || m[2] == "." || !p.watched(m[1]) {
		return errQuarantined
	}
	repo, root, err := p.deliveryRoot(key, obj(p.ledger[key]))
	if err != nil {
		return errQuarantined
	}
	return p.restore(repo, root)
}
func (p *plan) restore(repo, root string) error {
	slot, journal := p.reservation(root)
	moved := filepath.Join(slot, movedName)
	if exists(root) || direct(root) != nil {
		return errQuarantined
	}
	raw, err := read(journal)
	var r receipt
	if err != nil || decode(raw, &r) != nil {
		return errQuarantined
	}
	actual, err := identities(repo, slot, moved)
	if err != nil || r != actual {
		return errQuarantined
	}
	if err = p.origin(moved, repo); err != nil || exists(root) {
		return errQuarantined
	}
	if err = os.Rename(moved, root); err != nil {
		return err
	}
	if err = os.Remove(slot); err != nil {
		return err
	}
	return os.Remove(journal)
}
func record(journal string, r receipt) error {
	f, err := os.OpenFile(filepath.Clean(journal), os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600)
	if err != nil {
		return err
	}
	if err = json.NewEncoder(f).Encode(r); err == nil {
		err = f.Sync()
	}
	return errors.Join(err, f.Close())
}

func (p *plan) quarantine(it item, initial snapshot, check func(string) (snapshot, error)) error {
	root := it.root
	slot, journal := p.reservation(root)
	if err := os.Mkdir(slot, 0700); err != nil {
		return err
	}
	r, err := identities(it.repo, slot, root)
	if err != nil || r.Clone != initial.clone || r.Git != initial.git {
		return errQuarantined
	}
	if err = record(journal, r); err != nil {
		return err
	}
	moved := filepath.Join(slot, movedName)
	if exists(moved) {
		return errQuarantined
	}
	if err = os.Rename(root, moved); err != nil {
		return err
	}
	if err = disposeMoved(root, slot, r, initial, check); err != nil {
		return errors.Join(err, p.restore(it.repo, root))
	}
	if err = os.Remove(slot); err != nil {
		return err
	}
	return os.Remove(journal)
}

func disposeMoved(root, slot string, r receipt, initial snapshot, check func(string) (snapshot, error)) error {
	moved := filepath.Join(slot, movedName)
	final, err := check(moved)
	if err != nil {
		return err
	}
	actual, err := identities(r.Repo, slot, moved)
	if err != nil || actual != r || exists(root) || final != initial {
		return errQuarantined
	}
	dir, err := os.OpenRoot(slot)
	if err != nil {
		return err
	}
	defer dir.Close()
	if err = dir.RemoveAll(movedName); err != nil {
		return err
	}
	if exists(moved) || exists(root) {
		return errQuarantined
	}
	return nil
}
func (p *plan) workers(group []string) error {
	for _, key := range group {
		files := p.items[key].files
		if p.apply {
			for _, f := range files {
				if f.pid > 0 && !p.dead(f.pid) {
					return keep("scratch PID reused")
				}
			}
			files = nil
		}
		if err := p.activity(key, files); err != nil {
			return err
		}
	}
	return nil
}

func (p *plan) cloneState(path, evidence, base string, skip map[string]bool) (snapshot, error) {
	trees, err := p.worktrees(path)
	if err != nil {
		return snapshot{}, err
	}
	for other := range trees {
		if other != config.Canonical(path) && !skip[other] {
			return snapshot{}, keep("other worktrees")
		}
	}
	tip, err := p.git(path, parse, head)
	if err != nil {
		return snapshot{}, err
	}
	all, err := p.git(path, listRefs, "--format=%(refname) %(objectname)")
	if err != nil {
		return snapshot{}, err
	}
	tips := map[string]bool{tip: true}
	for _, line := range strings.Split(all, "\n") {
		ref, id, _ := strings.Cut(strings.TrimSuffix(line, "\r"), " ")
		if strings.HasPrefix(ref, "refs/remotes/origin/") || skip[ref] {
			continue
		}
		if !strings.HasPrefix(ref, heads) {
			return snapshot{}, keep("other local refs")
		}
		tips[id] = true
	}
	if err = p.prove(evidence, base, tips); err != nil {
		return snapshot{}, err
	}
	if err = p.cleanTree(path, ""); err != nil {
		return snapshot{}, err
	}
	clone, err := directory(path)
	if err != nil {
		return snapshot{}, err
	}
	gitID, err := directory(filepath.Join(path, dotGit))
	return snapshot{clone, gitID, tip, all}, err
}

func (p *plan) verifyClone(it item, group []string, evidence string) error {
	skip := map[string]bool{}
	if !p.apply {
		for _, key := range group {
			removed := p.items[key]
			skip[config.Canonical(removed.wt)] = true
			skip[removed.refs.ref] = true
		}
	}
	check := func(path string) (snapshot, error) {
		if err := p.origin(path, it.repo); err != nil {
			return snapshot{}, err
		}
		source := evidence
		if source == it.root {
			source = path
		}
		state, err := p.cloneState(path, source, it.refs.base, skip)
		if err != nil {
			return snapshot{}, err
		}
		return state, p.workers(group)
	}
	initial, err := check(it.root)
	if err != nil {
		return err
	}
	for range 2 {
		if err = p.closed(it.repo); err != nil {
			return err
		}
		current, err := check(it.root)
		if err != nil {
			return err
		}
		if current != initial {
			return keep("clone changed")
		}
	}
	if !p.apply {
		return nil
	}
	return p.quarantine(it, initial, check)
}
func (p *plan) removeClone(repo string, group []string) error {
	it := p.items[group[0]]
	if it.repo != repo || p.cfg.Root == "" {
		return errInvalidFile
	}
	if config.Within(it.root, p.cfg.Root) || config.Within(p.cfg.Root, it.root) {
		return nil
	}
	if err := p.available(it.root); err != nil {
		return err
	}
	if err := p.origin(it.root, repo); err != nil {
		return err
	}
	err := p.ancestry(it, func(evidence string) error { return p.verifyClone(it, group, evidence) })
	if err == nil {
		p.counts["clones_removed"]++
	}
	return err
}
