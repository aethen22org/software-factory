package workflow

import (
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"go.yaml.in/yaml/v3"
)

func TestSharedWorkflowRunnerVisibility(t *testing.T) {
	dir := filepath.Join("..", "..", ".github", "workflows")
	if _, err := os.Stat(dir); os.IsNotExist(err) {
		t.Skip("no workflows in this source-only fixture")
	}
	raw, err := os.ReadFile(filepath.Join(dir, "shared-quality.yml"))
	if err != nil {
		t.Fatal(err)
	}
	var flow struct {
		On   map[string]any
		Jobs map[string]struct {
			If     string
			RunsOn string `yaml:"runs-on"`
			Steps  []struct{ With map[string]string }
		}
	}
	if err := yaml.Unmarshal(raw, &flow); err != nil {
		t.Fatal(err)
	}
	if len(flow.On) != 1 || flow.On["workflow_call"] == nil || len(flow.Jobs) != 6 {
		t.Fatal("expected the reusable six-job workflow")
	}
	// Decode the YAML aliases so a single job cannot silently opt out.
	for _, name := range []string{"lint-workflow", "coverage", "security", "controls", "sonar", "factory-quality"} {
		job := flow.Jobs[name]
		lane := "factory-ci"
		if name == "sonar" {
			lane = "factory-sonar"
		}
		want := fmt.Sprintf(`${{ fromJSON(github.event.repository.private == true && '["self-hosted","linux","x64","%s"]' || '["ubuntu-24.04"]') }}`, lane)
		if job.RunsOn != want {
			t.Errorf("%s must default to a GitHub-hosted runner", name)
		}
		if (name == "lint-workflow" || name == "factory-quality") && !strings.Contains(job.If, prGuard) {
			t.Errorf("%s must reject forks", name)
		}
		if name != "factory-quality" && (len(job.Steps) < 2 || !strings.Contains(job.Steps[1].With["ref"], ".workflow_sha")) {
			t.Errorf("%s must use the pinned workflow tools", name)
		}
	}
}
