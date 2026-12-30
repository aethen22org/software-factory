package cleanup

import (
	"errors"
	"maps"
	"os"
	"path/filepath"
	"regexp"
	"software-factory/config"
	"strconv"
	"strings"
)

type stamp struct {
	id        string
	size, mod int64
	pid       int
}

var (
	errInvalidFile = errors.New("resource identity mismatch")
	pidPattern     = regexp.MustCompile(`^[1-9]\d{0,9}$`)
)

func directory(path string) (string, error) {
	if err := direct(path); err != nil {
		return "", err
	}
	info, err := os.Lstat(path)
	if err != nil || !info.IsDir() {
		return "", errInvalidFile
	}
	return config.FileID(info, path)
}
func file(path string) (stamp, error) {
	if err := direct(path); err != nil {
		return stamp{}, err
	}
	info, err := os.Lstat(path)
	if err != nil || !info.Mode().IsRegular() {
		return stamp{}, errInvalidFile
	}
	id, err := config.FileID(info, path)
	return stamp{id: id, size: info.Size(), mod: info.ModTime().UnixNano()}, err
}
func (p *plan) stamp(path string) (stamp, error) {
	info, err := file(path)
	if err != nil || filepath.Ext(path) != ".pid" {
		return info, err
	}
	data, err := read(path)
	text := strings.TrimSpace(string(data))
	if err != nil || !pidPattern.MatchString(text) {
		return stamp{}, keep("scratch PID unreadable")
	}
	pid, err := strconv.Atoi(text)
	if err != nil || !p.dead(pid) {
		return stamp{}, keep("scratch PID active or unknown")
	}
	if after, err := file(path); err != nil || after != info {
		return stamp{}, errInvalidFile
	}
	info.pid = pid
	return info, nil
}
func (p *plan) scratch(key string) (map[string]stamp, error) {
	const stage = `(?:triage|spec|coding|review|review-recheck|adversary)-[1-9]\d*`
	files := map[string]stamp{}
	for dir, shape := range map[string]string{
		p.cfg.Runs:  `(?:` + stage + `\.out|quality-[1-9]\d*\.json)`,
		p.cfg.State: `(?:` + stage + `\.(?:stamp|md|pid|prompt)|(?:merge-evidence|forge-ping|review-turns-ping)\.md)`,
	} {
		if err := direct(dir); err != nil {
			return nil, err
		}
		entries, err := os.ReadDir(dir)
		if os.IsNotExist(err) {
			continue
		}
		if err != nil {
			return nil, err
		}
		re := regexp.MustCompile("^" + regexp.QuoteMeta(safe(key)) + "-" + shape + "$")
		for _, entry := range entries {
			if !re.MatchString(entry.Name()) {
				continue
			}
			path := filepath.Join(dir, entry.Name())
			if files[path], err = p.stamp(path); err != nil {
				return nil, err
			}
		}
	}
	return files, nil
}

func (p *plan) activity(key string, files map[string]stamp) error {
	if err := p.eligible(key); err != nil {
		return err
	}
	current, err := p.scratch(key)
	if err != nil {
		return err
	}
	if !maps.Equal(current, files) {
		return keep("scratch files changed")
	}
	return nil
}
func (p *plan) removeFiles(files map[string]stamp) error {
	// Preserve the last known PID until other scratch files are gone.
	for _, pid := range []bool{false, true} {
		for _, path := range keys(files) {
			if (files[path].pid > 0) != pid {
				continue
			}
			if p.apply {
				actual, err := p.stamp(path)
				if err != nil || actual != files[path] {
					return errInvalidFile
				}
				if err = os.Remove(path); err != nil {
					return err
				}
			} else if filepath.Ext(path) == ".json" {
				p.lines = append(p.lines, "cleanup removable runs/"+filepath.Base(path))
			}
			p.counts[filesRemoved]++
		}
	}
	return nil
}

func (p *plan) needsClone(other peer, repo string) bool {
	if repo == "" || p.ledger[other.key] != nil {
		return false
	}
	_, handoff := other.entry["handoff"]
	relevant := other.field == "work" || other.field == "spawned" || handoff || len(pids(other.entry)) > 0
	return relevant && (strings.HasPrefix(strings.ToLower(other.key), strings.ToLower(repo)+"#") || strings.EqualFold(str(other.entry["repo"]), repo))
}
func (p *plan) shared(it item, entry row) bool {
	for _, field := range []string{"run_out", "collected_out", tree} {
		if !set(entry[field]) {
			continue
		}
		path := str(entry[field])
		if direct(path) != nil || config.Within(it.wt, path) || config.Canonical(it.root) != config.Canonical(p.cfg.Root) && config.Within(it.root, path) {
			return true
		}
		for f := range it.files {
			if config.Canonical(f) == config.Canonical(path) {
				return true
			}
		}
	}
	return false
}
func (p *plan) exclusive(key string, it item) error {
	for _, other := range p.peers {
		if other.key == key {
			continue
		}
		if p.needsClone(other, it.repo) {
			return keep("pending item needs clone")
		}
		if it.branch != "" && other.entry["branch"] == it.branch && strings.HasPrefix(strings.ToLower(other.key), strings.ToLower(it.repo)+"#") {
			return keep("branch ownership ambiguous")
		}
		if p.shared(it, other.entry) {
			return keep("resource shared by another item")
		}
	}
	return nil
}
