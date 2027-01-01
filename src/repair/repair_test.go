package repair

import (
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"software-factory/config"
)

const (
	repo   = "owner/demo"
	branch = "factory-demo-7"
	tip    = "1234567890123456789012345678901234567890"
)

func TestRepairBoundaries(t *testing.T) {
	routed, err := parse([]string{"start", "owner/product", repo + "#7", "9"})
	if err != nil || routed.Repo != "owner/product" || routed.Branch != branch {
		t.Fatal(routed, err)
	}
	for _, args := range [][]string{nil, {"repair", repo, "7", "9"}, {"start", "--bad/owner", "7", "9"}, {"continue", repo, "7", "0"}, {"abort", repo, "x", "9"}} {
		if Run(config.Config{}, args) == nil {
			t.Fatal(args)
		}
	}
	for _, scheme := range []string{"https://github.com/", "git@github.com:", "ssh://git@github.com/"} {
		if !allowedURL(repo, scheme+repo+".git") || allowedURL(repo, scheme+repo+"\nother") {
			t.Fatal(scheme)
		}
	}
	valid := `{"state":"OPEN","isCrossRepository":false,"baseRefName":"main","headRefName":"factory-demo-7","headRefOid":"` + tip + `"}`
	h, err := readHead([]byte(valid), branch)
	if err != nil || h != tip {
		t.Fatal(h, err)
	}
	for _, bad := range []string{strings.Replace(valid, "false", "true", 1), strings.Replace(valid, "false", "null", 1), strings.Replace(valid, "OPEN", "CLOSED", 1), strings.Replace(valid, tip, "wrong", 1), strings.Replace(valid, branch, "fork", 1)} {
		if _, err := readHead([]byte(bad), branch); err == nil {
			t.Fatal(bad)
		}
	}
	for _, args := range [][]string{nil, {"sh", "-c", "anything"}, {"git", "status"}, {"./go", "test"}, {"go", "run"}, {"python", "-c", "anything"}, {"node", "app.js"}, {"npm", "run", "arbitrary"}} {
		if _, err := testCommand(args); err == nil {
			t.Fatal("accepted unsafe command", args)
		}
	}
	args := []string{"go", "-C", "src", "test", "./...", "-run", "TestTarget"}
	cmd, err := testCommand(args)
	if err != nil || !slices.Equal(cmd.Args, args) {
		t.Fatal(cmd, err)
	}
}

func TestUnsafeRepairState(t *testing.T) {
	s, err := parse([]string{"start", repo, "7", "9", "--", "git", "status"})
	if err != nil || !slices.Equal(s.Tests, []string{"git", "status"}) {
		t.Fatal(s, err)
	}
	s.gitdir = t.TempDir()
	s.record = filepath.Join(s.gitdir, "factory-repair.json")
	s.git = func(...string) (string, error) { return "", errors.New("unavailable") }
	if _, err := s.run("start"); err == nil {
		t.Fatal("unreadable worktree")
	}
	if _, err := s.publish(nil); err == nil {
		t.Fatal("unreadable branch")
	}
	if _, err := s.abort(); err == nil {
		t.Fatal("abort failed")
	}
	if err := s.resume(false); err == nil {
		t.Fatal("missing journal")
	}
	if err := config.WriteJSON(s.record, s.journal); err != nil {
		t.Fatal(err)
	}
	if s.prepare() == nil || s.resume(true) == nil {
		t.Fatal("incomplete journal")
	}
	s.git = func(args ...string) (string, error) {
		switch args[0] {
		case "symbolic-ref":
			return heads + branch, nil
		case "status":
			return "", nil
		case "rev-list":
			return tip, nil
		}
		return "", errors.New("unexpected command")
	}
	if _, err := s.linearCount(tip); err == nil {
		t.Fatal("nonlinear history")
	}
	if err := os.WriteFile(filepath.Join(s.gitdir, "MERGE_HEAD"), []byte(tip), 0600); err != nil {
		t.Fatal(err)
	}
	if _, err := s.checkout(); err == nil || !strings.Contains(err.Error(), "MERGE_HEAD") {
		t.Fatal("concurrent merge ignored", err)
	}
}

func TestMissingTestRunnersStopBeforeRebase(t *testing.T) {
	t.Setenv("PATH", t.TempDir())
	for _, args := range [][]string{
		{"go", "test", "./..."}, {"python", "-m", "unittest"}, {"python", "-m", "pytest"},
		{"node", "--test"}, {"npm", "test"}, {"gradle", "test"}, {"terraform", "test"},
	} {
		cmd, err := testCommand(args)
		var missing *exec.Error
		if cmd != nil || !errors.As(err, &missing) || missing.Name != args[0] {
			t.Fatalf("expected a missing %s executable, got %v", args[0], err)
		}
	}
}

type local struct {
	t                            *testing.T
	root, origin, writer, worker string
	start, base                  string
	s                            *session
	pushes                       int
	beforePush                   func()
}

func (l *local) command(dir string, args ...string) string {
	l.t.Helper()
	cmd := exec.Command("git")
	cmd.Args = append(cmd.Args, args...)
	cmd.Dir = dir
	data, err := cmd.CombinedOutput()
	if err != nil {
		l.t.Fatalf("temporary git %v failed %v %s", args, err, data)
	}
	return strings.TrimSpace(string(data))
}
func (l *local) commit(dir, name, text string) {
	l.t.Helper()
	if err := os.WriteFile(filepath.Join(dir, name), []byte(text+"\n"), 0600); err != nil {
		l.t.Fatal(err)
	}
	l.command(dir, "add", name)
	l.command(dir, "commit", "-qm", text)
}
func (l *local) head(name string) string { return l.command(l.origin, "rev-parse", heads+name) }
func fixture(t *testing.T, conflict bool) *local {
	t.Helper()
	dir := t.TempDir()
	// No process in these tests can fetch or push outside the temporary file remotes.
	t.Setenv("GIT_ALLOW_PROTOCOL", "file")
	t.Setenv("GIT_CONFIG_NOSYSTEM", "1")
	t.Setenv("GIT_CONFIG_GLOBAL", os.DevNull)
	for _, key := range []string{"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"} {
		t.Setenv(key, "")
		if err := os.Unsetenv(key); err != nil {
			t.Fatal(err)
		}
	}
	l := &local{t: t, root: dir, origin: filepath.Join(dir, "origin"), worker: filepath.Join(dir, "worker"), writer: filepath.Join(dir, "writer")}
	l.command(dir, "init", "-q", "--bare", "-b", "main", l.origin)
	for _, clone := range []string{l.writer, l.worker} {
		l.command(dir, "clone", "-q", l.origin, clone)
		l.command(clone, "config", "user.name", "test")
		l.command(clone, "config", "user.email", "tester@example.invalid")
		if clone == l.writer {
			l.commit(clone, "go.mod", "module fixture\n\ngo 1.22")
			l.commit(clone, "file_test.go", "package fixture\nimport \"testing\"\nfunc TestFixture(t *testing.T) {}")
			l.commit(clone, "file", "base")
			l.command(clone, "push", "origin", "main")
		}
	}
	l.command(l.worker, "switch", "-c", branch)
	l.commit(l.worker, "file", "one")
	l.commit(l.worker, "second", "two")
	l.command(l.worker, "push", "origin", branch)
	l.start = l.head(branch)
	name := "upstream"
	if conflict {
		name = "file"
	}
	l.commit(l.writer, name, "change")
	l.command(l.writer, "push", "origin", "main")
	l.base = l.head("main")
	t.Chdir(l.worker)
	s, err := parse([]string{"start", repo, "7", "9", "--", "go", "test", "./..."})
	if err != nil {
		t.Fatal(err)
	}
	s.verify = func(name string) error {
		if name != repo || verifyOrigin(name) == nil {
			t.Fatal("unsafe fixture origin validation")
		}
		return nil
	}
	s.head = func(name string, n int, b string) (string, error) {
		if name != repo || n != 9 || b != branch {
			t.Fatal("identity")
		}
		return l.head(branch), nil
	}
	s.git = func(args ...string) (string, error) {
		if args[0] == "push" {
			l.pushes++
			ref := heads + branch
			if !slices.Equal(args, []string{"push", "--force-with-lease=" + ref + ":" + l.start, "origin", "HEAD:" + ref}) {
				t.Fatal(args)
			}
			if l.beforePush != nil {
				l.beforePush()
			}
		}
		return git(args...)
	}
	l.s = s
	return l
}

func TestMultiCommitRepair(t *testing.T) {
	l := fixture(t, false)
	if _, err := l.s.run("continue"); err == nil {
		t.Fatal("resumed without a record")
	}
	text, err := l.s.run("start")
	if err != nil {
		t.Fatal(err)
	}
	next := l.head(branch)
	if next == l.start || l.head("main") != l.base || l.pushes != 1 || !strings.Contains(text, fmt.Sprintf("H=%s B=%s N=%s", l.start, l.base, next)) || !strings.Contains(text, "Tests passed:") {
		t.Fatal(text)
	}
	if parents := l.command(l.worker, "rev-parse", "HEAD~2"); parents != l.base {
		t.Fatal(parents)
	}
	if _, err := l.s.run("start"); err == nil || l.pushes != 1 {
		t.Fatal("rebased current branch twice")
	}
}
func TestConflictAndPinnedTests(t *testing.T) {
	l := fixture(t, true)
	if _, err := l.s.run("start"); err == nil || !strings.Contains(err.Error(), "file") {
		t.Fatal(err)
	}
	if _, err := l.s.run("start"); err == nil {
		t.Fatal("ignored unfinished repair")
	}
	if text, err := l.s.run("abort"); err != nil || !strings.Contains(text, "file") {
		t.Fatal(text, err)
	}
	if l.command(l.worker, "rev-parse", "HEAD") != l.start {
		t.Fatal("abort changed original")
	}
	if _, err := l.s.run("start"); err == nil {
		t.Fatal("expected second conflict")
	}
	tests := l.s.Tests
	l.s.Tests = []string{"go", "test", "."}
	if _, err := l.s.run("continue"); err == nil || !strings.Contains(err.Error(), "pinned") {
		t.Fatal(err)
	}
	l.s.Tests = tests
	if _, err := l.s.run("continue"); err == nil {
		t.Fatal("unstaged resolution")
	}
	if err := os.WriteFile(filepath.Join(l.worker, "file"), []byte("both\n"), 0600); err != nil {
		t.Fatal(err)
	}
	l.command(l.worker, "add", "file")
	if _, err := l.s.run("continue"); err != nil {
		t.Fatal(err)
	}
	if l.command(l.origin, "show", branch+":file") != "both" || l.pushes != 1 {
		t.Fatal("resolution was not published exactly once")
	}
}
func TestFailClosed(t *testing.T) {
	l := fixture(t, false)
	tests := l.s.Tests
	l.s.Tests = nil
	if _, err := l.s.run("start"); err == nil {
		t.Fatal("missing tests")
	}
	l.s.Tests = tests
	save := l.s.head
	l.s.head = func(string, int, string) (string, error) { return tip, nil }
	if _, err := l.s.run("start"); err == nil {
		t.Fatal("different GitHub head accepted")
	}
	l.s.head = save
	if err := os.WriteFile(filepath.Join(l.worker, "mine"), []byte("preserve"), 0600); err != nil {
		t.Fatal(err)
	}
	if _, err := l.s.run("start"); err == nil {
		t.Fatal("dirty checkout accepted")
	}
	if err := os.Remove(filepath.Join(l.worker, "mine")); err != nil {
		t.Fatal(err)
	}
	l.s.Tests = []string{"go", "test", "./missing"}
	if _, err := l.s.run("start"); err == nil {
		t.Fatal("failed tests allowed publish")
	}
	if l.pushes > 0 || l.head(branch) != l.start {
		t.Fatal("failed repair moved branch")
	}
}
func TestConcurrentWriterKeepsBranch(t *testing.T) {
	l := fixture(t, false)
	l.command(l.writer, "fetch", "origin")
	l.command(l.writer, "switch", branch)
	l.commit(l.writer, "writer", "competing update")
	l.beforePush = func() { l.command(l.writer, "push", "origin", branch) }
	_, err := l.s.run("start")
	if err == nil || !strings.Contains(err.Error(), "git push failed") || l.pushes != 1 {
		t.Fatal(err, l.pushes)
	}
	if l.head(branch) != l.command(l.writer, "rev-parse", "HEAD") || l.head("main") != l.base {
		t.Fatal("lease changed")
	}
}
func TestScopedResolution(t *testing.T) {
	for _, test := range []struct {
		raw   string
		valid bool
	}{{"file\x00staged\x00", true}, {"other\x00", false}, {"file name\x00", false}} {
		s := session{journal: journal{Paths: []string{"file"}, Staged: []string{"staged"}, H: tip, B: tip, Branch: branch}}
		s.verify = func(string) error { return nil }
		s.head = func(string, int, string) (string, error) { return tip, nil }
		s.git = func(args ...string) (string, error) {
			switch args[0] {
			case "ls-remote":
				return "ref: refs/heads/main\tHEAD\n" + tip + "\t" + mainRef + "\n" + tip + "\t" + heads + branch, nil
			case "ls-files":
				return "", nil
			case "diff":
				if slices.Contains(args, "-z") {
					return test.raw, nil
				}
				return "", nil
			}
			return "", errors.New("unexpected command")
		}
		if (s.resolved() == nil) != test.valid {
			t.Fatal(test.raw)
		}
	}
}
