// Package workflow renders and verifies the small pinned Actions caller.
package workflow

import (
	"bytes"
	"crypto/sha256"
	"encoding/base64"
	"errors"
	"flag"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"strings"

	"software-factory/config"
)

const Path = ".github/workflows/quality.yml"

var (
	pinPattern    = regexp.MustCompile("^[0-9a-f]{64}$")
	commitPattern = regexp.MustCompile("^[0-9a-f]{40}$")
	branchPart    = regexp.MustCompile("^[[:word:]][[:word:].-]*$")
)

// Pin rejects case-insensitive collisions instead of silently choosing a repository.
func Pin(cfg config.Config, repo string) (string, error) {
	var found string
	for name, pin := range cfg.CIRepositories {
		if !strings.EqualFold(name, repo) {
			continue
		}
		if found != "" || !pinPattern.MatchString(pin) {
			return "", errors.New("invalid or ambiguous workflow SHA256")
		}
		found = pin
	}
	if found == "" {
		return "", errors.New("repository has no approved workflow")
	}
	return found, nil
}

// Content is the GitHub Contents response for the caller at a particular SHA.
type Content struct{ Type, Path, Encoding, Content string }

func Verify(c Content, pin string) error {
	if c.Type != "file" || c.Path != Path || c.Encoding != "base64" || c.Content == "" {
		return errors.New("unreadable CI workflow")
	}
	raw, err := base64.StdEncoding.Strict().DecodeString(c.Content)
	if err != nil || digest(raw) != pin {
		return errors.New("unapproved CI workflow")
	}
	return nil
}

func digest(data []byte) string { return fmt.Sprintf("%x", sha256.Sum256(data)) }

// GeneratedPin identifies the exact reviewed pull request caller for a release.
func GeneratedPin(release string) string {
	data, err := Render(release, "main", false)
	if err != nil {
		return ""
	}
	return digest(data)
}

const oldHeader = "# Managed by software-factory/scripts/quality_workflow.py"
const newHeader = "# Managed by software-factory/bin/factory quality-workflow"
const caller = newHeader + `
name: Software Factory quality
on:
  pull_request:
    branches: [%s]
%spermissions:
  contents: read
jobs:
  quality:
    if: %s
    uses: aethen22org/software-factory/.github/workflows/shared-quality.yml@%s
`
const prGuard = "github.event.pull_request.head.repo.full_name == github.repository"
const dailyGuard = `>-
      (github.event_name == 'pull_request' && ` + prGuard + `) ||
      ((github.event_name == 'schedule' || github.event_name == 'workflow_dispatch') &&
       github.repository == 'aethen22org/software-factory' &&
       github.ref == 'refs/heads/main' && github.event.repository.default_branch == 'main')`
const schedule = `  workflow_dispatch:
  schedule:
    - cron: '0 8 * * *'
      timezone: Europe/Madrid
`

func Render(pin, base string, daily bool) ([]byte, error) {
	if !commitPattern.MatchString(pin) || pin == strings.Repeat("0", 40) {
		return nil, errors.New("expected a full lowercase release commit")
	}
	if daily && base != "main" {
		return nil, errors.New("the factory daily run requires main")
	}
	for _, part := range strings.Split(base, "/") {
		if !branchPart.MatchString(part) || strings.Contains(part, "..") || strings.HasSuffix(part, ".") || strings.HasSuffix(part, ".lock") {
			return nil, errors.New("expected a literal base branch")
		}
	}
	if base != "main" {
		base = "'" + base + "'"
	}
	trigger, guard := "", prGuard
	if daily {
		trigger, guard = schedule, dailyGuard
	}
	return []byte(fmt.Sprintf(caller, base, trigger, guard, pin)), nil
}

type options struct {
	pin, base, repo, previous string
	daily, check              bool
}

func (o options) install(expected []byte) error {
	path := filepath.Join(o.repo, Path)
	git := filepath.Join(o.repo, ".git")
	for _, name := range []string{o.repo, git, filepath.Dir(filepath.Dir(path)), filepath.Dir(path), path} {
		if config.Redirected(name) {
			return fmt.Errorf("refusing redirected path %q", name)
		}
	}
	if _, err := os.Stat(git); err != nil {
		return errors.New("expected a trusted Git checkout")
	}
	current, err := os.ReadFile(filepath.Clean(path))
	if errors.Is(err, os.ErrNotExist) && !o.check && o.previous == "" {
		if err := os.MkdirAll(filepath.Dir(path), 0700); err != nil {
			return err
		}
		f, err := os.OpenFile(filepath.Clean(path), os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600)
		if err != nil {
			return err
		}
		_, err = f.Write(expected)
		return errors.Join(err, f.Close())
	}
	if err != nil || bytes.Equal(current, expected) {
		return err
	}
	if o.previous != "" && !o.check {
		old, err := Render(o.previous, o.base, o.daily)
		if err != nil {
			return err
		}
		pr, err := Render(o.previous, o.base, false)
		if err != nil {
			return err
		}
		// Exact pre-migration callers are also upgradeable without accepting drift.
		normalized := bytes.Replace(current, []byte(oldHeader+"\n"), []byte(newHeader+"\n"), 1)
		if o.daily {
			// Recognize the exact schedule-only caller from 1.9.
			normalized = upgradeSchedule(normalized)
		}
		if bytes.Equal(normalized, old) || bytes.Equal(normalized, pr) {
			return config.WriteFile(path, expected)
		}
	}
	return errors.New("workflow drift, refusing to overwrite the existing file")
}

func upgradeSchedule(raw []byte) []byte {
	before := "      (github.event_name == 'schedule' && github.repository == 'aethen22org/software-factory' &&"
	after := "      ((github.event_name == 'schedule' || github.event_name == 'workflow_dispatch') &&\n       github.repository == 'aethen22org/software-factory' &&"
	if !bytes.Contains(raw, []byte(before)) || bytes.Contains(raw, []byte("workflow_dispatch")) {
		return raw
	}
	raw = bytes.Replace(raw, []byte(before), []byte(after), 1)
	return bytes.Replace(raw, []byte("  schedule:\n"), []byte("  workflow_dispatch:\n  schedule:\n"), 1)
}

func Run(_ config.Config, args []string) error { return run(args, os.Stdout, os.Stderr) }

func run(args []string, out, diagnostics io.Writer) error {
	var o options
	flags := flag.NewFlagSet("quality-workflow", flag.ContinueOnError)
	flags.SetOutput(diagnostics)
	flags.StringVar(&o.pin, "pin", "", "approved software-factory release commit")
	flags.StringVar(&o.base, "base", "main", "base branch")
	flags.StringVar(&o.repo, "repo-path", "", "checkout to update, omit to print YAML")
	flags.StringVar(&o.previous, "previous-pin", "", "upgrade an exact caller at this commit")
	flags.BoolVar(&o.daily, "daily", false, "schedule factory main at 08:00 Europe/Madrid")
	flags.BoolVar(&o.check, "check", false, "verify caller without changing files")
	if err := flags.Parse(args); err != nil {
		return err
	}
	if flags.NArg() != 0 || (o.check && o.previous != "") || (o.repo == "" && (o.check || o.previous != "")) {
		return errors.New("use either --check or --previous-pin with --repo-path")
	}
	expected, err := Render(o.pin, o.base, o.daily)
	if err != nil {
		return err
	}
	if o.repo == "" {
		if _, err = out.Write(expected); err != nil {
			return err
		}
		out = diagnostics
	} else if err = o.install(expected); err != nil {
		return err
	}
	_, err = fmt.Fprintln(out, digest(expected))
	return err
}
