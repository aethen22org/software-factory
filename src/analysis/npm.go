package analysis

import (
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"os"
	"os/exec"
	"path"
	"path/filepath"
	"slices"

	"software-factory/spawn"
)

// Only the isolated coverage job opts in. Native artifacts from custom builds
// keep their own provenance and are never restamped by the factory.
func buildNPM(root, output, head string, files []string) error {
	owners := modules(files, "javascript")
	for _, dir := range slices.Compact(slices.Sorted(maps.Values(owners))) {
		if !slices.Contains(files, path.Join(dir, "package-lock.json")) {
			return fmt.Errorf("missing npm lockfile in %s, supply native-coverage", dir)
		}
		if err := npmModule(root, output, dir, head, owners); err != nil {
			return fmt.Errorf("npm coverage in %s: %w", dir, err)
		}
	}
	return nil
}

func npmModule(root, output, dir, head string, owners map[string]string) error {
	base := filepath.Join(root, dir)
	report := path.Join(dir, "coverage/lcov.info")
	for _, file := range []string{report, report + ".factory"} {
		if _, err := os.Lstat(filepath.Join(root, file)); !errors.Is(err, os.ErrNotExist) {
			return errors.New("pre-existing coverage output")
		}
	}
	manifest, err := readReport(base, "package.json")
	if err != nil {
		return err
	}
	commands, err := npmCommands(manifest)
	if err != nil {
		return err
	}
	for _, args := range commands {
		if _, err = execute(base, spawn.NoConsole(exec.Command("npm")), args...); err != nil {
			return fmt.Errorf("%s: %w", args[0], err)
		}
	}
	if err = Checkout(root, head); err != nil {
		return err
	}
	data, err := readReport(root, report)
	if err != nil {
		return err
	}
	if _, module, err := rebaseNative(data, "javascript", dir, owners); err != nil || module != dir {
		return errCoverage
	}
	dest := path.Join("native", report)
	if err = createReport(output, dest, data); err != nil {
		return err
	}
	return createReport(output, dest+".factory", []byte(fmt.Sprintf("%s %x\n", head, sha256.Sum256(data))))
}

func npmCommands(data []byte) ([][]string, error) {
	var pkg struct {
		Scripts                       map[string]string
		Dependencies, DevDependencies map[string]string
	}
	if err := json.Unmarshal(data, &pkg); err != nil {
		return nil, err
	}
	commands := [][]string{{"ci", "--ignore-scripts", "--no-audit", "--no-fund"}}
	for _, script := range []string{"coverage:browser", "coverage", "test:coverage"} {
		if pkg.Scripts[script] == "" {
			continue
		}
		if script == "coverage:browser" && (pkg.DevDependencies["playwright"] != "" || pkg.Dependencies["playwright"] != "") {
			commands = append(commands, []string{"exec", "--offline", "--", "playwright", "install", "chromium", "--only-shell"})
		}
		return append(commands, []string{"run", script}), nil
	}
	return nil, errors.New("missing npm coverage script, supply native-coverage")
}
