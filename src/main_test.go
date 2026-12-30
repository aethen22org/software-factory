package main

import (
	"os"
	"path/filepath"
	"software-factory/config"
	"testing"
)

func TestDispatch(t *testing.T) {
	for _, key := range []string{"FACTORY_REPO", "FACTORY_CONFIG", "HERMES_HOME"} {
		t.Setenv(key, "")
	}
	root, _ := filepath.Abs("..")
	exe := filepath.Join(root, "bin", "factory")
	for _, args := range [][]string{nil, {"--help"}, {"--version"}, {"version"}, {"quality-workflow", "--pin", "1234567890123456789012345678901234567890"}} {
		if err := run(exe, args); err != nil {
			t.Fatal(args, err)
		}
	}
	for _, args := range [][]string{{"unknown"}, {"version", "bad"}, {"version", "--check"}, {"daily-review-job"}, {"quality-gate", "--config", filepath.Join(root, "missing")}} {
		if run(exe, args) == nil {
			t.Fatal(args)
		}
	}
	if err := gateConfig([]string{"--config=one"}); err != nil || os.Getenv("FACTORY_CONFIG") != "one" {
		t.Fatal(err)
	}
	if err := gateConfig([]string{"--only", "security"}); err != nil {
		t.Fatal(err)
	}
	if run(exe, []string{"version", "--check"}) == nil {
		t.Fatal()
	}
}
func TestPassesLoadedConfiguration(t *testing.T) {
	t.Setenv("FACTORY_REPO", "")
	t.Setenv("FACTORY_CONFIG", "")
	commands["test"] = func(c config.Config, args []string) error {
		if c.Raw["owners"] == nil || c.State == "" || args[0] != "check" {
			t.Fatal("command did not receive configuration")
		}
		return nil
	}
	t.Cleanup(func() { delete(commands, "test") })
	if err := run(filepath.Join("..", "bin", "factory"), []string{"test", "check"}); err != nil {
		t.Fatal(err)
	}
}
