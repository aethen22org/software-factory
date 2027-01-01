package analysis

import (
	"crypto/rand"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"runtime"
	"slices"
	"strings"

	"software-factory/config"
	"software-factory/policy"
	"software-factory/spawn"
)

func Sonar(cfg config.Config, args []string) error {
	if len(args) != 0 {
		return errors.New("expected quality-sonar without arguments")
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
	tmp, err := os.MkdirTemp("", "factory-sonar-")
	if err != nil {
		return err
	}
	defer os.RemoveAll(tmp)
	tree := filepath.Join(tmp, "src")
	files, err := Snapshot(root, head, tree)
	if err != nil {
		return err
	}
	minimum := cfg.Raw["quality"].(map[string]any)["coverage_min"].(int)
	reports, err := ciReports(root, tree, head, files, minimum)
	if err != nil {
		return err
	}
	if err = analyze(cfg, tree, head, files, reports, true); err != nil {
		return err
	}
	fmt.Println("Sonar gate verified:", head)
	return nil
}

// LocalSonar runs on a separate clean checkout owned by the quality gate.
func LocalSonar(cfg config.Config, root, head string, files []string, reports map[string][]string) error {
	if err := policy.Validate(cfg); err != nil {
		return err
	}
	if err := Checkout(root, head); err != nil {
		return err
	}
	return analyze(cfg, root, head, files, reports, false)
}

var variableName = regexp.MustCompile("^[A-Z_][A-Z_0-9]*$")

func configuredServer(q map[string]any, ci bool) (*server, error) {
	name, _ := q["sonar_token_env"].(string)
	base, _ := q["sonar_url"].(string)
	if !variableName.MatchString(name) {
		return nil, errors.New("invalid token environment name")
	}
	token := os.Getenv(name)
	if ci {
		base = localURL
	}
	if token == "" && !ci {
		return nil, errors.New("missing Sonar token")
	}
	s, err := connect(base, token)
	if err != nil {
		return nil, err
	}
	if err = s.ready(); err != nil {
		return nil, err
	}
	if token == "" {
		if err = s.bootstrap(); err != nil {
			return nil, err
		}
	}
	return s, nil
}

func analyze(cfg config.Config, root, head string, files []string, reports map[string][]string, ci bool) error {
	q := cfg.Raw["quality"].(map[string]any)
	minimum := q["coverage_min"].(int)
	hits, err := validatedHits(root, files, reports, minimum)
	if err != nil {
		return err
	}
	s, err := configuredServer(q, ci)
	if err != nil {
		return err
	}
	defer s.close()
	project := "factory-" + head + "-" + strings.ToLower(rand.Text())
	if ci {
		if err = s.canary(project+"-canary", head, q); err != nil {
			return err
		}
	}
	languages := policy.Languages(files)
	rules := gateRules(q, slices.ContainsFunc(languages, coveredLanguage))
	if err = s.configure(project, rules, languages); err != nil {
		return err
	}
	yaml := []string{}
	for _, name := range files {
		if sourceLanguage(name) == "yaml" {
			yaml = append(yaml, name)
		}
	}
	id, status, err := s.scan(root, project, head, scannerOptions(root, reports), yaml)
	if err != nil {
		return err
	}
	if report := os.Getenv("FACTORY_SONAR_REPORT"); ci && report != "" {
		if err = s.writeReport(report, project, head, status); err != nil {
			return err
		}
	}
	if err = status.verify(rules, false); err != nil {
		return err
	}
	if err = s.latest(project, head, id); err != nil {
		return err
	}
	rows, err := s.components(project)
	if err != nil {
		return err
	}
	if err = verifySources(rows, files, languages, minimum, hits); err != nil {
		return err
	}
	return s.latest(project, head, id)
}

func scannerOptions(root string, reports map[string][]string) []string {
	options := []string{"-Dsonar.docker.file.patterns=**/Dockerfile,**/dockerfile"}
	if _, err := os.Stat(filepath.Join(root, "sonar-project.properties")); errors.Is(err, os.ErrNotExist) {
		const tests = "tests/**/*.py,tests/**/*.js,tests/**/*.jsx,tests/**/*.mjs,tests/**/*.cjs,tests/**/*.ts,tests/**/*.tsx,tests/**/*.mts,tests/**/*.cts"
		options = append(options, "-Dsonar.sources=.", "-Dsonar.exclusions="+tests+",**/*_test.go")
		if info, err := os.Stat(filepath.Join(root, "tests")); err == nil && info.IsDir() {
			options = append(options, "-Dsonar.tests=tests", "-Dsonar.test.inclusions="+tests+",tests/**/*_test.go")
		}
	}
	for _, pair := range [][2]string{{"python", "python.coverage"}, {"go", "go.coverage"}, {"javascript", "javascript.lcov"}, {"kotlin", "coverage.jacoco.xml"}} {
		if files := reports[pair[0]]; len(files) > 0 {
			options = append(options, "-Dsonar."+pair[1]+".reportPaths="+strings.Join(files, ","))
		}
	}
	return options
}

func verifyYAML(output string, files []string) error {
	const suffix = "' indexed with language 'yaml'"
	indexed := map[string]bool{}
	for _, line := range strings.Split(strings.ReplaceAll(output, "\r\n", "\n"), "\n") {
		_, name, found := strings.Cut(line, "DEBUG '")
		if found && strings.HasSuffix(name, suffix) {
			indexed[strings.TrimSuffix(name, suffix)] = true
		}
	}
	for _, name := range files {
		if !indexed[name] {
			return errors.New("incomplete Sonar YAML index")
		}
	}
	fmt.Printf("Sonar verified %d YAML files in the scanner index\n", len(files))
	return nil
}

func (s *server) scan(root, project, head string, options, yaml []string) (string, outcome, error) {
	tmp, err := os.MkdirTemp("", "factory-scan-")
	if err != nil {
		return "", outcome{}, err
	}
	defer os.RemoveAll(tmp)
	report := filepath.Join(tmp, "task.txt")
	args := []string{"-Dsonar.host.url=" + s.base, "-Dsonar.projectKey=" + project, "-Dsonar.scm.disabled=true",
		"-Dsonar.scm.revision=" + head, "-Dsonar.projectVersion=" + head, "-Dsonar.scanner.metadataFilePath=" + report}
	args = append(args, options...)
	if len(yaml) > 0 {
		args = append(args, "-Dsonar.yaml.activate=true", "-Dsonar.log.level=DEBUG")
	}
	cmd := spawn.NoConsole(exec.Command("sonar-scanner"))
	if err = validateScanner(cmd, root, args); err != nil {
		return "", outcome{}, err
	}
	cmd.Env = append(Env(), "SONAR_TOKEN="+s.token)
	output, err := execute(root, cmd, args...)
	if err != nil {
		return "", outcome{}, err
	}
	if len(yaml) > 0 {
		if err = verifyYAML(output, yaml); err != nil {
			return "", outcome{}, err
		}
	}
	data, err := readReport(tmp, "task.txt")
	if err != nil {
		return "", outcome{}, err
	}
	return s.readTask(data, project)
}

func validateScanner(cmd *exec.Cmd, root string, args []string) error {
	if cmd.Err != nil {
		return cmd.Err
	}
	resolved, err := filepath.EvalSymlinks(cmd.Path)
	if err != nil {
		return err
	}
	if !filepath.IsAbs(resolved) || strings.EqualFold(filepath.Dir(resolved), root) {
		return errors.New("untrusted Sonar executable")
	}
	if runtime.GOOS == "windows" && strings.ContainsAny(strings.Join(append([]string{resolved, root}, args...), " "), "&|<>^%!\"\r\n") {
		return errors.New("unsafe Sonar launcher argument")
	}
	return nil
}

func (s *server) readTask(data []byte, project string) (string, outcome, error) {
	metadata := map[string]string{}
	for _, line := range strings.Split(strings.TrimSpace(string(data)), "\n") {
		k, v, ok := strings.Cut(strings.TrimSuffix(line, "\r"), "=")
		if !ok || metadata[k] != "" {
			return "", outcome{}, errEvidence
		}
		metadata[k] = v
	}
	if metadata["ceTaskId"] == "" || metadata["projectKey"] != project || strings.TrimRight(metadata["serverUrl"], "/") != s.base {
		return "", outcome{}, errEvidence
	}
	return s.result(metadata["ceTaskId"], project)
}

func (s *server) canary(project, head string, q map[string]any) error {
	rules := gateRules(q, true)
	if err := s.configure(project, rules, []string{"python"}); err != nil {
		return err
	}
	root, err := os.MkdirTemp("", "factory-canary-")
	if err != nil {
		return err
	}
	defer os.RemoveAll(root)
	sample := "def double(value):\n    return value * 2\n\n\ndef triple(value):\n    return value * 3\n"
	if err = createReport(root, "sample.py", []byte(sample)); err != nil {
		return err
	}
	for _, complete := range []bool{false, true} {
		script := "import sample\nsample.double(4)\n"
		if complete {
			script += "sample.triple(4)\n"
		}
		if err = config.WriteFile(filepath.Join(root, "exercise.py"), []byte(script)); err != nil {
			return err
		}
		if _, err = execute(root, spawn.NoConsole(exec.Command("coverage", "run", "exercise.py"))); err != nil {
			return err
		}
		if _, err = execute(root, spawn.NoConsole(exec.Command("coverage", "xml", "--include=sample.py"))); err != nil {
			return err
		}
		opts := []string{"-Dsonar.sources=sample.py", "-Dsonar.python.coverage.reportPaths=coverage.xml"}
		id, status, err := s.scan(root, project, head, opts, nil)
		if err != nil {
			return err
		}
		if err = s.latest(project, head, id); err != nil {
			return err
		}
		if err = status.verify(rules, !complete); err != nil {
			return fmt.Errorf("overall coverage canary: %w", err)
		}
		fmt.Println("Coverage canary:", status.Status)
	}
	return nil
}
