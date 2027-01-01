package workflow

import (
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"testing"

	"go.yaml.in/yaml/v3"
)

// Execute the controls step only inside the Linux quality image. No cloud
// provider is needed for either module, even with an S3 backend declaration.
func TestProductControls(t *testing.T) {
	if _, err := os.Stat("/opt/factory/bin/factory"); runtime.GOOS != "linux" || err != nil {
		t.Skip("requires disposable Linux quality image")
	}
	raw, err := os.ReadFile("../../.github/workflows/shared-quality.yml")
	if err != nil {
		t.Fatal(err)
	}
	var workflow struct {
		Jobs map[string]struct{ Steps []struct{ Run string } }
	}
	if err = yaml.Unmarshal(raw, &workflow); err != nil {
		t.Fatal(err)
	}
	steps := workflow.Jobs["controls"].Steps
	if len(steps) != 3 {
		t.Fatal("expected source, tools and controls")
	}
	root := t.TempDir()
	write := func(name, content string) {
		t.Helper()
		file := filepath.Join(root, name)
		if err := os.MkdirAll(filepath.Dir(file), 0700); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(file, []byte(content), 0600); err != nil {
			t.Fatal(err)
		}
	}
	write("src/main.tf", "terraform {\n  backend \"s3\" {}\n}\n")
	write("locked module/main.tf", "terraform {}\n")
	write("locked module/.terraform.lock.hcl", "")
	write("tests/guard-test.sh", "test -z \"$GH_TOKEN\" && echo guard-ok\n")
	t.Chdir(root)
	if err = exec.Command("git", "init", "-q").Run(); err != nil {
		t.Fatal(err)
	}
	if err = exec.Command("git", "add", ".").Run(); err != nil {
		t.Fatal(err)
	}
	run := func() (string, error) {
		cmd := exec.Command("bash", "-eo", "pipefail")
		cmd.Stdin = strings.NewReader(steps[2].Run)
		cmd.Env = []string{"PATH=" + os.Getenv("PATH"), "HOME=" + root, "FACTORY_ROOT=/opt/factory", "GH_TOKEN=test-only"}
		data, err := cmd.CombinedOutput()
		return string(data), err
	}
	if output, err := run(); err != nil || strings.Count(output, "guard-ok") != 1 || strings.Count(output, "configuration is valid") != 2 {
		t.Fatalf("%v: %s", err, output)
	}
	write("tests/guard-test.sh", "exit 1\n")
	if _, err := run(); err == nil {
		t.Fatal("failed product guard passed")
	}
	write("tests/guard-test.sh", "exit 0\n")
	write("src/main.tf", "invalid Terraform syntax\n")
	if _, err := run(); err == nil {
		t.Fatal("invalid unlocked project passed")
	}
}
