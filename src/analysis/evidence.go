package analysis

import (
	"errors"
	"fmt"
	"math"
	"slices"
	"strconv"
	"strings"
	"time"

	"software-factory/config"
	"software-factory/policy"
)

var ErrRejected = errors.New("overall Sonar gate rejected this revision")
var errEvidence = errors.New("incomplete or inconsistent Sonar evidence")

type measurement struct {
	Key       string `json:"metricKey"`
	Op        string `json:"comparator"`
	Actual    string `json:"actualValue"`
	Threshold string `json:"errorThreshold"`
	Status    string `json:"status"`
}
type outcome struct {
	Status     string        `json:"status"`
	Ignored    *bool         `json:"ignoredConditions"`
	Conditions []measurement `json:"conditions"`
}

func (m measurement) exceeds(r rule) (bool, error) {
	v, err := strconv.ParseFloat(m.Actual, 64)
	if err != nil || math.IsNaN(v) || math.IsInf(v, 0) || v < 0 {
		return false, errEvidence
	}
	limit, err := strconv.ParseFloat(m.Threshold, 64)
	if err != nil || limit != float64(r.Limit) || r.Op != m.Op {
		return false, errEvidence
	}
	switch {
	case strings.HasSuffix(m.Key, "_rating"):
		if v != math.Trunc(v) || v < 1 || v > 5 {
			return false, errEvidence
		}
	case m.Key == "violations":
		if v != math.Trunc(v) {
			return false, errEvidence
		}
	default:
		if v > 100 {
			return false, errEvidence
		}
	}
	return r.Op == "GT" && v > limit || r.Op == "LT" && v < limit, nil
}

func (o outcome) verify(rules conditions, negativeCanary bool) error {
	if o.Ignored == nil || *o.Ignored || len(o.Conditions) != len(rules) {
		return errEvidence
	}
	seen := map[string]bool{}
	expected := "OK"
	if negativeCanary {
		expected = "ERROR"
	}
	for _, m := range o.Conditions {
		r, ok := rules[m.Key]
		if !ok || seen[m.Key] {
			return errEvidence
		}
		seen[m.Key] = true
		failed, err := m.exceeds(r)
		if err != nil {
			return err
		}
		verdict := "OK"
		if failed {
			verdict = "ERROR"
		}
		if m.Status != verdict || failed != (negativeCanary && m.Key == "coverage") {
			return ErrRejected
		}
	}
	if o.Status != expected {
		return ErrRejected
	}
	return nil
}

func (s *server) result(id, project string) (string, outcome, error) {
	var response struct{ ProjectStatus outcome }
	for {
		var task struct {
			Task struct{ ID, ComponentKey, Status, AnalysisID string }
		}
		if err := s.get("ce/task", params{"id": id}, &task); err != nil {
			return "", outcome{}, err
		}
		row := task.Task
		if row.ID != id || row.ComponentKey != project {
			return "", outcome{}, errEvidence
		}
		switch row.Status {
		case "SUCCESS":
			if row.AnalysisID == "" {
				return "", outcome{}, errEvidence
			}
			err := s.get("qualitygates/project_status", params{"analysisId": row.AnalysisID}, &response)
			return row.AnalysisID, response.ProjectStatus, err
		case "IN_PROGRESS", "PENDING":
			time.Sleep(2 * time.Second)
		default:
			return "", outcome{}, errors.New("Sonar compute task failed")
		}
	}
}

func (s *server) latest(project, head, id string) error {
	var rows struct {
		Analyses []struct {
			Key, ProjectVersion string
			Revision            *string
		}
	}
	if err := s.get("project_analyses/search", params{"project": project, "ps": "1"}, &rows); err != nil {
		return err
	}
	if len(rows.Analyses) != 1 || id == "" {
		return errEvidence
	}
	r := rows.Analyses[0]
	if r.Key != id || r.ProjectVersion != head || (r.Revision != nil && *r.Revision != head) {
		return errEvidence
	}
	return nil
}

type component struct {
	Path, Language, Qualifier string
	Measures                  []struct{ Metric, Value string }
}
type paging struct {
	Total               *int
	PageIndex, PageSize int
}

func appendComponents(found map[string]component, rows []component) error {
	for _, row := range rows {
		if row.Qualifier != "FIL" || row.Path == "" || found[row.Path].Path != "" {
			return errEvidence
		}
		found[row.Path] = row
	}
	return nil
}

func (s *server) components(project string) (map[string]component, error) {
	found := map[string]component{}
	total := -1
	for page := 1; page <= maxPages; page++ {
		var data struct {
			BaseComponent struct{ Key string }
			Paging        paging
			Components    []component
		}
		args := params{"component": project, "strategy": "leaves", "qualifiers": "FIL", "metricKeys": "ncloc,lines_to_cover,uncovered_lines", "ps": "100", "p": strconv.Itoa(page)}
		if err := s.get("measures/component_tree", args, &data); err != nil {
			return nil, err
		}
		p := data.Paging
		if p.Total == nil || p.PageIndex != page || p.PageSize != 100 || data.BaseComponent.Key != project {
			return nil, errEvidence
		}
		if page == 1 {
			total = *p.Total
		}
		if *p.Total != total || len(data.Components) != min(100, total-len(found)) {
			return nil, errEvidence
		}
		if err := appendComponents(found, data.Components); err != nil {
			return nil, err
		}
		if len(found) == total {
			return found, nil
		}
	}
	return nil, errEvidence
}

type counts struct{ hit, total int64 }

func (c component) counts() (counts, error) {
	values := map[string]int64{}
	for _, m := range c.Measures {
		if m.Metric != "lines_to_cover" && m.Metric != "uncovered_lines" {
			continue
		}
		n, err := strconv.ParseUint(m.Value, 10, 31)
		if _, ok := values[m.Metric]; ok || err != nil {
			return counts{}, errEvidence
		}
		values[m.Metric] = int64(n)
	}
	total, missed := values["lines_to_cover"], values["uncovered_lines"]
	if len(values) == 1 || missed > total {
		return counts{}, errEvidence
	}
	return counts{total - missed, total}, nil
}

func sourceLanguage(name string) string {
	if strings.HasSuffix(name, "_test.go") || (strings.HasPrefix(name, "tests/") && (strings.HasSuffix(name, ".py") || policy.Language(name) == "javascript")) {
		return ""
	}
	return policy.Language(name)
}

func verifySources(found map[string]component, files, languages []string, minimum int, hits map[string]bool) error {
	totals := map[string]counts{}
	for _, lang := range languages {
		if coveredLanguage(lang) {
			totals[lang] = counts{}
		}
	}
	covered := map[string]bool{}
	for _, file := range files {
		lang := sourceLanguage(file)
		if lang == "yaml" || len(profilesByLanguage[lang]) == 0 || !slices.Contains(languages, lang) {
			continue
		}
		row := found[file]
		if !slices.Contains(profilesByLanguage[lang], row.Language) {
			return fmt.Errorf("Sonar did not analyze a tracked %s source", lang)
		}
		if !coveredLanguage(lang) {
			continue
		}
		values, err := row.counts()
		if err != nil {
			return err
		}
		prev := totals[lang]
		totals[lang] = counts{prev.hit + values.hit, prev.total + values.total}
		covered[file] = values.hit > 0
	}
	return verifyTotals(totals, covered, hits, minimum)
}

func verifyTotals(totals map[string]counts, covered, hits map[string]bool, minimum int) error {
	for file := range hits {
		if !covered[file] {
			return errCoverage
		}
	}
	for lang, c := range totals {
		if c.total == 0 || c.hit*100 < int64(minimum)*c.total {
			return fmt.Errorf("missing or insufficient Sonar %s coverage", lang)
		}
	}
	return nil
}

func coveredLanguage(lang string) bool {
	return lang == "python" || lang == "go" || lang == "kotlin" || lang == "javascript"
}

type issue struct {
	Rule      string              `json:"rule"`
	Component string              `json:"component,omitempty"`
	Path      string              `json:"path"`
	Line      *int                `json:"line"`
	Impacts   []map[string]string `json:"impacts"`
}

func (s *server) writeReport(dest, project, head string, status outcome) error {
	issues := []issue{}
	for page := 1; page <= maxPages; page++ {
		var data struct {
			Issues []issue
			Paging paging
		}
		if err := s.get("issues/search", params{"components": project, "resolved": "false", "ps": "500", "p": strconv.Itoa(page)}, &data); err != nil {
			return err
		}
		for _, i := range data.Issues {
			i.Path = strings.TrimPrefix(i.Component, project+":")
			i.Component = ""
			issues = append(issues, i)
		}
		if data.Paging.Total != nil && len(issues) == *data.Paging.Total {
			report := map[string]any{"head": head, "status": status.Status, "conditions": status.Conditions, "issues": issues}
			return config.WriteJSON(dest, report)
		}
	}
	return errEvidence
}
