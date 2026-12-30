// Package cleanup removes only completed, proved-owned resources. Every
// failure leaves the corresponding ledger entry available for a later retry.
package cleanup

import (
	"errors"
	"flag"
	"fmt"
	"io"
	"maps"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"

	"software-factory/config"
	"software-factory/progress"
	"software-factory/scan"
)

type row = map[string]any
type keep string

func (k keep) Error() string { return string(k) }

type plan struct {
	cfg             config.Config
	apply           bool
	counts          map[string]int
	lines           []string
	gh              func(...string) ([]byte, error)
	git             func(string, ...string) (string, error)
	project         func(config.Config, string, row) (row, error)
	dead            func(int) bool
	ledger, pending row
	pendingPath     string
	peers           []peer
	items           map[string]item
	restoreKeys     []string
}

const (
	blocked      = "blocked"
	filesRemoved = "files_removed"
	cleanupName  = "cleanup"
	applyMode    = "apply"
	dryMode      = "dry"
)

func newPlan(cfg config.Config, apply bool) *plan {
	return &plan{cfg: cfg, apply: apply, counts: map[string]int{
		"logs_purged": 0, "ledger_purged": 0, "pending_purged": 0, filesRemoved: 0, "worktrees_removed": 0, "clones_removed": 0, "branches_local": 0, "branches_remote": 0, blocked: 0, "kept": 0,
	}, gh: github, git: git, dead: scan.Dead, project: scan.Project, items: map[string]item{}, pendingPath: filepath.Join(cfg.State, "pending.json")}
}

func keys[V any](m map[string]V) []string { return slices.Sorted(maps.Keys(m)) }

func (p *plan) failed(key string, err error) {
	status, reason := blocked, "unverified resource"
	var kept keep
	if errors.As(err, &kept) {
		p.counts["kept"]++
		status, reason = "keep", string(kept)
	} else {
		p.counts[blocked]++
		switch {
		case errors.Is(err, config.ErrLocked):
			reason = "scan lock busy"
		case errors.Is(err, errQuarantined):
			reason = "occupied or unverifiable clone quarantine"
		case errors.Is(err, errInvalidGit):
			reason = "Git evidence missing or update refused"
		case errors.Is(err, errInvalidFile):
			reason = "resource identity mismatch"
		case errors.Is(err, errBadResponse):
			reason = "GitHub data unavailable or malformed"
		}
	}
	p.lines = append(p.lines, fmt.Sprintf("cleanup %s %s %s", status, key, reason))
}

func (p *plan) checkState() error {
	for path, prior := range map[string]row{p.cfg.Ledger: p.ledger, p.pendingPath: p.pending} {
		current, err := readState(path)
		if err != nil || !reflect.DeepEqual(prior, current) {
			return errors.New("scan state changed")
		}
	}
	return nil
}

func (p *plan) load() error {
	clear(p.items)
	p.restoreKeys = nil
	var err error
	if p.ledger, err = readState(p.cfg.Ledger); err != nil {
		return err
	}
	if p.pending, err = readState(p.pendingPath); err != nil {
		return err
	}
	if p.peers, err = peerRows(p.ledger, p.pending); err != nil {
		return err
	}
	for _, key := range keys(p.ledger) {
		item, err := p.prepare(key)
		if err == nil {
			p.items[key] = item
			continue
		}
		if errors.Is(err, errQuarantined) && p.apply {
			p.restoreKeys = append(p.restoreKeys, key)
			continue
		}
		p.failed(key, err)
	}
	return nil
}

func (p *plan) lock(fn func() error) error {
	if !p.apply {
		return fn()
	}
	path := filepath.Join(p.cfg.State, "scan.lock")
	if err := direct(path); err != nil {
		return err
	}
	return config.WithLock(path, 0, func() error {
		if err := p.checkState(); err != nil {
			return err
		}
		return fn()
	})
}

func (p *plan) dispose() error {
	for _, key := range p.restoreKeys {
		err := p.recover(key)
		if err == nil {
			p.lines = append(p.lines, "cleanup restored "+key+" interrupted quarantine, retry next run")
			err = errQuarantined
		}
		p.failed(key, err)
	}
	finished := map[string]bool{}
	repos := map[string]bool{}
	for _, key := range keys(p.items) {
		it := p.items[key]
		if err := p.execute(key, it); err != nil {
			p.failed(key, err)
			continue
		}
		finished[key] = true
		if it.repo != "" {
			repos[it.repo] = true
		}
	}
	for _, repo := range keys(repos) {
		group := p.group(repo, finished)
		if len(group) == 0 {
			p.lines = append(p.lines, "cleanup keep-clone "+repo+" other ledger items")
			continue
		}
		if err := p.removeClone(repo, group); err != nil {
			for _, key := range group {
				delete(finished, key)
			}
			p.failed(repo, err)
		}
	}
	return p.prune(finished)
}

func (p *plan) group(repo string, finished map[string]bool) []string {
	var group []string
	for _, key := range keys(p.ledger) {
		if strings.HasPrefix(strings.ToLower(key), strings.ToLower(repo)+"#") {
			if !finished[key] {
				return nil
			}
			group = append(group, key)
		}
	}
	return group
}

func (p *plan) clean() error {
	if err := p.load(); err != nil {
		return err
	}
	return p.finish()
}

func (p *plan) finish() error {
	if err := p.retain(); err != nil {
		return err
	}
	if len(p.items) == 0 && len(p.restoreKeys) == 0 {
		return nil
	}
	return p.lock(p.dispose)
}

func (p *plan) summary(mode string, w io.Writer) error {
	slices.Sort(p.lines)
	for _, line := range p.lines {
		fmt.Fprintln(w, line)
	}
	var parts, actions []string
	for _, k := range keys(p.counts) {
		part := fmt.Sprintf("%s=%d", k, p.counts[k])
		parts = append(parts, part)
		if p.counts[k] != 0 {
			actions = append(actions, "cleanup:"+part)
		}
	}
	note := "mode=" + mode + " " + strings.Join(parts, " ")
	fmt.Fprintln(w, "cleanup", note)
	if !p.apply {
		return nil
	}
	status := "ok"
	if p.counts[blocked] != 0 {
		status = blocked
	}
	if err := direct(p.cfg.Progress); err != nil {
		return err
	}
	return progress.Append(p.cfg, row{"kind": cleanupName, "stage": cleanupName, "worker": "hermes", "status": status, "note": note, "actions": actions, "item": ""})
}

// Authorized excludes workers even when they inherit orchestrator flags.
func Authorized(cfg config.Config) bool {
	return !config.WorkerContext(cfg) && (os.Getenv("FACTORY_DAILY") == "1" || os.Getenv("FACTORY_ORCHESTRATOR") == "1")
}

// Execute is the standalone maintenance path. Daily review uses Review.
func Execute(cfg config.Config, mode string, w io.Writer) error {
	return execute(cfg, mode, w, false)
}

func execute(cfg config.Config, mode string, w io.Writer, strictPreview bool) error {
	if mode != dryMode && mode != applyMode {
		return errors.New("cleanup mode must be dry or apply")
	}
	if mode == applyMode && !Authorized(cfg) {
		return errors.New("daily/orchestrator authority required")
	}
	p := newPlan(cfg, mode == applyMode)
	if err := p.clean(); err != nil {
		p.failed("state", err)
	}
	if err := p.summary(mode, w); err != nil {
		return err
	}
	if strictPreview && p.counts[blocked] != 0 {
		return errors.New("cleanup preview blocked")
	}
	return nil
}

func Run(cfg config.Config, args []string) error {
	fs := flag.NewFlagSet(cleanupName, flag.ContinueOnError)
	mode := fs.String("mode", dryMode, "dry or apply")
	legacy := fs.String(cleanupName, "", "dry preview")
	if err := fs.Parse(args); err != nil {
		return err
	}
	if fs.NArg() != 0 || (*legacy != "" && (*legacy != dryMode || *mode != dryMode)) {
		return errors.New("use --mode dry or --mode apply")
	}
	return execute(cfg, *mode, os.Stdout, *legacy == dryMode)
}
