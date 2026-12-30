package cleanup

import (
	"bufio"
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"maps"
	"math"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"time"

	"software-factory/config"
)

func direct(path string) error {
	if !filepath.IsAbs(path) || strings.Contains("/"+filepath.ToSlash(path)+"/", "/../") {
		return errors.New("unsafe path")
	}
	for p := path; ; p = filepath.Dir(p) {
		if config.Redirected(p) {
			return errors.New("redirected path")
		}
		if p == filepath.Dir(p) {
			return nil
		}
	}
}
func exists(path string) bool {
	_, err := os.Lstat(path)
	return !os.IsNotExist(err)
}
func read(path string) ([]byte, error) {
	if err := direct(path); err != nil {
		return nil, err
	}
	dir, err := os.OpenRoot(filepath.Dir(path))
	if err != nil {
		return nil, err
	}
	defer dir.Close()
	return dir.ReadFile(filepath.Base(path))
}
func decode(raw []byte, dst any) error {
	decoder := json.NewDecoder(bytes.NewReader(raw))
	decoder.UseNumber()
	if decoder.Decode(dst) != nil || decoder.Decode(new(any)) != io.EOF {
		return errors.New("invalid data")
	}
	return nil
}
func readState(path string) (row, error) {
	raw, err := read(path)
	if os.IsNotExist(err) {
		return row{}, nil
	}
	if err != nil {
		return nil, err
	}
	var obj row
	if decode(raw, &obj) != nil || obj == nil {
		return nil, errors.New("invalid state")
	}
	return obj, nil
}

func filter(raw []byte, cutoff time.Time) ([]byte, int, int) {
	reader := bufio.NewReader(bytes.NewReader(raw))
	var out bytes.Buffer
	kept, dropped := 0, 0
	for {
		line, err := reader.ReadBytes('\n')
		if len(line) > 0 {
			var event struct{ TS string }
			if json.Unmarshal(line, &event) == nil && expired(event.TS, cutoff) {
				dropped++
			} else {
				kept++
				out.Write(line)
			}
		}
		if err != nil {
			break
		}
	}
	return out.Bytes(), kept, dropped
}
func expired(raw string, cutoff time.Time) bool {
	ts, err := time.Parse(time.RFC3339, raw)
	if err != nil {
		ts, err = time.Parse("2006-01-02T15:04:05", raw)
	}
	return err == nil && ts.Before(cutoff)
}
func (p *plan) retain() error {
	path := p.cfg.Progress
	days, err := strconv.ParseFloat(fmt.Sprint(p.cfg.Raw["retention_days"]), 64)
	if err != nil || days <= 0 || math.IsNaN(days) || math.IsInf(days, 0) {
		days = 1
	}
	if days > 100000 {
		return errors.New("retention window too long")
	}
	cutoff := time.Now().UTC().Add(-time.Duration(days * float64(24*time.Hour)))
	raw, err := read(path)
	if err != nil && !os.IsNotExist(err) {
		return err
	}
	_, kept, dropped := filter(raw, cutoff)
	if dropped > 0 && p.apply {
		err = config.WithLock(path+".lock", -1, func() error {
			data, err := read(path)
			if err != nil {
				return err
			}
			var output []byte
			output, kept, dropped = filter(data, cutoff)
			if dropped == 0 {
				return nil
			}
			return config.WriteFile(path, output)
		})
		if err != nil {
			return err
		}
	}
	p.counts["logs_purged"] = dropped
	p.lines = append(p.lines, fmt.Sprintf("cleanup log-retention days=%g kept=%d purged=%d", days, kept, dropped))
	return nil
}
func obj(v any) row    { m, _ := v.(row); return m }
func str(v any) string { s, _ := v.(string); return s }
func number(v any) int {
	switch n := v.(type) {
	case int:
		return n
	case json.Number:
		if value, err := strconv.Atoi(n.String()); err == nil {
			return value
		}
	}
	return 0
}
func set(v any) bool {
	switch value := v.(type) {
	case nil:
		return false
	case string:
		return value != ""
	case bool:
		return value
	case []any:
		return len(value) > 0
	case row:
		return len(value) > 0
	case json.Number:
		return value != "0"
	}
	return true
}
func anySet(entry row, fields ...string) bool {
	for _, field := range fields {
		if set(entry[field]) {
			return true
		}
	}
	return false
}
func pids(e row) []int {
	var ids []int
	for field, v := range e {
		if field == "pid" || strings.HasSuffix(field, "_pid") {
			ids = append(ids, number(v))
		}
	}
	for _, field := range []string{"attempt_pids", "apids", "windows_pids", "pids"} {
		raw, ok := e[field]
		if !ok {
			continue
		}
		switch values := raw.(type) {
		case row:
			for _, v := range values {
				ids = append(ids, number(v))
			}
		case []any:
			for _, v := range values {
				ids = append(ids, number(v))
			}
		default:
			ids = append(ids, 0)
		}
	}
	return ids
}
func (p *plan) busy(e row, require bool) bool {
	ids := pids(e)
	if len(ids) == 0 {
		return require
	}
	for _, pid := range ids {
		if pid <= 0 || !p.dead(pid) {
			return true
		}
	}
	return false
}

type peer struct {
	field, key string
	entry      row
}

var pendingFields = []string{"work", "spawned", "capped", "worktree_cleaned", "merges", "popped"}

func pendingKey(v any) string {
	if name, ok := v.(string); ok {
		return name
	}
	return str(obj(v)["key"])
}
func peerRows(ledger, pending row) ([]peer, error) {
	var peers []peer
	for k, v := range ledger {
		if obj(v) == nil {
			return nil, errors.New("invalid ledger")
		}
		peers = append(peers, peer{"", k, obj(v)})
	}
	for _, field := range pendingFields {
		value, ok := pending[field]
		if !ok {
			continue
		}
		items, ok := value.([]any)
		if !ok {
			return nil, errors.New("invalid pending records")
		}
		for _, v := range items {
			name := pendingKey(v)
			if name == "" {
				return nil, errors.New("missing pending key")
			}
			peers = append(peers, peer{field, name, obj(v)})
		}
	}
	return peers, nil
}

var unsafeChar = regexp.MustCompile(`[^A-Za-z0-9._-]`)

func safe(key string) string { return unsafeChar.ReplaceAllString(key, "-") }

func (p *plan) eligible(key string) error {
	entry := obj(p.ledger[key])
	if p.busy(entry, true) {
		return keep("pid alive or unknown")
	}
	phase := str(entry["phase"])
	switch phase {
	case "blocked", "escalated", "await-merge":
		return keep("outstanding work")
	}
	if !strings.HasPrefix(key, "project:") && strings.HasSuffix(phase, "-in-flight") {
		return keep("active stage")
	}
	if anySet(entry, "landing", "lock", "thread_ids", "unresolved", "head_rewrite", "duplicate_pid", "duplicate_count", "repair", "handoff") {
		return keep("outstanding work")
	}
	if set(entry["run_out"]) && (str(entry["run_out"]) == "" || entry["collected_out"] != entry["run_out"]) {
		return keep("uncollected run")
	}
	for _, other := range p.peers {
		if other.key == key && other.field != "" && p.pendingBusy(other.entry) {
			return keep("pending handoff or pid")
		}
		if other.key != key && strings.EqualFold(safe(other.key), safe(key)) {
			return keep("ambiguous scratch key")
		}
	}
	return nil
}
func (p *plan) pendingBusy(entry row) bool {
	_, handoff := entry["handoff"]
	return handoff || anySet(entry, "lock", "landing", "thread_ids", "unresolved") || p.busy(entry, false)
}

func (p *plan) pendingAfter(finished map[string]bool) (row, int) {
	updated := maps.Clone(p.pending)
	removed := 0
	for _, field := range pendingFields {
		values, ok := p.pending[field].([]any)
		if !ok {
			continue
		}
		kept := make([]any, 0, len(values))
		for _, v := range values {
			if finished[pendingKey(v)] {
				removed++
			} else {
				kept = append(kept, v)
			}
		}
		updated[field] = kept
	}
	return updated, removed
}

func (p *plan) prune(finished map[string]bool) error {
	if len(finished) == 0 {
		return nil
	}
	updated, removed := p.pendingAfter(finished)
	if p.apply {
		if err := p.checkState(); err != nil {
			return err
		}
		if removed > 0 {
			if err := config.WriteJSON(p.pendingPath, updated); err != nil {
				return err
			}
		}
		remaining := maps.Clone(p.ledger)
		for key := range finished {
			delete(remaining, key)
		}
		if err := config.WriteJSON(p.cfg.Ledger, remaining); err != nil {
			return err
		}
	}
	p.counts["pending_purged"] = removed
	p.counts["ledger_purged"] = len(finished)
	return nil
}
