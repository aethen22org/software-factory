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

// A one-time upgrade can move unchanged copies of Python commands that
// disappeared from main. Do not infer ownership of other runtime files.
func (p *plan) classifyLegacy(cfg config.Config) error {
	if len(p.pending) == 0 {
		return nil
	}
	repo := repository(cfg.Root)
	previous, err := repo.tree(legacyTip, rootScripts, strataHelper)
	if err != nil {
		previous = nil
	} // No history means no retirement authority.
	candidates := map[string]string{}
	for name, path := range p.pending {
		if (name == strataHelper || strings.HasPrefix(name, "scripts/")) && strings.HasSuffix(name, ".py") && previous[name] != "" &&
			config.Canonical(path) == config.Canonical(filepath.Join(cfg.Home, filepath.FromSlash(name))) {
			candidates[name] = previous[name]
		}
	}
	old := map[string][]byte{}
	if len(candidates) > 0 {
		old, err = repo.blobs(candidates)
		if err != nil {
			return err
		}
	}
	return p.matchLegacy(cfg, old)
}

func (p *plan) matchLegacy(cfg config.Config, old map[string][]byte) error {
	for _, name := range keys(p.pending) {
		path := p.pending[name]
		want, approved := old[name]
		if approved {
			have, err := os.ReadFile(filepath.Clean(path))
			if err != nil {
				return err
			}
			if bytes.Equal(have, want) {
				target := filepath.Join(cfg.State, "retired-python", legacyTip, filepath.FromSlash(name))
				if !safePath(cfg.State, target, true) || config.Within(cfg.Home, target) || !config.Within(cfg.Root, target) {
					return fmt.Errorf("DESTINATION-PROTECTED %s", name)
				}
				if _, err := os.Lstat(target); !os.IsNotExist(err) {
					return fmt.Errorf("retain existing retired copy %s", name)
				}
				p.retire[name] = target
				continue
			}
		}
		p.blockers = append(p.blockers, "STRAY-RUNTIME "+name)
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
