package analysis

import (
	"os"
	"path/filepath"
	"strings"
	"testing"

	"software-factory/config"
)

func testConfig(t *testing.T) config.Config {
	t.Helper()
	cfg, err := config.Load(filepath.Join("..", "..", "bin", "factory"))
	if err != nil {
		t.Fatal(err)
	}
	return cfg
}

func fixture(t *testing.T, files map[string]string) (string, string) {
	t.Helper()
	root := t.TempDir()
	for name, body := range files {
		if err := createReport(root, name, []byte(body)); err != nil {
			t.Fatal(err)
		}
	}
	for _, args := range [][]string{{"init", "-q"}, {"add", "."}, {"-c", "user.name=CI", "-c", "user.email=ci@example.invalid", "-c", "commit.gpgsign=false", "commit", "-qm", "fixture"}} {
		if _, err := Git(root, args...); err != nil {
			t.Fatal(args, err)
		}
	}
	head, err := Git(root, "rev-parse", "HEAD")
	if err != nil {
		t.Fatal(err)
	}
	return root, head
}

func sample() map[string]string {
	return map[string]string{
		"src/go.mod":        "module example.org/fixture\n\ngo 1.24\n",
		"src/value.go":      "package fixture\n\nfunc Value() int { return 1 }\n",
		"src/value_test.go": "package fixture\n\nimport \"testing\"\n\nfunc TestValue(t *testing.T) { if Value()!=1 { t.Fatal() } }\n",
		"settings.yml":      "value: 1\n",
	}
}

// Explicit opt-in runs only inside this project's disposable runner, never on a developer server.
func TestDisposableSonar(t *testing.T) {
	if os.Getenv("FACTORY_TEST_SONAR") != "1" || os.Getenv("GITHUB_ACTIONS") != "true" || os.Getenv("SONAR_BOOTSTRAP_PASSWORD") == "" {
		t.Skip("requires disposable Sonar service")
	}
	cfg := testConfig(t)
	files := sample()
	files["scripts/tiny.py"] = "def increment(value):\n    return value + 1\n"
	files["tests/test_tiny.py"] = "import unittest\nfrom scripts.tiny import increment\nclass Checks(unittest.TestCase):\n    def test_value(self):\n        self.assertEqual(increment(1), 2)\n"
	root, head := fixture(t, files)
	folder := t.TempDir()
	coverage := filepath.Join(folder, "artifacts")
	t.Chdir(root)
	t.Setenv("FACTORY_EXPECTED_HEAD", head)
	t.Setenv("FACTORY_COVERAGE_DIR", coverage)
	t.Setenv("FACTORY_SONAR_REPORT", filepath.Join(folder, "sonar.json"))
	t.Setenv("SONAR_TOKEN", "")
	if err := Build(cfg, []string{coverage}); err != nil {
		t.Fatal(err)
	}
	if err := Sonar(cfg, nil); err != nil {
		t.Fatal(err)
	}
	data, err := readReport(folder, "sonar.json")
	if err != nil || !strings.Contains(string(data), head) {
		t.Fatal(err, string(data))
	}
}
