package scan

import (
	"errors"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
)

func scratchRun(t *testing.T, locked bool) (*fixture, string) {
	t.Helper()
	f := approvalRun(t, "triage", locked)
	f.comments = append(f.comments, post(author, 4, triageBody))
	tree := filepath.Join(f.cfg.Runs, "wt-org-demo-1")
	if err := os.MkdirAll(tree, 0700); err != nil {
		t.Fatal(err)
	}
	w := worker{worktree: tree}
	if err := w.prepareScratch("triage", 6); err != nil {
		t.Fatal(err)
	}
	entry := f.ledger[key]
	out := filepath.Join(f.cfg.Runs, "org-demo-1-triage-6.out")
	if err := os.Rename(str(entry["run_out"]), out); err != nil {
		t.Fatal(err)
	}
	entry["run_out"] = filepath.ToSlash(out)
	entry["key"], entry["worktree"], entry["worktree_repo"] = key, filepath.ToSlash(tree), filepath.ToSlash(f.cfg.Root)
	entry["scratch"], entry["scratch_id"] = w.scratch, w.scratchID
	f.git = func(args ...string) ([]byte, error) {
		if slices.Equal(args, []string{"-C", f.cfg.Root, "worktree", "list", "--porcelain", "-z"}) {
			return []byte("worktree " + filepath.ToSlash(tree) + "\x00detached\x00\x00"), nil
		}
		if !slices.Equal(args, []string{"-C", tree, "ls-files", "--cached", "--with-tree=HEAD", "--", w.scratch}) {
			t.Fatal(args)
		}
		return nil, nil
	}
	path := filepath.Join(tree, w.scratch)
	put(t, filepath.Join(path, "probe", ".terraform", "providers", "provider"), "temporary")
	put(t, filepath.Join(path, "body.md"), "temporary")
	return f, path
}

func TestScratchRetiredAfterVerifiedDelivery(t *testing.T) {
	for _, locked := range []bool{true, false} {
		f, path := scratchRun(t, locked)
		tree := filepath.Dir(path)
		keep := []string{"notes.txt", "docs/specs/issue-1.md", ".factory-tmp-triage-5-111/body", "legacy/probe"}
		for _, other := range keep {
			put(t, filepath.Join(tree, other), "preserve")
		}
		want := none
		if locked {
			want = "collect-triage"
		}
		i := f.plan(want)
		if _, err := os.Stat(path); !os.IsNotExist(err) || i.entry["scratch"] != nil || i.entry["lock"] != nil {
			t.Fatal(err, i.entry)
		}
		for _, other := range keep {
			if _, err := os.Stat(filepath.Join(tree, other)); err != nil {
				t.Fatal(err)
			}
		}
	}
}

func TestScratchUnsafeRetainedWithoutRetry(t *testing.T) {
	for _, reason := range []string{"legacy", "identity", "replacement", "wrong attempt", "location", "traversal", "unregistered", "tracked", "git failed", "hard link", "symlink", ".git", ".env", "docs/specs/issue-1.md", "old.tfstate"} {
		t.Run(reason, func(t *testing.T) {
			f, path := scratchRun(t, true)
			entry := f.ledger[key]
			switch reason {
			case "legacy":
				delete(entry, "scratch")
			case "identity":
				entry["scratch_id"] = "other"
			case "replacement":
				if err := os.Rename(path, path+"-old"); err != nil {
					t.Fatal(err)
				}
				put(t, filepath.Join(path, "body.md"), "user file")
			case "wrong attempt":
				entry["triage_attempt"] = 7
			case "location":
				entry["worktree"] = f.cfg.Root
			case "traversal":
				entry["scratch"] = filepath.Base(path) + "/../" + filepath.Base(path)
			case "unregistered":
				f.git = func(...string) ([]byte, error) { return nil, nil }
			case "tracked", "git failed":
				git := f.git
				f.git = func(args ...string) ([]byte, error) {
					if args[2] == "ls-files" {
						if reason == "git failed" {
							return nil, errors.New("unavailable index")
						}
						return []byte(filepath.Base(path) + "/body.md"), nil
					}
					return git(args...)
				}
			case "hard link", "symlink":
				link := os.Link
				if reason == "symlink" {
					link = os.Symlink
				}
				outside := filepath.Join(filepath.Dir(path), "user.md")
				put(t, outside, "user file")
				if err := link(outside, filepath.Join(path, "z-link")); err != nil {
					t.Skip(err)
				}
			default:
				put(t, filepath.Join(path, reason), "preserve")
			}
			i := f.plan("collect-triage")
			if _, err := os.Stat(filepath.Join(path, "body.md")); err != nil || i.entry["lock"] != nil || i.entry["phase"] != awaitTriage {
				t.Fatal(err, i.entry)
			}
			f.labels(i.labels...)
			f.plan(none)
			if reason != "legacy" {
				log, err := os.ReadFile(filepath.Clean(f.cfg.Progress))
				if err != nil || !strings.Contains(string(log), `"kind":"scratch"`) {
					t.Fatal("missing cleanup diagnostic", string(log), err)
				}
			}
		})
	}
}

func TestScratchRequiresFinishedWorkerAndDelivery(t *testing.T) {
	for _, state := range []string{alive, unknown, "no pid", "unfinished", "unverified", "terminal"} {
		t.Run(state, func(t *testing.T) {
			f, path := scratchRun(t, false)
			i := f.makeIssue()
			next := awaitTriage
			switch state {
			case alive, unknown:
				i.entry["windows_pids"] = []any{123}
				i.probe = func(pid int) string {
					if pid == 123 {
						return state
					}
					return dead
				}
			case "no pid":
				delete(i.entry, "pid")
			case "unfinished":
				put(t, str(i.entry["run_out"]), "still writing")
			case "terminal":
				next = "terminal"
			}
			if state != "unverified" {
				i.comments = f.comments
			}
			if err := i.reconcile(next); err != nil {
				t.Fatal(err)
			}
			if _, err := os.Stat(filepath.Join(path, "body.md")); err != nil {
				t.Fatal(err)
			}
		})
	}
}
