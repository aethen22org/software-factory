package config

import (
	"os"
	"path/filepath"
	"runtime"
	"strings"
)

// Canonical normalizes path spelling for comparisons. It does not resolve
// links, which callers check separately before accessing owned resources.
func Canonical(path string) string {
	path = filepath.Clean(path)
	if runtime.GOOS == "windows" {
		return strings.ToLower(path)
	}
	return path
}

// Within includes the root itself.
func Within(root, path string) bool {
	if root == "" || path == "" {
		return false
	}
	rel, err := filepath.Rel(Canonical(root), Canonical(path))
	return err == nil && filepath.IsLocal(rel)
}

// WorkerContext disallows runtime changes and cleanup from CI and worker
// checkouts even when they inherit a daily or orchestrator environment.
func WorkerContext(cfg Config) bool {
	if os.Getenv("FACTORY_STAGE_WORKER") != "" || os.Getenv("GITHUB_ACTIONS") != "" {
		return true
	}
	cwd, err := os.Getwd()
	if err != nil {
		return true
	}
	for _, probe := range []string{cwd, cfg.Bin, cfg.Root} {
		if Within(cfg.Runs, probe) || strings.Contains(strings.ToLower(filepath.ToSlash(probe)), "/runs/wt-") {
			return true
		}
	}
	return false
}
