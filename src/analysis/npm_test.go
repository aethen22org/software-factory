package analysis

import (
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
)

func fakeNPM() {
	if os.Getenv("GH_TOKEN") != "" || os.Getenv("GITHUB_TOKEN") != "" {
		os.Exit(1)
	}
	switch strings.Join(os.Args[1:], " ") {
	case "ci --ignore-scripts --no-audit --no-fund", "exec --offline -- playwright install chromium --only-shell":
	case "run coverage:browser":
		data := []byte("SF:script.mjs\nLF:10\nLH:8\nend_of_record\n")
		if createReport(".", "coverage/lcov.info", data) != nil {
			os.Exit(1)
		}
	default:
		os.Exit(1)
	}
}

func TestNPMBuild(t *testing.T) {
	exe, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	bin := t.TempDir()
	name := "npm"
	if runtime.GOOS == "windows" {
		name += ".exe"
	}
	if err = os.Link(exe, filepath.Join(bin, name)); err != nil {
		t.Fatal(err)
	}
	t.Setenv("PATH", bin+string(os.PathListSeparator)+os.Getenv("PATH"))
	t.Setenv("GH_TOKEN", "test-only")
	t.Setenv("GITHUB_TOKEN", "test-only")
	t.Setenv("FACTORY_BUILD_NPM", "true")
	root, head := fixture(t, map[string]string{
		"client/package.json":      `{"scripts":{"coverage:browser":"test","coverage":"unit"},"devDependencies":{"playwright":"1.0"}}`,
		"client/package-lock.json": "{}",
		"client/script.mjs":        "export const test = true",
	})
	files, err := tracked(root)
	if err != nil {
		t.Fatal(err)
	}
	out := filepath.Join(t.TempDir(), "artifacts")
	if err = build(root, out, head, files, 80); err != nil {
		t.Fatal(err)
	}
	t.Setenv("FACTORY_COVERAGE_DIR", out)
	t.Setenv("FACTORY_NATIVE_REPORTS", filepath.Join(out, "native"))
	if _, err = ciReports(root, t.TempDir(), head, files, 80); err != nil {
		t.Fatal(err)
	}
	if _, err = ciReports(root, t.TempDir(), head, files, 81); err == nil {
		t.Fatal("accepted insufficient report")
	}
	if buildNPM(root, out, head, files) == nil {
		t.Fatal("restamped a pre-existing report")
	}
	if buildNPM(root, out, head, []string{"client/script.mjs", "client/package.json"}) == nil {
		t.Fatal("accepted unlocked module")
	}
}

func TestNPMCommands(t *testing.T) {
	for _, raw := range []string{"{}", "{", `{"scripts":{"deploy":"deploy"}}`} {
		if _, err := npmCommands([]byte(raw)); err == nil {
			t.Fatal(raw)
		}
	}
	commands, err := npmCommands([]byte(`{"scripts":{"test:coverage":"unit"}}`))
	if err != nil || len(commands) != 2 || commands[1][1] != "test:coverage" {
		t.Fatal(commands, err)
	}
	if sourceLanguage("tests/ui.mjs") != "" || sourceLanguage("scripts/guard.mjs") != "javascript" {
		t.Fatal("incorrect JS test boundary")
	}
}
