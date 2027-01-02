package scan

import (
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"

	"software-factory/config"
	"software-factory/progress"
)

var errScratch = errors.New("unverified worker scratch")

func scratchPrefix(stage string, n int) string {
	return fmt.Sprintf(".factory-tmp-%s-%d-", stage, n)
}

func (w *worker) prepareScratch(stage string, n int) error {
	path, err := os.MkdirTemp(w.worktree, scratchPrefix(stage, n))
	if err != nil {
		return err
	}
	w.scratch = filepath.Base(path)
	w.scratchID, err = scratchIdentity(path)
	return err
}

// Called only after the stage's delivery and label handoff have succeeded.
// Unverified leftovers stay available for inspection and never cause a retry.
func (i *issue) retireScratch(stage string) {
	entry := i.entry
	name := str(entry["scratch"])
	if name == "" || number(entry["pid"]) < 1 || !i.free(entry) || !progress.Finished(i.safeOutput(entry)) {
		return
	}
	n := attempt(entry, stage)
	if err := i.removeScratch(name, stage, n); err != nil {
		_ = i.log(row{"kind": "scratch", "status": "blocked", "item": i.key, "stage": stage, "attempt": n, "note": "worker scratch retained for inspection"})
		return
	}
	delete(entry, "scratch")
	delete(entry, "scratch_id")
}

func (i *issue) removeScratch(name, stage string, n int) error {
	suffix, ok := strings.CutPrefix(name, scratchPrefix(stage, n))
	if _, err := strconv.ParseUint(suffix, 10, 32); !ok || err != nil || n < 1 || !validStage(stage) {
		return errScratch
	}
	safe := safeName.ReplaceAllString(i.key, "-")
	out := filepath.Join(i.cfg.Runs, fmt.Sprintf("%s-%s-%d.out", safe, stage, n))
	tree := filepath.Join(i.cfg.Runs, "wt-"+safe)
	if i.entry["key"] != i.key || i.entry["run_out"] != filepath.ToSlash(out) ||
		i.entry["worktree"] != filepath.ToSlash(tree) || i.entry["worktree_repo"] != filepath.ToSlash(i.cfg.Root) {
		return errScratch
	}
	resolved, err := filepath.EvalSymlinks(tree)
	if err != nil || !samePath(resolved, tree) || !filepath.IsAbs(tree) || config.Redirected(i.cfg.Runs) || config.Redirected(tree) || i.registeredWorktree(tree) != nil {
		return errScratch
	}
	// Include HEAD as well as the index so a staged deletion cannot hide tracked work.
	tracked, err := i.git("-C", tree, "ls-files", "--cached", "--with-tree=HEAD", "--", name)
	if err != nil || len(tracked) != 0 {
		return errScratch
	}
	path := filepath.Join(tree, name)
	id, err := scratchIdentity(path)
	if err != nil || id != i.entry["scratch_id"] {
		return errScratch
	}
	if err = clearScratch(path); err != nil {
		return err
	}
	return removeEmptyScratch(path, id)
}

func removeEmptyScratch(path, id string) error {
	if current, err := scratchIdentity(path); err != nil || current != id {
		return errScratch
	}
	return os.Remove(path)
}

func scratchIdentity(path string) (string, error) {
	info, err := os.Lstat(path)
	if err != nil || (!info.IsDir() && !info.Mode().IsRegular()) || config.Redirected(path) {
		return "", errScratch
	}
	return config.FileID(info, path)
}

// Inspect everything before removing anything. Remove only those same entries,
// children first, relative to the open attempt directory.
func clearScratch(path string) error {
	root, err := os.OpenRoot(path)
	if err != nil {
		return err
	}
	defer root.Close()
	type item struct{ rel, id string }
	var entries []item
	err = fs.WalkDir(root.FS(), ".", func(rel string, d fs.DirEntry, err error) error {
		if err != nil || rel == "." {
			return err
		}
		name := strings.ToLower(d.Name())
		if name == ".git" || name == "specs" || name == ".env" || strings.HasPrefix(name, ".env.") || strings.Contains(name, ".tfstate") {
			return errScratch
		}
		id, err := scratchIdentity(filepath.Join(path, rel))
		if err != nil {
			return err
		}
		entries = append(entries, item{rel, id})
		return nil
	})
	if err != nil {
		return err
	}
	for _, file := range slices.Backward(entries) {
		if id, err := scratchIdentity(filepath.Join(path, file.rel)); err != nil || id != file.id {
			return errScratch
		}
		if err := root.Remove(file.rel); err != nil {
			return err
		}
	}
	return nil
}
