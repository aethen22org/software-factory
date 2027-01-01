package gate

import (
	"bytes"
	"errors"
	"runtime"
	"slices"
	"strings"
	"testing"

	"software-factory/version"
)

func TestDockerInvocation(t *testing.T) {
	cfg := loadFactory(t)
	tools := []string{"trivy", "sonar"}
	if useDocker(cfg, tools, "") != (runtime.GOOS == "windows") || useDocker(cfg, tools, runnerOnly) || useDocker(cfg, nil, "") {
		t.Fatal("wrong gate mode")
	}
	if got, err := selected(cfg, []string{"yaml"}, runnerOnly); err != nil || !slices.Contains(got, "trivy") || slices.Contains(got, "sonar") {
		t.Fatal(got, err)
	}
	args, err := dockerArgs("C:/tmp/local clone", "head")
	if err != nil {
		t.Fatal(err)
	}
	for _, expected := range []string{"--rm", "--pull=never", "--cap-drop=ALL", "--security-opt=no-new-privileges", "type=bind,src=C:/tmp/local clone,dst=/input,readonly", runnerImage} {
		if !slices.Contains(args, expected) {
			t.Fatal(expected, args)
		}
	}
	for _, bad := range []string{"--env", "--privileged", "--volume", "docker.sock", "GH_TOKEN"} {
		if strings.Contains(strings.Join(args, " "), bad) {
			t.Fatal(bad)
		}
	}
	var r report
	if r.runDocker(cfg, "bad,bind", tools) == nil {
		t.Fatal("accepted mount options")
	}
	t.Setenv("PATH", "")
	if r.runDocker(cfg, t.TempDir(), tools) == nil {
		t.Fatal("missing Docker")
	}
}

func TestRunnerEvidence(t *testing.T) {
	cfg := loadFactory(t)
	saved := version.Source
	t.Cleanup(func() { version.Source = saved })
	version.Source = strings.Repeat("c", 64)
	expected := report{Head: "abc", Key: "owner/infra#1", Attempt: 23, Languages: []string{"go"}, Coverage: object{}}
	runner := report{Head: "abc", Partial: true, Languages: expected.Languages, Tools: []object{{"tool": "semgrep", "status": "pass", "findings": 0}}, Coverage: object{"go": 91.0}}
	encode := func() []byte {
		var buf bytes.Buffer
		if err := runner.writeRunnerEvidence(cfg, &buf); err != nil {
			t.Fatal(err)
		}
		return buf.Bytes()
	}
	tools := []string{"sonar", "semgrep"}
	data := encode()
	if err := expected.acceptEvidence(cfg, tools, data); err != nil || len(expected.Tools) != 1 || expected.Coverage["go"] != 91.0 || expected.Partial || expected.Key != "owner/infra#1" || expected.Attempt != 23 {
		t.Fatal(expected, err)
	}
	if expected.acceptEvidence(cfg, tools, nil) == nil || expected.acceptEvidence(cfg, append(tools, "trivy"), data) == nil {
		t.Fatal("incomplete evidence")
	}
	runner.Partial = false
	if expected.acceptEvidence(cfg, tools, encode()) == nil {
		t.Fatal("wrong output kind")
	}
	runner.Partial = true
	runner.Head = "other"
	if expected.acceptEvidence(cfg, tools, encode()) == nil {
		t.Fatal("changed checkout")
	}
	runner.Head = "abc"
	runner.Coverage = nil
	if expected.acceptEvidence(cfg, tools, encode()) == nil {
		t.Fatal("ignored missing Go tests")
	}
	runner.Blockers = []string{"scanner failed"}
	if !errors.Is(expected.acceptEvidence(cfg, tools, encode()), ErrBlocked) || len(expected.Blockers) != 1 {
		t.Fatal("lost blocker")
	}
	version.Source = "stale"
	if expected.acceptEvidence(cfg, tools, data) == nil {
		t.Fatal("stale image")
	}
	obj(cfg.Raw["quality"])["coverage_min"] = 95
	version.Source = strings.Repeat("c", 64)
	if expected.acceptEvidence(cfg, tools, data) == nil {
		t.Fatal("stale policy")
	}
}

func TestDeliveryRepository(t *testing.T) {
	cfg := loadFactory(t)
	cfg.Raw["owners"] = object{"org": "owner", "personal": "user"}
	if !watchedTarget(cfg, "Owner/target") || !watchedTarget(cfg, "user/tools") {
		t.Fatal("missing watched owner")
	}
	for _, bad := range []string{"outsider/target", "owner/some/other", "owner/tools#4", "owner/x?q", "owner/.."} {
		if Run(cfg, []string{"--repo-path", ".", "--pr-repo", bad}) == nil {
			t.Fatal(bad)
		}
	}
}
