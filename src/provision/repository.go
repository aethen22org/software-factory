package provision

import (
	"errors"
	"maps"
	"regexp"
	"strings"

	"software-factory/config"
	"software-factory/runner"
)

var repositoryName = regexp.MustCompile("^[a-zA-Z0-9][a-zA-Z0-9-]*/[a-zA-Z0-9_][a-zA-Z0-9_.-]*$")

// Only exact repository names in the factory configuration can select package
// IDs. Never read a product checkout, issue body, or workflow for installers.
func selected(c config.Config, repo string) (config.Config, error) {
	repos, ok := c.Raw["repository_packages"].(map[string]any)
	if !ok && c.Raw["repository_packages"] != nil {
		return config.Config{}, errors.New("invalid repository_packages mapping")
	}
	var tools map[string]any
	for key, value := range repos {
		if !strings.EqualFold(key, repo) {
			continue
		}
		if tools != nil || !repositoryName.MatchString(repo) {
			return config.Config{}, errors.New("invalid or duplicate repository name")
		}
		tools, _ = value.(map[string]any)
		if len(tools) == 0 {
			return config.Config{}, errors.New("missing repository package list")
		}
	}
	if tools == nil {
		return config.Config{}, nil
	}
	c.Raw = maps.Clone(c.Raw)
	c.Raw["host_packages"] = maps.Clone(tools)
	return c, nil
}

func scopedCLI(c config.Config, repo string) (config.Config, error) {
	scoped, err := selected(c, repo)
	if err != nil {
		return c, err
	}
	if scoped.Raw == nil {
		return c, errors.New("no reviewed packages for this repository")
	}
	base, _ := c.Raw["host_packages"].(map[string]any)
	tools := scoped.Raw["host_packages"].(map[string]any)
	for name, sources := range base {
		if _, ok := tools[name]; ok {
			return c, errors.New("duplicate host and repository package")
		}
		tools[name] = sources
	}
	return scoped, nil
}

// ForRepository runs before a coding or review lock is claimed. Manual
// handoffs may verify prerequisites but only the installed tick can install.
func ForRepository(c config.Config, repo string) error {
	scoped, err := selected(c, repo)
	if err != nil || scoped.Raw == nil {
		return err
	}
	if !trusted() || !runner.ActiveJob(scoped, "factory-scan.sh") {
		return host(scoped).check(scoped, false)
	}
	return prepare(scoped, repo)
}
