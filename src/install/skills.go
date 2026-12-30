package install

import (
	"errors"
	"io"
	"path/filepath"
	"regexp"
	"strings"

	"software-factory/config"
)

var factoryOrigin = regexp.MustCompile(`(?i)^(?:https://|ssh://git@|git@)github\.com[:/]aethen22org/software-factory(?:\.git)?/?$`)

// ReconcileSkills runs only after the installed job's enablement check. Compare
// local Git objects first. A clean tick needs no extra network round trip.
func ReconcileSkills(cfg config.Config) error {
	if !cfg.Installed || config.WorkerContext(cfg) {
		return errors.New("skill repair requires the installed factory job")
	}
	if cfg.Raw["sync_surface"] == nil {
		return nil
	}
	repo := repository(cfg.Root)
	r, err := repo.skillPlan(cfg)
	if err != nil || len(r.updates) == 0 {
		return err
	}
	url, err := repo.git("remote", "get-url", "--all", "origin")
	if err != nil || !factoryOrigin.MatchString(url) {
		return errors.New("skill repair requires the factory origin")
	}
	branch, err := repo.git("symbolic-ref", "--short", "HEAD")
	if err != nil || branch != mainBranch {
		return errors.New("skill repair requires main")
	}
	// apply verifies that origin's default branch is main at this exact
	// commit before writing, and logs the repair without changing the digest.
	return r.apply(cfg, io.Discard)
}

func skillRoots(cfg config.Config) (map[string]string, error) {
	roots, err := surface(cfg, "sync_surface")
	if err != nil {
		return nil, err
	}
	for prefix, path := range roots {
		if !strings.HasPrefix(prefix, "skills/") {
			delete(roots, prefix)
			continue
		}
		if config.Canonical(path) != config.Canonical(filepath.Join(cfg.Home, prefix)) {
			return nil, errors.New("unexpected managed skill destination")
		}
	}
	return roots, nil
}

func (repo repository) skillPlan(cfg config.Config) (*result, error) {
	roots, err := skillRoots(cfg)
	if err != nil {
		return nil, err
	}
	sha, err := repo.git("rev-parse", "HEAD")
	if err != nil {
		return nil, err
	}
	objects, err := repo.tree(sha, append(keys(roots), configFile)...)
	if err != nil {
		return nil, err
	}
	blobs, err := repo.blobs(objects)
	if err != nil {
		return nil, err
	}
	if err = approved(cfg, blobs[configFile], false); err != nil {
		return nil, err
	}
	delete(blobs, configFile)
	p := inventory(cfg, roots, blobs, nil)
	if len(p.blockers) != 0 || len(p.empty) != 0 {
		return nil, errors.New("unsafe or missing managed skill source or destination")
	}
	r := &result{plan: p, sha: sha, updates: map[string][]byte{}, details: map[string]string{}}
	return r, r.compare(blobs, "")
}
