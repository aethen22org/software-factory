package cleanup

import (
	"errors"
	"io"
	"strings"

	"software-factory/config"
	"software-factory/scan"
)

// Evidence contains measurements only. The reviewer never needs raw worker
// text, local paths, file contents or untrusted Git output.
type Evidence struct {
	Waiting     *scan.Wait `json:"waiting,omitempty"`
	Attempts    []Attempt  `json:"attempts,omitempty"`
	Worktree    bool       `json:"worktree,omitempty"`
	Clone       bool       `json:"separate_clone,omitempty"`
	SpecBytes   int64      `json:"spec_bytes,omitempty"`
	Build       bool       `json:"factory_build,omitempty"`
	Coverage    bool       `json:"coverage_profile,omitempty"`
	BranchFiles int        `json:"branch_only_files,omitempty"`
}

// Review publishes the evidence from the exact plan that will be rechecked
// before removal. A preview or failed publication cannot retire anything.
func Review(cfg config.Config, mode string, w io.Writer, publish func(map[string]Evidence) error) error {
	if mode != "off" && mode != dryMode && (mode != applyMode || !Authorized(cfg)) {
		return errors.New("invalid or unauthorized review cleanup")
	}
	p := newPlan(cfg, mode == applyMode)
	return p.review(mode, w, publish)
}

func (p *plan) review(mode string, w io.Writer, publish func(map[string]Evidence) error) error {
	if err := p.load(); err != nil {
		return err
	}
	evidence := map[string]Evidence{}
	for _, key := range keys(p.ledger) {
		summary, err := p.inspect(key)
		if err != nil {
			delete(p.items, key)
			p.failed(key, errInvalidFile)
			continue
		}
		if len(summary.Attempts) > 0 || summary.Worktree || summary.Clone {
			evidence[key] = summary
		}
	}
	// A queued job may have no attempt yet or still own a live checkout.
	for key, wait := range scan.Waiting(p.pending) {
		summary := evidence[key]
		summary.Waiting = &wait
		evidence[key] = summary
	}
	if err := publish(evidence); err != nil {
		return err
	}
	if mode == "off" {
		_, err := io.WriteString(w, "cleanup off\n")
		return err
	}
	if err := p.finish(); err != nil {
		p.failed("state", err)
	}
	return p.summary(mode, w)
}

func (p *plan) inspect(key string) (Evidence, error) {
	it, ready := p.items[key]
	if !ready {
		// Read finished attempts on idle issues without adding them to the
		// disposal plan or touching a live worker's checkout.
		match := issueKey.FindStringSubmatch(key)
		if match == nil || !p.watched(match[1]) || p.eligible(key) != nil {
			return Evidence{}, nil
		}
		files, err := p.scratch(key)
		if err != nil {
			return Evidence{}, err
		}
		it.files = files
	}
	attempts, err := inspectAttempts(key, it.files)
	if err != nil {
		return Evidence{}, err
	}
	info := Evidence{
		Attempts: attempts, Worktree: it.wt != "", SpecBytes: it.checkout.spec.size,
		Build: it.checkout.binary.id != "", Coverage: it.checkout.coverage.id != "",
		Clone: it.root != "" && config.Canonical(it.root) != config.Canonical(p.cfg.Root),
	}
	// Count changes unique to the issue branch relative to the default branch.
	// A shallow clone or a previously removed ref may have no local comparison.
	if tip := it.refs.local; tip != "" && tip != it.refs.base {
		names, err := p.git(it.root, "diff", "--no-ext-diff", "--no-textconv", "--name-only", "-z", it.refs.base+"..."+tip, "--")
		if err == nil {
			info.BranchFiles = strings.Count(names, "\x00")
		}
	}
	return info, nil
}
