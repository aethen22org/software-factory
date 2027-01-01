package analysis

import (
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path"
	"path/filepath"
	"slices"

	"software-factory/config"
	"software-factory/policy"
	"software-factory/spawn"
)

func index(files []string) map[string]bool {
	m := make(map[string]bool, len(files))
	for _, f := range files {
		m[f] = true
	}
	return m
}

func profiles(files []string) []string {
	var names []string
	for _, f := range files {
		if path.Base(f) == "go.mod" {
			names = append(names, path.Join(path.Dir(f), "coverage.out"))
		}
	}
	return names
}

func measureGo(root string, files []string) (float64, []string, error) {
	names := profiles(files)
	if len(names) == 0 {
		return 0, nil, errors.New("no Go module measured")
	}
	minimum := 100.0
	tracked := index(files)
	for _, name := range names {
		if tracked[name] || config.Redirected(filepath.Join(root, name)) {
			return 0, nil, errCoverage
		}
		dir := filepath.Join(root, path.Dir(name))
		cmd := spawn.NoConsole(exec.Command("go", "test", "-timeout=0", "-coverprofile=coverage.out", "./..."))
		if _, err := execute(dir, cmd); err != nil {
			return 0, nil, err
		}
		data, err := readReport(root, name)
		if err != nil {
			return 0, nil, err
		}
		value, err := goCoverage(root, name, data, tracked, map[string]bool{}, false)
		if err != nil {
			return 0, nil, err
		}
		minimum = min(minimum, value)
	}
	return minimum, names, nil
}

// PythonScope keeps coverage and Bandit on the same production sources.
func PythonScope(root string, files []string) string {
	if slices.Contains(files, "src/pilot/bridge/hermes_review.py") {
		return "src/pilot/bridge"
	}
	if info, err := os.Stat(filepath.Join(root, "scripts")); err == nil && info.IsDir() {
		return "scripts"
	}
	return "."
}

func measurePython(root string, files []string) (float64, []string, error) {
	target := filepath.Join(root, pythonXML)
	if slices.Contains(files, pythonXML) || config.Redirected(target) {
		return 0, nil, errCoverage
	}
	scope := PythonScope(root, files)
	args := []string{"--source=" + scope, "-m", "unittest", "discover", "-s", "tests"}
	if slices.Contains(files, "tests/__init__.py") {
		args = append(args, "-t", ".")
	}
	if _, err := execute(root, spawn.NoConsole(exec.Command("coverage", "run")), args...); err != nil {
		return 0, nil, err
	}
	if _, err := execute(root, spawn.NoConsole(exec.Command("coverage", "xml", "--omit=tests/*", "-o", pythonXML))); err != nil {
		return 0, nil, err
	}
	data, err := readReport(root, pythonXML)
	if err != nil {
		return 0, nil, err
	}
	data, value, err := pythonCoverage(data, root)
	if err != nil {
		return 0, nil, err
	}
	return value, []string{pythonXML}, config.WriteFile(target, data)
}

// Measure runs each build once. The least covered module sets its language result.
func Measure(language, root string, files []string, artifacts map[string][]string) (float64, []string, error) {
	switch language {
	case "go":
		return measureGo(root, files)
	case "python":
		return measurePython(root, files)
	case "kotlin", "javascript":
		paths := artifacts[language]
		if len(paths) == 0 {
			return 0, nil, errors.New("missing native coverage report")
		}
		minimum := 100.0
		for _, rel := range paths {
			data, err := readReport(root, rel)
			if err != nil {
				return 0, nil, err
			}
			value, _, err := nativeReport(language, data)
			if err != nil {
				return 0, nil, err
			}
			minimum = min(minimum, value)
		}
		return minimum, paths, nil
	default:
		return 0, nil, errors.New("unsupported coverage language")
	}
}

func Build(cfg config.Config, args []string) error {
	if len(args) != 1 {
		return errors.New("expected quality-build OUTPUT_DIRECTORY")
	}
	if err := policy.Validate(cfg); err != nil {
		return err
	}
	root, err := os.Getwd()
	if err != nil {
		return err
	}
	head := os.Getenv("FACTORY_EXPECTED_HEAD")
	if err = Checkout(root, head); err != nil {
		return err
	}
	files, err := tracked(root)
	if err != nil {
		return err
	}
	minimum := cfg.Raw["quality"].(map[string]any)["coverage_min"].(int)
	return build(root, args[0], head, files, minimum)
}

func build(root, output, head string, files []string, minimum int) error {
	if err := os.Mkdir(output, 0700); err != nil {
		return err
	}
	if os.Getenv("FACTORY_BUILD_NPM") == "true" {
		if err := buildNPM(root, output, head, files); err != nil {
			return err
		}
	}
	for _, language := range policy.Languages(files) {
		if language != "python" && language != "go" {
			continue
		}
		value, paths, err := Measure(language, root, files, nil)
		if err != nil {
			return err
		}
		fmt.Printf("%s coverage %.2f%%\n", language, value)
		if value < float64(minimum) {
			return fmt.Errorf("%s coverage below %d%%", language, minimum)
		}
		for _, file := range paths {
			if slices.Contains(files, file) {
				return errCoverage
			}
			if err = copyReport(root, output, file); err != nil {
				return err
			}
		}
	}
	if err := Checkout(root, head); err != nil {
		return err
	}
	return createReport(output, "revision", []byte(head))
}

func copyReport(folder, tree, file string) error {
	data, err := readReport(folder, file)
	if err != nil {
		return err
	}
	return createReport(tree, file, data)
}

func ciReports(root, tree, head string, files []string, minimum int) (map[string][]string, error) {
	folder := os.Getenv("FACTORY_COVERAGE_DIR")
	if folder == "" {
		folder = root
	}
	if folder != root {
		stamp, err := readReport(folder, "revision")
		if err != nil || string(stamp) != head {
			return nil, errors.New("coverage revision mismatch")
		}
	}
	languages := policy.Languages(files)
	reports := map[string][]string{}
	if slices.Contains(languages, "python") {
		reports["python"] = []string{pythonXML}
	}
	if slices.Contains(languages, "go") {
		reports["go"] = profiles(files)
	}
	for _, paths := range reports {
		for _, file := range paths {
			if err := copyReport(folder, tree, file); err != nil {
				return nil, err
			}
		}
	}
	if err := includeNative(root, tree, head, files, languages, minimum, reports); err != nil {
		return nil, err
	}
	return reports, nil
}

func includeNative(root, tree, head string, files, languages []string, minimum int, reports map[string][]string) error {
	if !slices.Contains(languages, "javascript") && !slices.Contains(languages, "kotlin") {
		return nil
	}
	native := os.Getenv("FACTORY_NATIVE_REPORTS")
	if native == "" {
		native = root
	}
	imported, err := ImportReports(native, tree, files, head)
	if err != nil {
		return err
	}
	for _, lang := range []string{"javascript", "kotlin"} {
		if !slices.Contains(languages, lang) {
			continue
		}
		value, paths, err := Measure(lang, tree, files, imported)
		if err != nil || value < float64(minimum) {
			return errCoverage
		}
		reports[lang] = paths
	}
	return nil
}

func validatedHits(root string, files []string, reports map[string][]string, minimum int) (map[string]bool, error) {
	tracked, hits := index(files), map[string]bool{}
	for _, name := range reports["python"] {
		data, err := readReport(root, name)
		if err != nil {
			return nil, err
		}
		rebased, value, err := pythonCoverage(data, root)
		if err != nil || value < float64(minimum) || pythonHits(root, rebased, tracked, hits) != nil {
			return nil, errCoverage
		}
		if err = config.WriteFile(filepath.Join(root, name), rebased); err != nil {
			return nil, err
		}
	}
	for _, name := range reports["go"] {
		data, err := readReport(root, name)
		if err != nil {
			return nil, err
		}
		value, err := goCoverage(root, name, data, tracked, hits, true)
		if err != nil || value < float64(minimum) {
			return nil, errCoverage
		}
	}
	return hits, nil
}
