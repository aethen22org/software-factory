package review

import (
	"encoding/json"
	"fmt"
	"io"
	"maps"
	"slices"
	"strings"

	"software-factory/config"
	"software-factory/install"
	"software-factory/progress"
)

type labelReport = install.LabelReport

type set map[string]bool

func keys[V any](m map[string]V) []string { return append([]string{}, slices.Sorted(maps.Keys(m))...) }

func section(cfg config.Config, name string) map[string]any {
	m, _ := cfg.Raw[name].(map[string]any)
	return m
}

func text(raw any) string { s, _ := raw.(string); return s }

func labels(cfg config.Config, gh command, w io.Writer) labelReport {
	result := install.LabelGaps(cfg, gh)
	total := 0
	for _, missing := range result.Gaps {
		total += len(missing)
	}
	fmt.Fprintf(w, "label_bootstrap repos=%d gaps=%d unknown=%d\n", result.Repos, total, len(result.Unknown))
	for _, repo := range keys(result.Gaps) {
		for _, label := range result.Gaps[repo] {
			fmt.Fprintf(w, "label-bootstrap missing %s %s\n", repo, label)
		}
	}
	for _, repo := range result.Unknown {
		fmt.Fprintf(w, "label-bootstrap unknown %s %s\n", repo, result.Errors[repo])
	}
	if total == 0 && len(result.Unknown) == 0 {
		fmt.Fprintln(w, "label-bootstrap gaps none")
	}
	return result
}

type driftReport struct {
	Pending int      `json:"pending_user_decisions"`
	Roots   int      `json:"user_config_roots"`
	Paths   int      `json:"user_config_paths"`
	Files   []string `json:"files"`
	Failed  string   `json:"failed,omitempty"`
}

type audit struct {
	lines      []string
	assertions set
	groups     map[string]set
	failed     string
}

func (a *audit) add(root string, files []string) {
	if a.groups[root] == nil {
		a.groups[root] = set{}
	}
	for _, f := range files {
		a.groups[root][f] = true
	}
}

func readAudit(self command) audit {
	a := audit{assertions: set{}, groups: map[string]set{}}
	raw, err := self("sync-runtime", "--check", "--user-paths")
	if err != nil {
		a.failed = "drift audit failed: " + progress.Sanitize(err.Error(), 200)
		return a
	}
	for line := range strings.SplitSeq(string(raw), "\n") {
		line = strings.TrimSpace(line)
		code, rest, _ := strings.Cut(line, " ")
		switch code {
		case "USER-PATHS":
			var paths map[string][]string
			if json.Unmarshal([]byte(rest), &paths) != nil || paths == nil {
				return audit{assertions: set{}, groups: map[string]set{}, failed: "drift audit failed: unreadable user paths"}
			}
			for root, files := range paths {
				a.add(root, files)
			}
			continue
		case "ASSERT-DRIFT", "ASSERT-MISSING", "ASSERT-TARGET-MISSING":
			if names := strings.Fields(rest); len(names) > 0 {
				a.assertions[names[0]] = true
			}
		case "USER-CONFIG", "DRIFT", "DRIFT-DETAIL", "MARKER-DRIFT", "MARKER-MISSING", "MISSING-IN-DEFAULT", "STRAY-RUNTIME", "LOCAL-REF", "DESTINATION-PROTECTED", "SURFACE-EMPTY":
		default:
			continue
		}
		a.lines = append(a.lines, line)
	}
	slices.Sort(a.lines)
	return a
}

// Existing user files and unresolved live assertions are counted separately.
func (a *audit) decisions(recent []event, definitions map[string]any) set {
	answered := set{}
	for _, e := range recent {
		if e.Kind != "drift" || e.File == "" {
			continue
		}
		answered[e.File] = e.Decision != "" && e.Decision != "pending"
		switch {
		case definitions[e.File] != nil || strings.HasPrefix(e.RuntimeState, "ASSERT-"):
			a.assertions[e.File] = true
		case len(e.UserPaths) > 0:
			a.add(e.File, e.UserPaths)
		case !a.assertions[e.File] && a.groups[e.File] == nil:
			a.add(a.group(e.File), []string{e.File})
		}
	}
	return answered
}

func (a *audit) group(file string) string {
	for _, r := range keys(a.groups) {
		if strings.HasPrefix(file, r+"/") {
			return r
		}
	}
	return file
}

func drift(cfg config.Config, self command, recent []event, w io.Writer) driftReport {
	a := readAudit(self)
	assertions := section(cfg, "assert_surface")
	answered := a.decisions(recent, assertions)
	report := driftReport{Failed: a.failed}
	files := maps.Clone(a.assertions)
	for path := range a.assertions {
		if !answered[path] {
			report.Pending++
		}
	}
	for root, paths := range a.groups {
		before := report.Paths
		for file := range paths {
			files[file] = true
			if !answered[root] && !answered[file] {
				report.Paths++
			}
		}
		if before != report.Paths {
			report.Roots++
		}
	}
	report.Files = keys(files)
	installs := len(section(cfg, "sync_surface"))
	if installs == 0 {
		installs = 2
	}
	fmt.Fprintf(w, "declared_surface install=%d assert=%d\n", installs, len(assertions))
	if len(a.lines) > 0 {
		fmt.Fprintln(w, "drift audit "+strings.Join(a.lines, "\n"))
	}
	if a.failed != "" {
		fmt.Fprintln(w, a.failed)
	}
	fmt.Fprintf(w, "drift pending_owner_decisions=%d files=%d user_config_roots=%d user_config_paths=%d\n", report.Pending, len(report.Files), report.Roots, report.Paths)
	return report
}
