package install

import (
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"

	"software-factory/config"
)

const specs = "docs/specs"

type record struct {
	ID  string `json:"id"`
	SHA string `json:"sha256,omitempty"`
}

type journal struct {
	Source   string             `json:"source"`
	Incoming string             `json:"incoming"`
	Files    map[string]*record `json:"files"`
}

func fileID(path string) (string, error) {
	info, err := os.Lstat(path)
	if err != nil {
		return "", err
	}
	if !info.Mode().IsRegular() || config.Redirected(path) {
		return "", errors.New("invalid migration file")
	}
	return config.FileID(info, path)
}

func (repo repository) removed(source, incoming string) (map[string]string, error) {
	if !objectID.MatchString(source) || !objectID.MatchString(incoming) {
		return nil, errors.New("invalid migration commit")
	}
	if _, err := repo.git("merge-base", "--is-ancestor", source, incoming); err != nil {
		return nil, errors.New("migration requires fast-forward")
	}
	before, err := repo.tree(source, "logs", specs)
	if err != nil {
		return nil, err
	}
	after, err := repo.tree(incoming, "logs", specs)
	if err != nil {
		return nil, err
	}
	for name := range after {
		delete(before, name)
	}
	return before, nil
}

func (repo repository) snapshot(head, incoming string) (journal, error) {
	j := journal{Source: head, Incoming: incoming, Files: map[string]*record{}}
	allowed, err := repo.removed(head, incoming)
	if err != nil {
		return j, err
	}
	if _, err = repo.git("diff", "--cached", "--quiet", "HEAD", "--", "logs", specs); err != nil {
		return j, errors.New("staged migration paths")
	}
	for name := range allowed {
		path := filepath.Join(string(repo), name)
		if !safePath(string(repo), path, true) {
			return j, errors.New("invalid migration path")
		}
		id, err := fileID(path)
		if os.IsNotExist(err) {
			continue
		}
		if err != nil {
			return j, err
		}
		j.Files[name] = &record{ID: id}
	}
	return j, nil
}

func (repo repository) manifest(path string, restore bool) (journal, error) {
	var j journal
	head, err := repo.git("rev-parse", "HEAD")
	if err != nil {
		return j, err
	}
	incoming, err := repo.remote()
	if err != nil {
		return j, err
	}
	raw, err := os.ReadFile(filepath.Clean(path))
	if os.IsNotExist(err) && !restore {
		j, err = repo.snapshot(head, incoming)
		if err != nil {
			return j, err
		}
		return j, config.WriteJSON(path, j)
	}
	if err != nil {
		return j, err
	}
	if json.Unmarshal(raw, &j) != nil || j.Files == nil || (restore && head != j.Incoming) || (!restore && (head != j.Source || incoming != j.Incoming)) {
		return j, errors.New("migration checkout changed, retain snapshot")
	}
	allowed, err := repo.removed(j.Source, j.Incoming)
	if err != nil {
		return j, err
	}
	for name, r := range j.Files {
		if allowed[name] == "" || r == nil {
			return j, errors.New("unowned migration entry")
		}
	}
	return j, nil
}

func preserve(target, backup string, r *record) error {
	if r.SHA != "" {
		return errors.New("missing snapshot")
	}
	if err := os.MkdirAll(filepath.Dir(backup), 0700); err != nil {
		return err
	}
	return os.Rename(target, backup)
}
func moveFile(root, home, name string, r *record, restore bool) (bool, error) {
	target, backup := filepath.Join(root, name), filepath.Join(home, name)
	if !safePath(root, target, true) || !safePath(home, backup, true) {
		return false, errors.New("invalid migration path")
	}
	_, backupErr := os.Lstat(backup)
	_, targetErr := os.Lstat(target)
	current := backup
	if os.IsNotExist(backupErr) {
		current = target
	}
	id, err := fileID(current)
	if err != nil || id != r.ID {
		return false, errors.New("migration file changed")
	}
	if !restore && current == target {
		if err = preserve(target, backup, r); err != nil {
			return false, err
		}
		current = backup
	}
	data, err := os.ReadFile(filepath.Clean(current))
	if err != nil {
		return false, err
	}
	digest := fmt.Sprintf("%x", sha256.Sum256(data))
	if (restore || r.SHA != "") && digest != r.SHA {
		return false, errors.New("migration checksum mismatch")
	}
	if !restore {
		if _, err = os.Lstat(target); !os.IsNotExist(err) {
			return false, errors.New("writer recreated file, retain both copies")
		}
		r.SHA = digest
		return true, nil
	}
	if current == target {
		return false, nil
	}
	if !os.IsNotExist(targetErr) {
		return false, nil
	}
	if err = os.MkdirAll(filepath.Dir(target), 0700); err != nil {
		return false, err
	}
	return true, os.Rename(backup, target)
}

func migrateLocked(root string, restore bool, w io.Writer) error {
	home := filepath.Join(root, "state", "untrack-migration")
	path := filepath.Join(home, "manifest.json")
	if !safePath(root, path, true) {
		return errors.New("redirected migration manifest")
	}
	if _, err := os.Lstat(home); restore && os.IsNotExist(err) {
		fmt.Fprintln(w, "untrack-migration restored=0 (no snapshot)")
		return nil
	}
	j, err := repository(root).manifest(path, restore)
	if err != nil {
		return err
	}
	action := "preserved"
	if restore {
		action = "restored"
	}
	n := 0
	for _, name := range keys(j.Files) {
		moved, err := moveFile(root, home, name, j.Files[name], restore)
		if err != nil {
			return fmt.Errorf("%s: %w", name, err)
		}
		if moved {
			n++
			fmt.Fprintln(w, "untrack-migration", action, name)
		}
		if restore {
			if _, err := os.Lstat(filepath.Join(home, name)); os.IsNotExist(err) {
				delete(j.Files, name)
			} else {
				fmt.Fprintln(w, "untrack-migration kept-newer", name)
			}
		}
	}
	if err = config.WriteJSON(path, j); err != nil {
		return err
	}
	fmt.Fprintf(w, "untrack-migration %s=%d incoming=%s\n", action, n, j.Incoming)
	return nil
}

func migrate(root string, restore bool, w io.Writer) error {
	scan := filepath.Join(root, "state", "scan.lock")
	log := filepath.Join(root, "logs", "progress.jsonl.lock")
	if !safePath(root, scan, true) || !safePath(root, log, true) {
		return errors.New("redirected migration lock")
	}
	return config.WithLock(scan, 0, func() error {
		return config.WithLock(log, 0, func() error { return migrateLocked(root, restore, w) })
	})
}
