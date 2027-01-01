package install

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"regexp"
	"strings"

	"software-factory/config"
	"software-factory/runner/host"
)

type LabelReport struct {
	Repos   int                 `json:"repos"`
	Gaps    map[string][]string `json:"gaps"`
	Unknown []string            `json:"unknown"`
	Errors  map[string]string   `json:"unknown_errors"`
}

type labelAPI = func(...string) ([]byte, error)

func github(args ...string) ([]byte, error) {
	cmd, err := host.Command(context.Background(), append([]string{"gh"}, args...)...)
	if err != nil {
		return nil, err
	}
	return cmd.Output()
}

func readJSON(gh labelAPI, dst any, args ...string) bool {
	data, err := gh(args...)
	return err == nil && json.Unmarshal(data, dst) == nil
}

var account = regexp.MustCompile("^[A-Za-z0-9][A-Za-z0-9-]*$")

func listRepos(gh labelAPI, scope, owner string) ([]string, bool) {
	if !account.MatchString(owner) {
		return nil, false
	}
	var names []string
	if scope == "personal" {
		var rows []struct{ NameWithOwner string }
		if !readJSON(gh, &rows, "repo", "list", owner, "--json", "nameWithOwner", "--limit", "1000") || rows == nil {
			return nil, false
		}
		for _, row := range rows {
			names = append(names, row.NameWithOwner)
		}
		return names, true
	}
	var pages [][]struct {
		Name string `json:"full_name"`
	}
	if !readJSON(gh, &pages, "api", "--paginate", "--slurp", "orgs/"+owner+"/repos?per_page=100") || len(pages) == 0 {
		return nil, false
	}
	for _, page := range pages {
		if page == nil {
			return nil, false
		}
		for _, row := range page {
			names = append(names, row.Name)
		}
	}
	return names, true
}

func watched(cfg config.Config, gh labelAPI, errs map[string]string) []string {
	owners, _ := cfg.Raw["owners"].(object)
	repos := map[string]bool{}
	for _, scope := range []string{"personal", "org"} {
		owner, _ := owners[scope].(string)
		if owner == "" {
			continue
		}
		names, ok := listRepos(gh, scope, owner)
		if !ok {
			errs["repo-list:"+scope+" repos"] = "unreadable repository list"
			continue
		}
		for _, name := range names {
			login, _, _ := strings.Cut(name, "/")
			if strings.EqualFold(login, owner) && issue.MatchString(name+"#1") {
				repos[name] = true
			}
		}
	}
	return keys(repos)
}

func missingLabels(gh labelAPI, repo string, wanted []string) ([]string, string) {
	if len(wanted) == 0 {
		return nil, "missing or invalid label inventory"
	}
	const unreadable = "unreadable label page"
	var pages [][]struct{ Name string }
	if !readJSON(gh, &pages, "api", "--paginate", "--slurp", "repos/"+repo+"/labels?per_page=100") || len(pages) == 0 {
		return nil, unreadable
	}
	have := map[string]bool{}
	for _, page := range pages {
		if page == nil {
			return nil, unreadable
		}
		for _, row := range page {
			if row.Name == "" {
				return nil, unreadable
			}
			have[strings.ToLower(row.Name)] = true
		}
	}
	var missing []string
	for _, label := range wanted {
		if !have[label] {
			missing = append(missing, label)
		}
	}
	return missing, ""
}

var labelName = regexp.MustCompile(`^[a-z0-9][a-z0-9:-]{0,49}$`)

func desiredLabels(cfg config.Config) []string {
	locks, _ := cfg.Raw["working_labels"].(object)
	if len(locks) == 0 {
		return nil
	}
	wanted := map[string]bool{}
	labels, ok := cfg.Raw["repository_labels"].([]any)
	if !ok && cfg.Raw["repository_labels"] != nil {
		return nil
	}
	for _, v := range locks {
		labels = append(labels, v)
	}
	for _, v := range labels {
		name, _ := v.(string)
		if !labelName.MatchString(name) || wanted[name] {
			return nil
		}
		wanted[name] = true
	}
	return keys(wanted)
}

// LabelGaps is the same read-only inventory for daily reporting and setup.
func LabelGaps(cfg config.Config, gh labelAPI) LabelReport {
	wanted := desiredLabels(cfg)
	result := LabelReport{Gaps: map[string][]string{}, Errors: map[string]string{}}
	repos := watched(cfg, gh, result.Errors)
	result.Repos = len(repos)
	for _, repo := range repos {
		missing, problem := missingLabels(gh, repo, wanted)
		if problem != "" {
			result.Errors[repo] = problem
		} else if len(missing) > 0 {
			result.Gaps[repo] = missing
		}
	}
	result.Unknown = keys(result.Errors)
	return result
}

func validateLabels(cfg config.Config) error {
	locks, _ := cfg.Raw["working_labels"].(object)
	stages := strings.Fields("triage spec coding review adversary review-recheck")
	if len(locks) != len(stages) {
		return errors.New("expected six factory working labels")
	}
	for _, stage := range stages {
		if locks[stage] != "factory:working-"+stage {
			return fmt.Errorf("invalid lock label for %s", stage)
		}
	}
	if len(desiredLabels(cfg)) == 0 {
		return errors.New("invalid or duplicate factory label")
	}
	return nil
}

func bootstrapLabels(cfg config.Config, gh labelAPI, w io.Writer) error {
	if authority(cfg) != "orchestrator" {
		return errors.New("label bootstrap requires orchestrator authority")
	}
	if cfg.Raw["owners"] == nil {
		return nil
	}
	if err := validateLabels(cfg); err != nil {
		return err
	}
	report := LabelGaps(cfg, gh)
	var problems []error
	for _, repo := range report.Unknown {
		problems = append(problems, fmt.Errorf("label-bootstrap unknown %s %s", repo, report.Errors[repo]))
	}
	for _, repo := range keys(report.Gaps) {
		for _, name := range report.Gaps[repo] {
			if err := createLabel(gh, repo, name, w); err != nil {
				problems = append(problems, err)
			}
		}
	}
	return errors.Join(problems...)
}

func createLabel(gh labelAPI, repo, name string, w io.Writer) error {
	var created struct{ Name string }
	if readJSON(gh, &created, "api", "--method", "POST", "repos/"+repo+"/labels", "-f", "name="+name, "-f", "color=0e7a6f", "-f", "description=Software Factory "+name) && created.Name == name {
		fmt.Fprintln(w, "label-bootstrap created", repo, name)
		return nil
	}
	// A concurrent setup may have created this label. Never overwrite it.
	if remain, problem := missingLabels(gh, repo, []string{name}); len(remain) > 0 || problem != "" {
		return fmt.Errorf("label-bootstrap failed %s %s", repo, name)
	}
	return nil
}
