package scan

import (
	"encoding/json"
	"maps"
	"strings"

	"software-factory/config"
	"software-factory/workflow"
)

// New repositories bootstrap from the reviewed template before it exists on
// main. Future work can recognize that exact caller on main. Never derive a
// trusted digest from a worker, a PR, or an issue.
func (i *issue) templatePin() string {
	release := str(i.cfg.Raw["new_repo_ci_release"])
	pin := workflow.GeneratedPin(release)
	if pin == "" {
		return ""
	}
	if i.target != "" && i.target != i.repo {
		return pin
	}
	var main workflow.Content
	raw, err := i.gh("api", "repos/"+i.deliveryRepo()+"/contents/"+workflow.Path+"?ref=main")
	if err != nil || json.Unmarshal(raw, &main) != nil || workflow.Verify(main, pin) != nil {
		return ""
	}
	return pin
}

func (i *issue) enrolled() bool {
	for name := range i.cfg.CIRepositories {
		if strings.EqualFold(name, i.deliveryRepo()) {
			return true
		}
	}
	if i.ciPin == nil {
		pin := i.templatePin()
		i.ciPin = &pin
	}
	return *i.ciPin != ""
}

func (i *issue) deliveryConfig() config.Config {
	cfg := i.cfg
	if i.enrolled() && i.ciPin != nil {
		cfg.CIRepositories = maps.Clone(cfg.CIRepositories)
		if cfg.CIRepositories == nil {
			cfg.CIRepositories = map[string]string{}
		}
		cfg.CIRepositories[i.deliveryRepo()] = *i.ciPin
	}
	return cfg
}
