package gate

import (
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	"software-factory/config"
	"software-factory/policy"
)

func evidenceFor(t *testing.T, tool string) *evidence {
	t.Helper()
	root := t.TempDir()
	files := []string{"test.py", "main.tf", "go.mod", "hello.go", "run.sh", "service.yaml", "requirements.txt"}
	for _, f := range files {
		data := "hello\nworld\n"
		if f == "requirements.txt" {
			data = "Some_package==1.2\n"
		}
		if err := os.WriteFile(filepath.Join(root, f), []byte(data), 0600); err != nil {
			t.Fatal(err)
		}
	}
	return &evidence{root: root, files: files, tool: tool, seen: map[string]bool{}, langs: map[string]bool{}, exceptions: map[policy.Identity]string{}}
}
func TestScannerAdapters(t *testing.T) {
	for _, test := range []struct{ name, language, rule, file, log, out string }{
		{"semgrep", "shell", "shell-rule", "run.sh", "", `{"errors":[],"paths":{"scanned":["run.sh","service.yaml"]},"results":[{"check_id":"shell-rule","path":"run.sh","start":{"line":1},"end":{"line":2},"extra":{"message":"test"}}]}`},
		{"bandit", "python", "X", "test.py", "", `{"errors":[],"metrics":{"./test.py":{}},"results":[{"test_id":"X","filename":"./test.py","issue_text":"unsafe","line_range":[1],"line_number":1}]}`},
		{"tflint", "terraform", "bad", "main.tf", "", `{"errors":[],"issues":[{"rule":{"name":"bad"},"range":{"filename":"main.tf","start":{"line":1}},"message":"res: error"}]}`},
		{"golangci", "go", "gosec/G302", "hello.go", "", `{"Issues":[{"FromLinter":"gosec","Text":"G302: wrong","Pos":{"Filename":"hello.go","Line":5}}]}`},
		{"govulncheck", "go", "GO-1", "go.mod", "", `{"config":{"scanner_name":"govulncheck"}}{"finding":{"osv":"GO-1","trace":[]}}`},
		{"pip-audit", "python", "A", "requirements.txt", "", `{"dependencies":[{"name":"some-package","version":"1.2","vulns":[{"id":"A"}]}]}`},
		{"osv", "python", "B", "requirements.txt", "Scanned requirements.txt file and found 1 package", `{"results":[{"source":{"path":"requirements.txt","type":"lockfile"},"packages":[{"package":{"name":"some.package","ecosystem":"PyPI","version":"1.2"},"vulnerabilities":[{"id":"B"}]}]}]}`},
		{"trivy", "yaml", "FACTORY-YAML-001", "service.yaml", "", `{"SchemaVersion":2,"ArtifactName":"app","Results":[{"Target":"service.yaml","Type":"yaml","Misconfigurations":[{"ID":"good","Status":"PASS"},{"ID":"FACTORY-YAML-001","Status":"FAIL"}]}]}`},
	} {
		t.Run(test.name, func(t *testing.T) {
			e := evidenceFor(t, test.name)
			cmd := command{args: []string{"config"}}
			if test.name == "govulncheck" || test.name == "osv" || test.name == "pip-audit" {
				cmd.manifest = test.file
			}
			if err := e.parse(cmd, []byte(test.out), test.log); err != nil {
				t.Fatal(err)
			}
			e.finish()
			if !e.langs[test.language] || len(e.findings) != 1 || e.findings[0]["rule"] != test.rule || e.findings[0]["path"] != test.file {
				t.Fatalf("%v %v", e.langs, e.findings)
			}
			if test.name != "bandit" && test.name != "semgrep" {
				return
			}
			id := policy.Identity{Tool: test.name, Rule: test.rule, Path: test.file, Hash: str(e.findings[0]["hash"])}
			e.exceptions[id] = "approved"
			e.findings = nil
			if err := e.parse(cmd, []byte(test.out), test.log); err != nil || e.findings[0]["exception"] != "approved" {
				t.Fatal(e.findings, err)
			}
			if err := e.parse(cmd, []byte(test.out), test.log); err != nil {
				t.Fatal(err)
			}
			e.finish()
			for _, f := range e.findings {
				if f["exception"] != nil {
					t.Fatal("ambiguous waiver")
				}
			}
		})
	}
}
func TestMalformedEvidence(t *testing.T) {
	cases := map[string][]string{
		"govulncheck": {`{}`, `{"error":"db"}`},
		"tflint":      {`{"errors":[{}]}`},
		"golangci":    {`{"Report":{"Error":"x"}}`, `{"Issues":42}`},
		"bandit":      {`{"errors":[],"results":[null]}`, `{"errors":[],"results":[{"line_number":1,"line_range":[2]}]}`, `{"errors":[{}]}`},
		"semgrep":     {`{"errors":[],"results":[]}`, `{"errors":[],"results":[{"start":{"line":1},"end":{"line":5},"path":"test.py","extra":{"message":"msg"}}]}`},
		"trivy":       {`{}`, `{"SchemaVersion":2,"ArtifactName":"a","Results":[]}`, `{"SchemaVersion":2,"ArtifactName":"a","Results":[{"Misconfigurations":[{"ID":"ignored","Status":"SKIP"}]}]}`, `{"SchemaVersion":2,"ArtifactName":"a","Results":[{"ExperimentalModifiedFindings":[{}]}]}`},
		"pip-audit":   {`{"dependencies":[]}`, `{"dependencies":[{"skip_reason":"bad"}]}`},
		"osv":         {`{"results":[]}`},
		"unknown":     {`{}`},
	}
	for name, set := range cases {
		e := evidenceFor(t, name)
		for _, text := range append(set, "no json") {
			if e.parse(command{manifest: "requirements.txt", args: []string{"config"}}, []byte(text), "") == nil {
				t.Fatal(name, text)
			}
		}
	}
}
func TestTrivyPlanAndModules(t *testing.T) {
	e := evidenceFor(t, "trivy")
	args := strings.Join(trivyCommands(loadFactory(t), []string{"dockerfile"})[0].args, " ")
	if !strings.Contains(args, "--file-patterns dockerfile:(?i)(^|/)dockerfile$") {
		t.Fatal(args)
	}
	data := []byte(`{"SchemaVersion":2,"ArtifactName":"plan.json","Results":[{"Target":".","Type":"terraformplan","Misconfigurations":[{"ID":"x","Status":"FAIL"}]}]}`)
	if err := e.parse(command{args: []string{"config"}, manifest: "plan.json"}, data, ""); err != nil {
		t.Fatal(err)
	}
	if e.findings[0]["path"] != "plan.json" || e.seen["main.tf"] {
		t.Fatal(e.findings)
	}
	if err := e.parse(command{args: []string{"fs"}}, []byte(`{"SchemaVersion":2,"ArtifactName":"app"}`), ""); err != nil {
		t.Fatal(err)
	}
	e.trivySource(object{"Misconfigurations": []any{object{}}, "Type": "terraform"}, ".", "")
	if !e.seen["main.tf"] {
		t.Fatal()
	}
	e.files = append(e.files, "module/package.json", "other/build.gradle.kts")
	e.seen["package-lock.json"] = true
	e.seen["other/gradle/verification-metadata.xml"] = true
	e.langs["javascript"] = true
	e.langs["kotlin"] = true
	e.checkModules()
	if e.langs["javascript"] || !e.langs["kotlin"] {
		t.Fatal(e.langs)
	}
}
func TestPolicyAndCommands(t *testing.T) {
	e := evidenceFor(t, "semgrep")
	c := loadFactory(t)
	if err := checkTree(os.DirFS(e.root), e.files); err != nil {
		t.Fatal(err)
	}
	for _, f := range []string{"test/.bandit", ".tflint.d/config", "missing.tf"} {
		if checkTree(os.DirFS(e.root), []string{f}) == nil {
			t.Fatal(f)
		}
	}
	e.files = append(e.files, "internal/plan.json", "module/package-lock.json", "pyproject.toml")
	for _, name := range []string{"tflint", "trivy", "pip-audit", "bandit", "osv", "govulncheck", "golangci"} {
		list, err := commands(c, name, e.root, e.files)
		if err != nil || len(list) == 0 {
			t.Fatal(name, err)
		}
		for _, cmd := range list {
			if cmd.name == "" || len(cmd.args) == 0 {
				t.Fatal(cmd)
			}
		}
	}
	if _, err := commands(c, "bad", e.root, nil); err == nil {
		t.Fatal()
	}
	if _, _, _, err := (command{name: "unknown"}).execute(c, e.root); err == nil {
		t.Fatal()
	}
	if _, err := commands(config.Config{}, "tflint", e.root, e.files); err == nil {
		t.Fatal()
	}
	if _, err := semgrepArgs(c, nil); err == nil && os.Getenv("FACTORY_SEMGREP_RULES") == "" {
		t.Fatal()
	}
	dir := t.TempDir()
	for _, lang := range strings.Fields("python go javascript typescript kotlin bash dockerfile yaml") {
		if err := os.MkdirAll(filepath.Join(dir, lang, "security"), 0700); err != nil {
			t.Fatal(err)
		}
	}
	if args, err := semgrepFlags(c, dir, []string{"tests/demo.go"}); err != nil || args[len(args)-1] != "tests/demo.go" {
		t.Fatal(args, err)
	}

}

func TestUnavailableDatabaseBlocks(t *testing.T) {
	if _, err := exec.LookPath("govulncheck"); err != nil {
		t.Skip("requires runner tools")
	}
	c := loadFactory(t)
	cmd := command{"govulncheck", "", "go.mod", []string{"-json", "-scan=module", "-db=http://127.0.0.1:1"}}
	_, _, _, err := cmd.execute(c, filepath.Join(c.Root, "tests", "fixtures", "go_module"))
	if err == nil || !strings.Contains(err.Error(), "unavailable") {
		t.Fatalf("expected a blocked audit for an unavailable database: %v", err)
	}
}
