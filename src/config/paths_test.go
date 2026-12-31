package config

import (
	"os"
	"path/filepath"
	"testing"
)

func TestWorkerContextProbesCwdBinAndRoot(t *testing.T) {
	for _, key := range []string{"FACTORY_STAGE_WORKER", "GITHUB_ACTIONS", "FACTORY_DAILY", "FACTORY_ORCHESTRATOR"} {
		t.Setenv(key, "")
	}
	root := t.TempDir()
	runs := filepath.Join(root, "runs")
	worktree := filepath.Join(runs, "wt-key")
	bin := filepath.Join(worktree, "bin")
	if err := os.MkdirAll(bin, 0700); err != nil {
		t.Fatal(err)
	}
	// Exercise the segment check outside the configured runs tree, even on Windows.
	mixed := filepath.Join(root, "other", "Runs", "WT-KEY")

	for _, tc := range []struct {
		name, cwd, bin, root, marker string
		want                         bool
	}{
		{name: "worktree cwd", cwd: worktree, want: true},
		{name: "runs directory as cwd", cwd: runs, want: true},
		{name: "worktree bin", cwd: root, bin: bin, want: true},
		{name: "worktree root", cwd: root, root: worktree, want: true},
		{name: "mixed case segment", cwd: root, root: mixed, want: true},
		{name: "outside runs", cwd: root, want: false},
		{name: "worker marker", cwd: root, marker: "FACTORY_STAGE_WORKER", want: true},
		{name: "CI marker", cwd: root, marker: "GITHUB_ACTIONS", want: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Chdir(tc.cwd)
			if tc.marker != "" {
				t.Setenv(tc.marker, "1")
			}
			cfg := Config{Runs: runs, Bin: tc.bin, Root: tc.root}
			if got := WorkerContext(cfg); got != tc.want {
				t.Fatalf("WorkerContext() = %t, want %t", got, tc.want)
			}
		})
	}
}
