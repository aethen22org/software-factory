package cleanup

import (
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"software-factory/config"
)

type fixture struct {
	p                               *plan
	root, wt, remote, spec, scratch string
}

func runGit(t *testing.T, root string, args ...string) string {
	t.Helper()
	output, err := git(root, args...)
	if err != nil {
		t.Fatal(root, args, err)
	}
	return output
}
func localFixture(t *testing.T, wt bool) fixture {
	t.Helper()
	p := planForTest(t)
	for _, k := range []string{"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"} {
		t.Setenv(k, "")
		must(t, os.Unsetenv(k))
	}
	t.Setenv("GIT_CONFIG_NOSYSTEM", "1")
	t.Setenv("GIT_CONFIG_GLOBAL", os.DevNull)
	t.Setenv("GIT_ALLOW_PROTOCOL", "file")
	t.Setenv("GIT_AUTHOR_NAME", "Test")
	t.Setenv("GIT_COMMITTER_NAME", "Test")
	t.Setenv("GIT_AUTHOR_EMAIL", "test@example.invalid")
	t.Setenv("GIT_COMMITTER_EMAIL", "test@example.invalid")
	base := p.cfg.Paths["local_root"]
	f := fixture{p: p, root: filepath.Join(base, "sample"), remote: filepath.Join(base, "bare.git")}
	runGit(t, base, "init", "--bare", "-b", "main", f.remote)
	runGit(t, base, "init", "-b", "main", f.root)
	runGit(t, f.root, "remote", "add", origin, f.remote)
	write(t, filepath.Join(f.root, trackedFile), "tracked")
	runGit(t, f.root, "add", trackedFile)
	runGit(t, f.root, "commit", "-m", "fixture")
	runGit(t, f.root, "push", origin, "main")
	runGit(t, f.root, "remote", "set-head", origin, "main")
	entry := row{"pid": 135, "phase": "terminal"}
	if wt {
		f.wt = filepath.Join(p.cfg.Runs, "wt-"+safe(key))
		entry["worktree"], entry["worktree_repo"], entry["branch"] = f.wt, f.root, branch
		runGit(t, f.root, tree, "add", "-b", branch, f.wt, head)
		runGit(t, f.root, "push", origin, branch)
		f.spec = write(t, filepath.Join(f.wt, "docs", "specs", "issue-7.md"), "spec")
		f.scratch = write(t, filepath.Join(p.cfg.Runs, safe(key)+"-quality-1.json"), "{}")
		write(t, filepath.Join(p.cfg.State, safe(key)+"-review-2.pid"), "246\n")
	}
	must(t, config.WriteJSON(p.cfg.Ledger, row{key: entry}))
	must(t, config.WriteJSON(p.pendingPath, row{"merges": []any{key}}))
	// Only the read-only origin check is simulated. Git push, fetch and
	// worktree operations use the disposable local bare repository.
	p.git = func(dir string, args ...string) (string, error) {
		if args[0] == "remote" && args[1] == "get-url" {
			return remoteURL, nil
		}
		return git(dir, args...)
	}
	return f
}
func TestCleanupLifecycle(t *testing.T) {
	f := localFixture(t, true)
	p := f.p
	must(t, p.clean())
	if p.counts["clones_removed"] != 1 || !strings.Contains(strings.Join(p.lines, "\n"), "cleanup removable runs/") || !exists(f.spec) || !exists(f.scratch) {
		t.Fatal(p.lines, p.counts)
	}
	runGit(t, f.remote, "show-ref", "--verify", dryBranch)
	p.apply = true
	clear(p.counts)
	p.lines = nil
	must(t, p.clean())
	for _, field := range []string{"clones_removed", "ledger_purged", "pending_purged", "branches_local", "branches_remote", "worktrees_removed"} {
		if p.counts[field] != 1 {
			t.Error(field, p.counts, p.lines)
		}
	}
	if exists(f.root) || exists(f.wt) || exists(f.scratch) || p.counts[filesRemoved] != 3 {
		t.Fatal(p.counts, p.lines)
	}
	if _, err := git(f.remote, "show-ref", "--verify", dryBranch); err == nil {
		t.Fatal("remote ref remains")
	}
	if contents(t, p.cfg.Ledger) != "{}\n" {
		t.Fatal("ledger remains")
	}
}
func TestRemoteRefusalAndLocalGuards(t *testing.T) {
	f := localFixture(t, true)
	p := f.p
	p.apply = true
	old := p.git
	p.git = func(dir string, args ...string) (string, error) {
		if args[0] == "push" {
			return "", errInvalidGit
		}
		return old(dir, args...)
	}
	must(t, p.clean())
	if p.counts[blocked] != 1 || !exists(f.spec) || !exists(f.scratch) {
		t.Fatal(p.counts, p.lines)
	}
	runGit(t, f.root, "show-ref", "--verify", dryBranch)
	runGit(t, f.remote, "show-ref", "--verify", dryBranch)
	p.git = old
	it := p.items[key]
	if it.wt == "" {
		t.Fatal("no item")
	}
	if p.deleteLocal(it) == nil {
		t.Fatal("branch still checked out")
	}
	if p.origin(f.root, "org/other") == nil {
		t.Fatal("foreign origin")
	}
	runGit(t, f.wt, "add", "docs/specs/issue-7.md")
	if _, err := p.checkout(it); err == nil {
		t.Fatal("tracked spec authorized")
	}
	runGit(t, f.wt, "restore", "--staged", "docs/specs/issue-7.md")
	write(t, filepath.Join(f.wt, "other"), "manual")
	if p.check(key, it) == nil {
		t.Fatal("dirty checkout accepted")
	}
	if err := p.worktree(&it, key, row{tree: f.root}); err == nil {
		t.Fatal("wrong checkout")
	}
	runGit(t, f.root, "update-index", "--skip-worktree", trackedFile)
	if p.cleanTree(f.root, "") == nil {
		t.Fatal("skip-worktree accepted")
	}
}
func TestQuarantineReceiptRequired(t *testing.T) {
	f := localFixture(t, false)
	p := f.p
	slot, journal := p.reservation(f.root)
	must(t, os.Mkdir(slot, 0700))
	r, err := identities(repo, slot, f.root)
	must(t, err)
	must(t, os.Rename(f.root, filepath.Join(slot, movedName)))
	p.apply = true
	write(t, journal, `{"repo":"org/sample"}`)
	must(t, p.clean())
	if p.counts[blocked] != 1 || exists(f.root) {
		t.Fatal("adopted existing slot", p.lines)
	}
	must(t, config.WriteJSON(journal, r))
	must(t, p.clean())
	if !exists(f.root) || exists(slot) || exists(journal) || len(p.items) > 0 {
		t.Fatal("restore failed", p.lines)
	}
}
func TestQuarantineChangeRestored(t *testing.T) {
	f := localFixture(t, false)
	p := f.p
	original := p.git
	p.git = func(dir string, args ...string) (string, error) {
		if filepath.Base(dir) == movedName && args[0] == listRefs {
			runGit(t, dir, "tag", "after-move")
		}
		return original(dir, args...)
	}
	p.apply = true
	must(t, p.clean())
	if !exists(f.root) || p.counts["ledger_purged"] != 0 || p.counts["kept"] != 1 {
		t.Fatal(p.counts, p.lines)
	}
	runGit(t, f.root, "show-ref", "--verify", "refs/tags/after-move")
}
func TestRecheckAfterOpenItems(t *testing.T) {
	f := localFixture(t, false)
	p := f.p
	p.apply = true
	called := 0
	p.gh = func(args ...string) ([]byte, error) {
		if strings.Contains(args[len(args)-1], "/issues?") {
			called++
			if called == 2 {
				write(t, filepath.Join(f.root, trackedFile), "edited")
			}
		}
		return fakeGH(args...)
	}
	must(t, p.clean())
	if called != 2 || contents(t, filepath.Join(f.root, trackedFile)) != "edited" || p.counts["ledger_purged"] != 0 {
		t.Fatal(p.counts, p.lines)
	}
}
func TestRemoteOnlyAncestryPreview(t *testing.T) {
	f := localFixture(t, false)
	p := f.p
	root := p.cfg.Paths["local_root"]
	other := filepath.Join(root, "other")
	runGit(t, root, "clone", f.remote, other)
	runGit(t, other, "commit", "--allow-empty", "-m", "new default")
	runGit(t, other, "push", origin, "main")
	base := runGit(t, other, parse, head)
	before := runGit(t, f.root, "show-ref")
	must(t, p.clean())
	if p.counts["clones_removed"] != 1 || before != runGit(t, f.root, "show-ref") {
		t.Fatal(p.counts, p.lines)
	}
	if _, err := git(f.root, "cat-file", "-e", base); err == nil {
		t.Fatal("preview fetched into checkout")
	}
	p.cfg.Root = f.root
	clear(p.counts)
	p.apply = true
	must(t, p.clean())
	if !exists(f.root) || p.counts["ledger_purged"] != 1 || p.counts["clones_removed"] != 0 {
		t.Fatal(p.counts, p.lines)
	}
}
func TestReferenceAndPeerGuards(t *testing.T) {
	p := planForTest(t)
	tip := strings.Repeat("a", 40)
	listing := "ref: refs/heads/main\tHEAD\n" + tip + "\tHEAD"
	var response string
	p.git = func(string, ...string) (string, error) { return response, nil }
	for _, response = range []string{"", listing + "\n" + tip + "\tHEAD", listing + "\nbad\t" + dryBranch, strings.Replace(listing, "main", "..", 1)} {
		if _, err := p.remote("dir", dryBranch); err == nil {
			t.Fatal(response)
		}
	}
	response = dryBranch + " " + tip + " refs/heads/another"
	if _, err := p.local("dir", dryBranch); err == nil {
		t.Fatal("symbolic ref accepted")
	}
	response = "worktree elsewhere\x00branch " + dryBranch + "\x00\x00"
	if _, err := p.worktrees("dir"); err == nil {
		t.Fatal("relative worktree accepted")
	}
	p.ledger = row{key: row{"pid": 135}, "org/sample#8": row{"pid": 7}}
	if p.group(repo, map[string]bool{key: true}) != nil {
		t.Fatal("active sibling")
	}
	p.items[key] = item{files: map[string]stamp{"missing": {pid: 7}}}
	p.apply = true
	var kept keep
	if !errors.As(p.workers([]string{key}), &kept) {
		t.Fatal("reused PID ignored")
	}
}
