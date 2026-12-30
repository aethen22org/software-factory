package install

import (
	"bytes"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"

	"software-factory/config"
)

const strataHelper = "skills/strata-first/scripts/strata.py"
const adapterTip = "23dd62f2d7a7bac01a516c18da2ebdc1916c7216"

// The adapters replaced two earlier commands at the same installed paths.
var adapterSources = map[string]string{
	"scripts/daily-review-job.py": "src/cron/daily-review-job.py",
	"scripts/factory-scan.py":     "src/cron/factory-scan.py",
	"scripts/factory_entry.py":    "src/cron/factory_entry.py",
	"scripts/hermes_review.py":    "src/cron/hermes_review.py",
}

// A one-time upgrade can move unchanged copies of Python commands that
// disappeared from main. Do not infer ownership of other runtime files.
func (p *plan) classifyLegacy(cfg config.Config) error {
	if len(p.pending) == 0 {
		return nil
	}
	repo := repository(cfg.Root)
	// Missing history grants no retirement authority for that release.
	previous, _ := repo.tree(legacyTip, rootScripts, strataHelper)
	adapters, _ := repo.tree(adapterTip, "src/cron")
	candidates := map[string]string{}
	for name, path := range p.pending {
		if !strings.HasSuffix(name, ".py") || config.Canonical(path) != config.Canonical(filepath.Join(cfg.Home, filepath.FromSlash(name))) {
			continue
		}
		if previous[name] != "" {
			candidates[name] = previous[name]
		}
		if src := adapterSources[name]; adapters[src] != "" {
			candidates[src] = adapters[src]
		}
	}
	old := map[string][]byte{}
	if len(candidates) > 0 {
		var err error
		old, err = repo.blobs(candidates)
		if err != nil {
			return err
		}
	}
	return p.matchLegacy(cfg, old)
}

func matchingTip(name, path string, old map[string][]byte) (string, error) {
	if name != strataHelper && !strings.HasPrefix(name, rootScripts+"/") {
		return "", nil
	}
	command, known := old[name]
	adapter, mapped := old[adapterSources[name]]
	if !known && !mapped {
		return "", nil
	}
	have, err := os.ReadFile(filepath.Clean(path))
	if err != nil {
		return "", err
	}
	if known && bytes.Equal(have, command) {
		return legacyTip, nil
	}
	if mapped && bytes.Equal(have, adapter) {
		return adapterTip, nil
	}
	return "", nil
}

func (p *plan) matchLegacy(cfg config.Config, old map[string][]byte) error {
	for _, name := range keys(p.pending) {
		tip, err := matchingTip(name, p.pending[name], old)
		if err != nil {
			return err
		}
		if tip == "" {
			p.blockers = append(p.blockers, "STRAY-RUNTIME "+name)
			continue
		}
		target := filepath.Join(cfg.State, "retired-python", tip, filepath.FromSlash(name))
		if !safePath(cfg.State, target, true) || config.Within(cfg.Home, target) || !config.Within(cfg.Root, target) {
			return fmt.Errorf("DESTINATION-PROTECTED %s", name)
		}
		if _, err := os.Lstat(target); !os.IsNotExist(err) {
			return fmt.Errorf("retain existing retired copy %s", name)
		}
		p.retire[name] = target
	}
	return nil
}

func (p *plan) retireScripts(cfg config.Config) error {
	if len(p.retire) == 0 {
		return nil
	}
	// Revalidate immediately before moving. Modified files remain in place.
	snapshot := &plan{pending: p.pending, retire: map[string]string{}}
	if err := snapshot.classifyLegacy(cfg); err != nil {
		return err
	}
	for _, name := range keys(p.retire) {
		from, to := p.pending[name], p.retire[name]
		if snapshot.retire[name] != to || !safePath(cfg.Home, from, true) {
			return errors.New("retirement source changed")
		}
		if err := os.MkdirAll(filepath.Dir(to), 0700); err != nil {
			return err
		}
		if err := os.Rename(from, to); err != nil {
			return fmt.Errorf("retiring %s: %w", name, err)
		}
	}
	return nil
}
