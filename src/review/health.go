package review

import (
	"bufio"
	"cmp"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"maps"
	"math"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"

	"software-factory/config"
	"software-factory/progress"
)

type event struct {
	TS, Kind, Item, Stage, Worker, Status, Note, Error, File, Decision string
	RuntimeState                                                       string   `json:"runtime_state"`
	UserPaths                                                          []string `json:"user_paths"`
	Duration                                                           any      `json:"duration_s"`
	Attempt                                                            json.RawMessage
	Skills                                                             any
	Actionable                                                         any
	Errors                                                             int
}

func readEvents(path string) ([]event, error) {
	f, err := os.Open(filepath.Clean(path))
	if errors.Is(err, os.ErrNotExist) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	defer f.Close()
	r := bufio.NewReader(f)
	var events []event
	for {
		line, err := r.ReadBytes('\n')
		var e event
		if json.Unmarshal(line, &e) == nil && e.Kind != "" {
			events = append(events, e)
		}
		if err == io.EOF {
			return events, nil
		}
		if err != nil {
			return nil, err
		}
	}
}

func recentEvents(events []event, cutoff time.Time) []event {
	var recent []event
	for _, e := range events {
		stamp, err := time.Parse(time.RFC3339, e.TS)
		if err != nil {
			stamp, err = time.Parse("2006-01-02T15:04:05", e.TS)
		}
		if err == nil && !stamp.Before(cutoff) {
			recent = append(recent, e)
		}
	}
	return recent
}

type attempt struct {
	item, stage string
	n           int
}
type measurement struct {
	skills  any
	seconds float64
}

func (e event) key() (attempt, bool) {
	// Preserve the original JSON representation to reject true, "1" and 1.0.
	n, err := strconv.Atoi(string(e.Attempt))
	return attempt{e.Item, e.Stage, n}, err == nil && e.Item != "" && e.Stage != ""
}

func (e event) measurement(index map[attempt]measurement) measurement {
	key, ok := e.key()
	if !ok {
		return measurement{}
	}
	return index[key]
}

// A launch or first usable transcript span can precede the review window.
func measurements(events []event) map[attempt]measurement {
	index := map[attempt]measurement{}
	for _, e := range events {
		key, ok := e.key()
		if !ok {
			continue
		}
		m := index[key]
		switch e.Kind {
		case "spawn":
			if e.Status == "ok" {
				m.skills = e.Skills
			}
		case "worker-summary":
			if d, ok := progress.Duration(e.Duration); ok && d > 0 && m.seconds == 0 {
				m.seconds = d
			}
		default:
			continue
		}
		index[key] = m
	}
	return index
}

var skillName = regexp.MustCompile(`^[a-z0-9][a-z0-9_-]{0,63}$`)

type role struct{ stage, source, paths string }

func evidence(stage string, observed, configured any) role {
	source := "observed"
	names, _ := observed.([]any)
	if observed == nil || (names != nil && len(names) == 0) {
		names, _ = configured.([]any)
		source = "candidate"
	}
	unknown := role{stage, "unknown", ""}
	if len(names) == 0 {
		return unknown
	}
	paths := make([]string, 0, len(names))
	for _, v := range names {
		name := text(v)
		if !skillName.MatchString(name) {
			return unknown
		}
		paths = append(paths, "skills/"+name+"/SKILL.md")
	}
	return role{stage, source, strings.Join(paths, ",")}
}

type skill struct {
	Stage  string   `json:"stage"`
	Source string   `json:"source"`
	Paths  []string `json:"paths"`
	Count  int      `json:"count"`
}
type counts map[role]int

func (c counts) rows() ([]skill, int) {
	roles := slices.SortedFunc(maps.Keys(c), func(a, b role) int {
		return cmp.Or(cmp.Compare(a.stage, b.stage), cmp.Compare(a.source, b.source), cmp.Compare(a.paths, b.paths))
	})
	rows := make([]skill, 0, len(roles))
	n := 0
	for _, r := range roles {
		paths := []string{}
		if r.paths != "" {
			paths = strings.Split(r.paths, ",")
		}
		rows = append(rows, skill{r.stage, r.source, paths, c[r]})
		n += c[r]
	}
	return rows, n
}

func skillText(rows []skill) string {
	var parts []string
	for _, r := range rows {
		parts = append(parts, strings.TrimSpace(fmt.Sprintf("%s %s x%d %s", r.Stage, r.Source, r.Count, strings.Join(r.Paths, ","))))
	}
	return strings.Join(parts, "; ")
}

type stageHealth struct {
	N         int     `json:"n"`
	Fail      int     `json:"fail"`
	Escalated int     `json:"escalated"`
	Avg       float64 `json:"avg_s"`
	Skills    []skill `json:"skills"`
	total     float64
	timed     int
	workers   map[string]int
	roles     counts
}

func (s *stageHealth) add(e event, m measurement, r role) {
	s.N++
	s.roles[r]++
	if e.Status == "fail" {
		s.Fail++
	}
	if e.Status == "escalated" {
		s.Escalated++
	}
	d, ok := progress.Duration(e.Duration)
	if !ok || d == 0 {
		d = 0
		if progress.Terminal(e.Status) {
			d = m.seconds
		}
	}
	if d > 0 {
		s.total += d
		s.timed++
	}
	s.workers[cmp.Or(e.Worker, "none")]++
}

func (s *stageHealth) print(w io.Writer, stage string) {
	s.Skills, _ = s.roles.rows()
	avg := s.total / float64(max(s.timed, 1))
	s.Avg = math.RoundToEven(avg*10) / 10
	flag := ""
	if s.Fail*5 > s.N {
		flag = " CHOKEPOINT:failure-rate"
	}
	if avg > 180 {
		flag += " CHOKEPOINT:slow"
	}
	parts := []string{}
	for _, worker := range keys(s.workers) {
		parts = append(parts, fmt.Sprintf("'%s': %d", worker, s.workers[worker]))
	}
	fmt.Fprintf(w, "stage %s n=%d fail=%d escalated=%d avg_s=%.0f workers={%s}%s skills=%s\n", stage, s.N, s.Fail, s.Escalated, avg, strings.Join(parts, ", "), flag, skillText(s.Skills))
}

type stall struct {
	Item   string  `json:"item"`
	Stage  string  `json:"stage"`
	Count  int     `json:"count"`
	Skills []skill `json:"skills"`
}

type failure struct {
	Error  string  `json:"error"`
	Count  int     `json:"count"`
	Skills []skill `json:"skills"`
}

type itemStage struct{ item, stage string }

func increment[K comparable](group map[K]counts, key K, r role) {
	if group[key] == nil {
		group[key] = counts{}
	}
	group[key][r]++
}

func (report *daily) issues(w io.Writer, items map[itemStage]counts, errs map[string]counts) {
	ordered := slices.SortedFunc(maps.Keys(items), func(a, b itemStage) int { return cmp.Or(cmp.Compare(a.item, b.item), cmp.Compare(a.stage, b.stage)) })
	for _, key := range ordered {
		rows, n := items[key].rows()
		if n < 6 {
			continue
		}
		name := key.item + "/" + key.stage
		report.Stalled = append(report.Stalled, name)
		report.Stalls = append(report.Stalls, stall{key.item, key.stage, n, rows})
		fmt.Fprintf(w, "CHOKEPOINT:stalled %s=%d skills=%s\n", name, n, skillText(rows))
	}
	if len(report.Stalls) == 0 {
		fmt.Fprintln(w, "stalled none")
	}
	for msg, group := range errs {
		rows, n := group.rows()
		report.Errors = append(report.Errors, failure{msg, n, rows})
	}
	slices.SortFunc(report.Errors, func(a, b failure) int { return cmp.Or(cmp.Compare(b.Count, a.Count), cmp.Compare(a.Error, b.Error)) })
	report.Errors = report.Errors[:min(8, len(report.Errors))]
	for _, r := range report.Errors {
		fmt.Fprintf(w, "error x%d %.120s skills=%s\n", r.Count, r.Error, skillText(r.Skills))
	}
}

// A failed dispatch has no worker evidence. The tick already counts the failure.
func (e event) dispatchError(errs map[string]counts, configured map[string]any) {
	if e.Status != "fail" {
		return
	}
	stage := cmp.Or(progress.Sanitize(e.Stage, 64), e.Kind)
	msg := e.Kind + " failed"
	if detail := progress.Sanitize(e.Error, 1000); detail != "" {
		msg += ": " + detail
	}
	increment(errs, msg, evidence(stage, nil, configured[stage]))
}

func (report *daily) summarize(cfg config.Config, w io.Writer, events, recent []event) {
	index := measurements(events)
	configured := section(cfg, "stage_skills")
	items, errs := map[itemStage]counts{}, map[string]counts{}
	var proposals []event
	actionable := 0
	for _, e := range recent {
		switch e.Kind {
		case "proposal":
			proposals = append(proposals, e)
		case "tick":
			report.Ticks++
			report.TickErrors += e.Errors
			if e.Actionable != nil && e.Actionable != false && e.Actionable != 0.0 {
				actionable++
			}
		case "spawn", "merge":
			e.dispatchError(errs, configured)
		case "stage":
			report.Stages++
			stage := cmp.Or(e.Stage, "unknown")
			m := e.measurement(index)
			r := evidence(stage, m.skills, configured[stage])
			if report.Health[stage] == nil {
				report.Health[stage] = &stageHealth{workers: map[string]int{}, roles: counts{}}
			}
			report.Health[stage].add(e, m, r)
			increment(items, itemStage{cmp.Or(e.Item, "unknown"), stage}, r)
			if e.Error != "" {
				increment(errs, progress.Sanitize(e.Error, 1000), r)
			}
		}
	}
	fmt.Fprintf(w, "WINDOW hours=%d events=%d ticks=%d stages=%d\nticks actionable=%d tick_errors=%d\n", report.Hours, len(recent), report.Ticks, report.Stages, actionable, report.TickErrors)
	for _, stage := range keys(report.Health) {
		report.Health[stage].print(w, stage)
	}
	report.issues(w, items, errs)
	fmt.Fprintf(w, "proposals filed in window=%d\n", len(proposals))
	for _, e := range proposals[:min(10, len(proposals))] {
		fmt.Fprintf(w, "  proposal %s %s\n", e.Item, progress.Sanitize(e.Note, 100))
	}
}
