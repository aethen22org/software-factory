// Package repair rebases an explicitly authorized factory branch. Only the
// original lease may publish a repair. An interrupted repair owns its journal.
package repair

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"
	"strings"

	"software-factory/config"
	"software-factory/spawn"
)

const heads = "refs/heads/"
const mainRef = "refs/heads/main"
const tracking = "refs/remotes/origin/"
const revParse = "rev-parse"
const rebaseDir = "rebase-merge"
const nameOnly = "--name-only"
const cached = "--cached"

var (
	repository = regexp.MustCompile(`^[A-Za-z0-9_][A-Za-z0-9_.-]*/[A-Za-z0-9_][A-Za-z0-9_.-]*$`)
	oid        = regexp.MustCompile(`^[0-9a-f]{40}$`)
	errMoved   = errors.New("remote head, base or default branch changed")
)

type journal struct {
	Repo   string `json:"repo"`
	PR     int    `json:"pr"`
	Branch string `json:"branch"`
	H, B   string
	Count  int      `json:"count"`
	Tests  []string `json:"tests"`
	Paths  []string `json:"paths"`
	Staged []string `json:"staged"`
}
type session struct {
	journal
	gitdir, record string
	git            func(...string) (string, error)
	verify         func(string) error
	head           func(string, int, string) (string, error)
}

func git(args ...string) (string, error) {
	cmd := spawn.NoConsole(exec.Command("git", "--no-replace-objects"))
	cmd.Args = append(cmd.Args, args...)
	cmd.Env = append(os.Environ(), "GIT_EDITOR=true", "GIT_TERMINAL_PROMPT=0", "GCM_INTERACTIVE=never")
	data, err := cmd.Output()
	if err != nil {
		return "", fmt.Errorf("git %s failed, inspect the worktree", args[0])
	}
	if slices.Contains(args, "-z") {
		return string(data), nil
	}
	return strings.TrimSpace(string(data)), nil
}

func allowedURL(repo, url string) bool {
	for _, scheme := range []string{"https://github.com/", "git@github.com:", "ssh://git@github.com/"} {
		if strings.EqualFold(url, scheme+repo) || strings.EqualFold(url, scheme+repo+".git") {
			return true
		}
	}
	return false
}
func verifyOrigin(repo string) error {
	for _, args := range [][]string{{"remote", "get-url", "--all", "origin"}, {"remote", "get-url", "--push", "--all", "origin"}} {
		url, err := git(args...)
		if err != nil || !allowedURL(repo, url) {
			return errors.New("unexpected or ambiguous origin")
		}
	}
	return nil
}

type pull struct {
	State, BaseRefName, HeadRefName, HeadRefOid string
	IsCrossRepository                           *bool
}

func githubHead(repo string, pr int, branch string) (string, error) {
	cmd := spawn.NoConsole(exec.Command("gh", "pr", "view"))
	cmd.Args = append(cmd.Args, strconv.Itoa(pr), "--repo", repo, "--json", "state,isCrossRepository,baseRefName,headRefName,headRefOid")
	raw, err := cmd.Output()
	if err != nil {
		return "", errors.New("cannot verify GitHub PR")
	}
	return readHead(raw, branch)
}
func readHead(raw []byte, branch string) (string, error) {
	var p pull
	if json.Unmarshal(raw, &p) != nil || p.State != "OPEN" || p.IsCrossRepository == nil || *p.IsCrossRepository || p.HeadRefName != branch || p.BaseRefName != "main" || !oid.MatchString(p.HeadRefOid) {
		return "", errors.New("unexpected PR identity")
	}
	return p.HeadRefOid, nil
}
func (s *session) target() error {
	root, err := s.git(revParse, "--show-toplevel")
	here, cwdErr := os.Stat(".")
	repo, statErr := os.Stat(filepath.Clean(root))
	if err != nil || root == "" || cwdErr != nil || statErr != nil || !os.SameFile(here, repo) {
		return errors.New("run repair at worktree root")
	}
	dir, err := s.git(revParse, "--absolute-git-dir")
	if err != nil || !filepath.IsAbs(dir) || config.Redirected(dir) {
		return errors.New("unexpected git directory")
	}
	s.gitdir = dir
	s.record = filepath.Join(dir, "factory-repair.json")
	return nil
}
func (s *session) checkout() (string, error) {
	branch, err := s.git("symbolic-ref", "HEAD")
	if err != nil || branch != heads+s.Branch {
		return "", errors.New("wrong local branch")
	}
	status, err := s.git("status", "--porcelain", "--untracked-files=all")
	if err != nil || status != "" {
		return "", errors.New("dirty checkout")
	}
	for _, name := range []string{rebaseDir, "rebase-apply", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_LOG", "sequencer", "index.lock"} {
		if _, err := os.Lstat(filepath.Join(s.gitdir, name)); !errors.Is(err, os.ErrNotExist) {
			return "", fmt.Errorf("operation in progress %s", name)
		}
	}
	tip, err := s.git(revParse, "HEAD")
	if err != nil || !oid.MatchString(tip) {
		return "", errors.New("unreadable HEAD")
	}
	return tip, nil
}
func (s *session) remote(want string) error {
	raw, err := s.git("ls-remote", "--symref", "origin", "HEAD", mainRef, heads+s.Branch)
	refs := strings.Split(strings.ReplaceAll(raw, "\r\n", "\n"), "\n")
	if err != nil || !slices.Contains(refs, "ref: "+mainRef+"\tHEAD") || !slices.Contains(refs, s.B+"\t"+mainRef) || !slices.Contains(refs, want+"\t"+heads+s.Branch) {
		return errMoved
	}
	return nil
}
func (s *session) validate(want string) error {
	if err := s.verify(s.Repo); err != nil {
		return err
	}
	current, err := s.head(s.Repo, s.PR, s.Branch)
	if err != nil || current != want {
		return errMoved
	}
	return s.remote(want)
}
func (s *session) linearCount(tip string) (int, error) {
	span := s.B + ".." + tip
	merges, err := s.git("rev-list", "--merges", span)
	if err != nil || merges != "" {
		return 0, errors.New("nonlinear PR history")
	}
	n, err := s.git("rev-list", "--count", span)
	if err != nil {
		return 0, err
	}
	return strconv.Atoi(n)
}
func (s *session) prepare() error {
	if _, err := os.Lstat(s.record); !errors.Is(err, os.ErrNotExist) {
		return errors.New("unfinished repair")
	}
	h, err := s.checkout()
	if err != nil {
		return err
	}
	if err = s.verify(s.Repo); err != nil {
		return err
	}
	current, err := s.head(s.Repo, s.PR, s.Branch)
	if err != nil || current != h {
		return errors.New("local head differs from GitHub")
	}
	if _, err = s.git("fetch", "--no-tags", "origin", "+"+mainRef+":"+tracking+"main", "+"+heads+s.Branch+":"+tracking+s.Branch); err != nil {
		return err
	}
	base, err := s.git(revParse, tracking+"main")
	if err != nil || !oid.MatchString(base) {
		return errMoved
	}
	s.H, s.B = h, base
	fetched, err := s.git(revParse, tracking+s.Branch)
	if err != nil || fetched != h {
		return errMoved
	}
	if err = s.remote(h); err != nil {
		return err
	}
	count, err := s.linearCount(h)
	if err != nil {
		return err
	}
	ancestor, err := s.git("merge-base", h, base)
	if err != nil || count <= 0 || ancestor == base {
		return errors.New("no repair needed or unrelated histories")
	}
	s.Count = count
	return nil
}
func (s *session) resume(abort bool) error {
	if config.Redirected(s.record) {
		return errors.New("redirected repair record")
	}
	data, err := os.ReadFile(filepath.Clean(s.record))
	var r journal
	if err != nil || json.Unmarshal(data, &r) != nil || r.Repo != s.Repo || r.PR != s.PR || r.Branch != s.Branch || !oid.MatchString(r.H) || !oid.MatchString(r.B) || r.Count <= 0 {
		return errors.New("invalid or unmatched repair journal")
	}
	dir := filepath.Join(s.gitdir, rebaseDir)
	if config.Redirected(dir) {
		return errors.New("unexpected rebase directory")
	}
	for name, want := range map[string]string{"orig-head": r.H, "head-name": heads + r.Branch, "onto": r.B} {
		buf, err := os.ReadFile(filepath.Clean(filepath.Join(dir, name)))
		if err != nil || strings.TrimSpace(string(buf)) != want {
			return errors.New("not this repair")
		}
	}
	if !abort && !slices.Equal(s.Tests, r.Tests) {
		return errors.New("test command differs from the one pinned at start")
	}
	s.journal = r
	return nil
}
func (s *session) abort() (string, error) {
	if _, err := s.git("rebase", "--abort"); err != nil {
		return "", err
	}
	h, err := s.checkout()
	if err != nil || h != s.H {
		return "", errors.New("original head not restored")
	}
	return "Aborted repair. Conflicts included " + strings.Join(s.Paths, ", "), os.Remove(s.record)
}
func splitPaths(raw string) []string {
	if raw == "" {
		return nil
	}
	return strings.Split(strings.TrimSuffix(raw, "\x00"), "\x00")
}
func (s *session) resolved() error {
	if err := s.validate(s.H); err != nil {
		return err
	}
	unmerged, err := s.git("ls-files", "-u")
	if err != nil || unmerged != "" {
		return errors.New("unresolved conflicts")
	}
	unstaged, err := s.git("diff", nameOnly)
	if err != nil || unstaged != "" {
		return errors.New("stage resolutions first")
	}
	staged, err := s.git("diff", cached, nameOnly, "-z")
	if err != nil {
		return err
	}
	for _, name := range splitPaths(staged) {
		if !slices.Contains(s.Paths, name) && !slices.Contains(s.Staged, name) {
			return errors.New("unrelated staged change")
		}
	}
	_, err = s.git("diff", cached, "--check")
	return err
}
func (s *session) rebase(start bool) error {
	base, err := s.git(revParse, "origin/main")
	if err != nil || base != s.B {
		return errMoved
	}
	args := []string{"rebase", "--continue"}
	if start {
		args = []string{"rebase", "--no-update-refs", "--no-autostash", "--no-rebase-merges", "--no-fork-point", "--reapply-cherry-picks", "--empty=stop", "origin/main"}
	}
	if _, err = s.git(args...); err != nil {
		return s.pause(err)
	}
	if err = os.Remove(s.record); err != nil && !errors.Is(err, os.ErrNotExist) {
		return err
	}
	return nil
}
func (s *session) pause(reason error) error {
	if info, err := os.Stat(filepath.Join(s.gitdir, rebaseDir)); err != nil || !info.IsDir() {
		return reason
	}
	paths, err := s.git("diff", nameOnly, "--diff-filter=U", "-z")
	if err != nil {
		return err
	}
	staged, err := s.git("diff", cached, nameOnly, "-z")
	if err != nil {
		return err
	}
	s.Paths, s.Staged = splitPaths(paths), splitPaths(staged)
	if err = config.WriteJSON(s.record, s.journal); err != nil {
		return err
	}
	return fmt.Errorf("rebase stopped, resolve in scope and continue or abort. Conflicts include %s", strings.Join(s.Paths, ", "))
}

// Resolve the approved runner before touching the checkout. Never execute an
// arbitrary program, a shell command or a wrapper supplied by the target PR.
func testCommand(args []string) (*exec.Cmd, error) {
	starts := func(prefix ...string) bool {
		return len(args) >= len(prefix) && slices.Equal(args[:len(prefix)], prefix)
	}
	var cmd *exec.Cmd
	switch {
	case starts("go", "test"), starts("go", "-C", "src", "test"):
		cmd = spawn.NoConsole(exec.Command("go"))
	case starts("python", "-m", "pytest"), starts("python", "-m", "unittest"):
		cmd = spawn.NoConsole(exec.Command("python"))
	case starts("node", "--test"):
		cmd = spawn.NoConsole(exec.Command("node"))
	case starts("npm", "test"):
		cmd = spawn.NoConsole(exec.Command("npm"))
	case starts("gradle", "test"):
		cmd = spawn.NoConsole(exec.Command("gradle"))
	case starts("terraform", "test"):
		cmd = spawn.NoConsole(exec.Command("terraform"))
	default:
		return nil, errors.New("expected an approved test runner after --")
	}
	if cmd.Err != nil {
		return nil, cmd.Err
	}
	cmd.Args = append(cmd.Args, args[1:]...)
	cmd.Stdout, cmd.Stderr = os.Stdout, os.Stderr
	return cmd, nil
}
func (s *session) publish(testsCmd *exec.Cmd) (string, error) {
	tip, err := s.checkout()
	if err != nil {
		return "", err
	}
	if _, err = s.git("merge-base", "--is-ancestor", s.B, tip); err != nil {
		return "", err
	}
	count, err := s.linearCount(tip)
	if err != nil || tip == s.H || count != s.Count {
		return "", errors.New("commit count changed, refusing publication")
	}
	if err = testsCmd.Run(); err != nil {
		return "", err
	}
	if after, err := s.checkout(); err != nil || after != tip {
		return "", errors.New("tests changed the checkout")
	}
	if err = s.validate(s.H); err != nil {
		return "", err
	}
	ref := heads + s.Branch
	if _, err = s.git("push", "--force-with-lease="+ref+":"+s.H, "origin", "HEAD:"+ref); err != nil {
		return "", err
	}
	if err = s.validate(tip); err != nil {
		return "", err
	}
	tests, _ := json.Marshal(s.Tests)
	return fmt.Sprintf("Factory repair: H=%s B=%s N=%s\nTests passed: %s", s.H, s.B, tip, tests), nil
}
func (s *session) run(mode string) (string, error) {
	if err := s.target(); err != nil {
		return "", err
	}
	var testsCmd *exec.Cmd
	if mode != "abort" {
		var err error
		testsCmd, err = testCommand(s.Tests)
		if err != nil {
			return "", err
		}
	}
	if mode == "start" {
		if err := s.prepare(); err != nil {
			return "", err
		}
	} else {
		if err := s.resume(mode == "abort"); err != nil {
			return "", err
		}
		if mode == "abort" {
			return s.abort()
		}
		if err := s.resolved(); err != nil {
			return "", err
		}
	}
	if err := s.rebase(mode == "start"); err != nil {
		return "", err
	}
	return s.publish(testsCmd)
}
func parse(args []string) (*session, error) {
	if len(args) < 4 || !slices.Contains([]string{"start", "continue", "abort"}, args[0]) || !repository.MatchString(args[1]) {
		return nil, errors.New("expected repair-pr start|continue|abort OWNER/REPO ISSUE PR [-- TEST ...]")
	}
	origin, number, routed := strings.Cut(args[2], "#")
	if !routed {
		origin, number = args[1], args[2]
	}
	issue, err := strconv.Atoi(number)
	pr, other := strconv.Atoi(args[3])
	if !repository.MatchString(origin) || err != nil || issue <= 0 || other != nil || pr <= 0 {
		return nil, errors.New("issue and PR numbers must be positive")
	}
	tests := args[4:]
	if len(tests) > 0 && tests[0] == "--" {
		tests = tests[1:]
	}
	branch := fmt.Sprintf("factory-%s-%d", strings.Split(origin, "/")[1], issue)
	return &session{journal: journal{Repo: args[1], PR: pr, Branch: branch, Tests: tests}, git: git, verify: verifyOrigin, head: githubHead}, nil
}
func Run(_ config.Config, args []string) error {
	s, err := parse(args)
	if err != nil {
		return err
	}
	receipt, err := s.run(args[0])
	if err != nil {
		return err
	}
	fmt.Println(receipt)
	return nil
}
