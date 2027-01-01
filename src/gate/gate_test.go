package gate

import (
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"software-factory/analysis"
	"software-factory/config"
	"software-factory/policy"
)

func loadFactory(t *testing.T) config.Config {
	t.Helper()
	for _, key := range []string{"FACTORY_REPO", "FACTORY_CONFIG", "FACTORY_STATE", "FACTORY_RUNS"} {
		t.Setenv(key, "")
	}
	root, _ := filepath.Abs("../..")
	cfg, err := config.Load(filepath.Join(root, "bin", "factory"))
	if err != nil {
		t.Fatal(err)
	}
	cfg.Runs = t.TempDir()
	return cfg
}
func TestReporting(t *testing.T) {
	c := loadFactory(t)
	e := evidenceFor(t, "bandit")
	e.langs["python"] = true
	r := &report{Languages: []string{"python"}, Coverage: object{"python": 90}, Head: strings.Repeat("a", 40)}
	r.record(c, *e, 0, nil)
	if err := r.summarize(); err != nil || !strings.Contains(r.receipt(), "Tools: bandit=local(0)") {
		t.Fatal(r.receipt(), err)
	}
	e.findings = []object{{"exception": "x"}, {"exception": "x"}}
	r.record(c, *e, 1, nil)
	if err := r.summarize(); err != nil || len(r.Exceptions) != 1 {
		t.Fatal(err)
	}
	e.findings = []object{{"exception": nil}}
	r.record(c, *e, 1, nil)
	if !errors.Is(r.summarize(), ErrFailed) || r.Issues != 1 {
		t.Fatal(r)
	}
	e.langs = nil
	r.record(c, *e, 0, nil)
	r.record(c, *e, 2, errScan)
	r.Tools = append(r.Tools, object{"mode": "ci", "tool": "sonar"})
	if !errors.Is(r.summarize(), ErrBlocked) || !strings.Contains(r.receipt(), "bandit=blocked,sonar=ci") {
		t.Fatal(r)
	}
	if joined(nil) != "none" {
		t.Fatal()
	}
	if _, err := selected(c, r.Languages, "no"); err == nil {
		t.Fatal()
	}
	if list, err := selected(c, r.Languages, "security"); err != nil || len(list) != 4 {
		t.Fatal(list, err)
	}
	if list, err := selected(c, r.Languages, "bandit,bandit"); err != nil || len(list) != 1 {
		t.Fatal(list, err)
	}
	if _, err := policy.Fields("Tools: none", "Tools"); err != nil {
		t.Fatal(err)
	}
}
func TestGateOnSnapshot(t *testing.T) {
	c := loadFactory(t)
	repo := t.TempDir()
	t.Setenv("GIT_ALLOW_PROTOCOL", "file")
	git := func(args ...string) string {
		out, err := analysis.Git(repo, args...)
		if err != nil {
			t.Fatal(args, err)
		}
		return out
	}
	git("init", "--quiet")
	git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "--quiet", "-m", "fixture")
	head := git("rev-parse", "HEAD")
	out := filepath.Join(t.TempDir(), "gate.json")
	args := []string{"--repo-path", repo, "--head", head, "--json-out", out}
	if err := Run(c, args); err != nil {
		t.Fatal(err)
	}
	data, err := os.ReadFile(filepath.Clean(out))
	var r report
	if err != nil || json.Unmarshal(data, &r) != nil || r.Head != head || r.Status != "ok" {
		t.Fatal(err, string(data))
	}
	if !errors.Is(Run(c, append(args, "--only", "unknown")), ErrBlocked) {
		t.Fatal("wrong subset")
	}
	if !errors.Is(Run(c, []string{"--repo-path", repo, "--key", "org/test#3", "--head", "bad"}), ErrBlocked) {
		t.Fatal("wrong head")
	}
	if _, err = os.Stat(filepath.Join(c.Runs, "org-test-3-quality-1.json")); err != nil {
		t.Fatal(err)
	}
	for _, a := range [][]string{nil, {"--repo-path", repo, "--attempt", "0"}, {"--unknown"}} {
		if Run(c, a) == nil {
			t.Fatal(a)
		}
	}
	if err = config.WriteFile(filepath.Join(repo, "sample.go"), []byte("package sample")); err != nil {
		t.Fatal(err)
	}
	if err = config.WriteFile(filepath.Join(repo, "go.mod"), []byte("module example\n\ngo 1.26\n")); err != nil {
		t.Fatal(err)
	}
	git("add", "--all")
	git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--quiet", "-m", "Go fixture")
	// Deliberately unavailable rules must yield a blocker, never a successful report.
	t.Setenv("FACTORY_SEMGREP_RULES", "")
	if !errors.Is(Run(c, []string{"--repo-path", repo, "--only", "semgrep", "--json-out", out}), ErrBlocked) {
		t.Fatal()
	}
}
func TestTransfer(t *testing.T) {
	root, dst := t.TempDir(), t.TempDir()
	if err := config.WriteFile(filepath.Join(root, "coverage.out"), []byte("result")); err != nil {
		t.Fatal(err)
	}
	for _, bad := range []string{"../outside", "tracked", "a,b", "missing"} {
		if copyReports(root, dst, []string{bad}, []string{"tracked"}) == nil {
			t.Fatal(bad)
		}
	}
	if err := copyReports(root, root, []string{"coverage.out"}, nil); err != nil {
		t.Fatal(err)
	}
	if err := copyReports(root, dst, []string{"coverage.out"}, nil); err != nil {
		t.Fatal(err)
	}
	if copyReports(root, dst, []string{"coverage.out"}, nil) == nil {
		t.Fatal("overwrote previous report")
	}
	c := loadFactory(t)
	if err := config.WriteFile(filepath.Join(root, "docs", "QUALITY-GATES.md"), []byte("```factory-exceptions\n[]\n```")); err != nil {
		t.Fatal(err)
	}
	if _, err := registry(c, root, []string{"docs/QUALITY-GATES.md"}); err != nil {
		t.Fatal(err)
	}
	r := report{Coverage: object{}, Paths: map[string][]string{}, Languages: []string{"yaml"}}
	if err := r.coverage(c, root, root, dst, nil); err != nil || r.Coverage["yaml"] != "exempt" {
		t.Fatal(err)
	}
	r.Languages = []string{"javascript"}
	if r.coverage(c, root, root, dst, nil) == nil {
		t.Fatal("missing imported coverage accepted")
	}
}
