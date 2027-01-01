package install

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"strings"

	"software-factory/config"
	"software-factory/runner/host"
	"software-factory/workflow"
)

const qualityCheck = "quality / factory-quality"
const actionsApp = 15368

func (o options) validateSetup() error {
	if o.setupRepo != "" && (!issue.MatchString(o.setupRepo+"#1") || o.ping != "" || o.paths || o.preserve || o.restore || o.stopped) {
		return errors.New("use --setup-repo owner/repo with optional --quality-ref and --dry-run")
	}
	if o.qualityRef != "" && (o.setupRepo == "" || !objectID.MatchString(o.qualityRef)) {
		return errors.New("--quality-ref requires --setup-repo and a full commit SHA")
	}
	return nil
}

// This separate operation never copies runtime files or edits any other repository.
func setupPublic(cfg config.Config, o options, w io.Writer, gh labelAPI, write func(change) error) error {
	owners, _ := cfg.Raw["owners"].(object)
	org, _ := owners["org"].(string)
	owner, _, _ := strings.Cut(o.setupRepo, "/")
	if !strings.EqualFold(org, owner) || (!o.check && authority(cfg) != "orchestrator") {
		return errors.New("repository setup requires the configured organization and orchestrator authority")
	}
	if err := validateLabels(cfg); err != nil {
		return err
	}
	changes, err := protections(cfg, o, gh)
	if err != nil {
		return err
	}
	missing, problem := missingLabels(gh, o.setupRepo, desiredLabels(cfg))
	if problem != "" {
		return errors.New(problem)
	}
	if err := applyProtections(cfg, o, changes, w, gh, write); err != nil {
		return err
	}
	for _, name := range missing {
		if o.check {
			fmt.Fprintln(w, "label-bootstrap missing", o.setupRepo, name)
		} else if err := createLabel(gh, o.setupRepo, name, w); err != nil {
			return err
		}
	}
	fmt.Fprintf(w, "repo-setup %s check=%t settings=%d labels=%d\n", o.setupRepo, o.check, len(changes), len(missing))
	return nil
}

type change struct {
	method, path string
	body         object
}

func applyProtections(cfg config.Config, o options, plan []change, w io.Writer, gh labelAPI, write func(change) error) error {
	for _, c := range plan {
		fmt.Fprintln(w, "repo-setup", c.method, c.path)
		if o.check {
			continue
		}
		if err := write(c); err != nil {
			return err
		}
	}
	if !o.check && len(plan) > 0 {
		if remaining, err := protections(cfg, o, gh); err != nil || len(remaining) != 0 {
			return errors.New("repository settings not verified, repeat the setup preview")
		}
	}
	return nil
}

func writeGitHub(c change) error {
	body, err := json.Marshal(c.body)
	if err != nil {
		return err
	}
	cmd, err := host.Command(context.Background(), "gh", "api", "--method", c.method, c.path, "--input", "-")
	if err != nil {
		return err
	}
	cmd.Stdin = bytes.NewReader(body)
	if err = cmd.Run(); err != nil {
		return fmt.Errorf("%s %s failed: %w", c.method, c.path, err)
	}
	return nil
}

func protections(cfg config.Config, o options, gh labelAPI) ([]change, error) {
	path := "repos/" + o.setupRepo
	patch, err := publicSettings(gh, path, o.setupRepo)
	if err != nil {
		return nil, err
	}
	if o.qualityRef != "" {
		if err := verifyCaller(cfg, o, gh); err != nil {
			return nil, err
		}
	}
	approvalPath := path + "/actions/permissions/fork-pr-contributor-approval"
	var approval struct {
		Policy string `json:"approval_policy"`
	}
	if !readJSON(gh, &approval, "api", approvalPath) {
		return nil, errors.New("cannot verify external workflow approval")
	}
	rules, err := missingRules(gh, path, o.qualityRef != "")
	if err != nil {
		return nil, err
	}
	var changes []change
	if len(patch) > 0 {
		changes = append(changes, change{"PATCH", path, patch})
	}
	const external = "all_external_contributors"
	switch approval.Policy {
	case "first_time_contributors", "first_time_contributors_new_to_github":
		changes = append(changes, change{"PUT", approvalPath, object{"approval_policy": external}})
	case external:
	default:
		return nil, errors.New("unknown external workflow policy")
	}
	if len(rules) != 0 {
		name := "Software Factory main"
		if len(rules) == 1 && rules[0]["type"] == "required_status_checks" {
			name = "Software Factory quality"
		}
		changes = append(changes, change{"POST", path + "/rulesets", object{
			"name": name, "target": "branch", "enforcement": "active", "rules": rules,
			"conditions": object{"ref_name": object{"include": []string{"refs/heads/main"}, "exclude": []string{}}},
		}})
	}
	return changes, nil
}

func verifyCaller(cfg config.Config, o options, gh labelAPI) error {
	release, _ := cfg.Raw["new_repo_ci_release"].(string)
	pin := workflow.GeneratedPin(release)
	for repo := range cfg.CIRepositories {
		if strings.EqualFold(repo, o.setupRepo) {
			var err error
			pin, err = workflow.Pin(cfg, o.setupRepo)
			if err != nil {
				return err
			}
			break
		}
	}
	var caller workflow.Content
	if !readJSON(gh, &caller, "api", "repos/"+o.setupRepo+"/contents/"+workflow.Path+"?ref="+o.qualityRef) {
		return errors.New("cannot read the quality caller at the requested revision")
	}
	return workflow.Verify(caller, pin)
}

func publicSettings(gh labelAPI, path, repo string) (object, error) {
	var info struct {
		Name           string `json:"full_name"`
		Default        string `json:"default_branch"`
		Visibility     string
		Fork, Archived *bool
		Permissions    struct{ Admin bool }
		PRs            string                             `json:"pull_request_creation_policy"`
		Security       map[string]struct{ Status string } `json:"security_and_analysis"`
	}
	if !readJSON(gh, &info, "api", path) || !strings.EqualFold(info.Name, repo) || info.Default != mainBranch ||
		info.Visibility != "public" || !info.Permissions.Admin || info.Fork == nil || *info.Fork || info.Archived == nil || *info.Archived {
		return nil, errors.New("expected an active, public, non-fork organization repository with main and administrator access")
	}
	patch, security := object{}, object{}
	switch info.PRs {
	case "all":
		patch["pull_request_creation_policy"] = "collaborators_only"
	case "collaborators_only":
	default:
		return nil, errors.New("unknown pull request creation policy")
	}
	for _, feature := range []string{"secret_scanning", "secret_scanning_push_protection"} {
		switch info.Security[feature].Status {
		case "disabled":
			security[feature] = object{"status": "enabled"}
		case "enabled":
		default:
			return nil, fmt.Errorf("cannot verify %s", feature)
		}
	}
	if len(security) > 0 {
		patch["security_and_analysis"] = security
	}
	return patch, nil
}

// Add only missing requirements. Never edit existing rules, reviews or bypass actors.
func missingRules(gh labelAPI, path string, quality bool) ([]object, error) {
	var rules []struct {
		Type       string
		Parameters struct {
			Checks []struct {
				Context string
				App     int `json:"integration_id"`
			} `json:"required_status_checks"`
		}
	}
	if !readJSON(gh, &rules, "api", path+"/rules/branches/main") || rules == nil {
		return nil, errors.New("cannot read active rules for main")
	}
	have := map[string]bool{}
	for _, rule := range rules {
		have[rule.Type] = true
		for _, check := range rule.Parameters.Checks {
			if check.Context == qualityCheck && check.App == actionsApp {
				quality = false
			}
		}
	}
	var add []object
	for _, name := range []string{"deletion", "non_fast_forward"} {
		if !have[name] {
			add = append(add, object{"type": name})
		}
	}
	if !have["pull_request"] {
		add = append(add, object{"type": "pull_request", "parameters": object{
			"dismiss_stale_reviews_on_push": false, "require_code_owner_review": false,
			"require_last_push_approval": false, "required_approving_review_count": 0, "required_review_thread_resolution": false,
		}})
	}
	if quality {
		add = append(add, object{"type": "required_status_checks", "parameters": object{
			"strict_required_status_checks_policy": false,
			"required_status_checks":               []object{{"context": qualityCheck, "integration_id": actionsApp}},
		}})
	}
	return add, nil
}
