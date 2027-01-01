package gate

import (
	"cmp"
	"errors"
	"flag"
	"fmt"
	"io/fs"
	"maps"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"time"

	"software-factory/analysis"
	"software-factory/checks"
	"software-factory/config"
	"software-factory/policy"
	"software-factory/spawn"
)

var (
	ErrBlocked = errors.New("quality gate blocked")
	ErrFailed  = errors.New("quality gate failed")
	unsafeKey  = regexp.MustCompile("[^A-Za-z0-9._-]")
	target     = regexp.MustCompile("^[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+$")
)

type report struct {
	prRepo     string
	Head       string              `json:"head"`
	Key        string              `json:"key"`
	Attempt    int                 `json:"attempt"`
	Status     string              `json:"status"`
	Partial    bool                `json:"partial"`
	Languages  []string            `json:"languages"`
	Issues     int                 `json:"issues"`
	Exceptions []string            `json:"exceptions"`
	Coverage   object              `json:"coverage"`
	Paths      map[string][]string `json:"coverage_paths"`
	Tools      []object            `json:"tools"`
	Findings   []object            `json:"findings"`
	Blockers   []string            `json:"blockers"`
	Failures   []string            `json:"failures"`
}

func Run(c config.Config, args []string) error {
	f := flag.NewFlagSet("quality-gate", flag.ContinueOnError)
	repo := f.String("repo-path", "", "checkout")
	head := f.String("head", "", "expected commit")
	key := f.String("key", "", "repository#issue")
	prRepo := f.String("pr-repo", "", "watched repository carrying the delivery PR")
	attempt := f.Int("attempt", 1, "attempt number")
	only := f.String("only", "", "diagnostic subset or security")
	dest := f.String("json-out", "", "report path")
	f.String("config", c.File, "factory configuration loaded by the CLI")
	if err := f.Parse(args); err != nil {
		return err
	}
	if *repo == "" || *attempt < 1 || f.NArg() != 0 {
		return errors.New("pass --repo-path and a positive attempt")
	}
	root, err := filepath.Abs(*repo)
	if err != nil {
		return err
	}
	if *key == "" {
		*key = filepath.Base(root)
	}
	if *dest == "" {
		*dest = filepath.Join(c.Runs, fmt.Sprintf("%s-quality-%d.json", unsafeKey.ReplaceAllString(*key, "-"), *attempt))
	}
	if *prRepo != "" && !watchedTarget(c, *prRepo) {
		return errors.New("delivery repository is outside the configured owners")
	}
	r := report{prRepo: *prRepo, Key: *key, Attempt: *attempt, Partial: *only != "", Coverage: object{}, Paths: map[string][]string{}, Findings: []object{}, Blockers: []string{}, Failures: []string{}, Tools: []object{}, Exceptions: []string{}}
	if err = r.evaluate(c, root, *head, *only); err != nil && !errors.Is(err, ErrBlocked) {
		r.Blockers = append(r.Blockers, err.Error())
	}
	result := r.summarize()
	if *only == runnerOnly {
		return r.writeRunnerEvidence(c, os.Stdout)
	}
	if err = config.WriteJSON(*dest, &r); err != nil {
		return err
	}
	if r.Partial || r.Head == "" {
		fmt.Println("Diagnostic", r.Status, r.Blockers, r.Failures)
	} else {
		fmt.Println(r.receipt())
	}
	return result
}
func watchedTarget(c config.Config, repo string) bool {
	owner, name, _ := strings.Cut(repo, "/")
	owners := obj(c.Raw["owners"])
	return name != "." && name != ".." && target.MatchString(repo) && (strings.EqualFold(owner, str(owners["org"])) || strings.EqualFold(owner, str(owners["personal"])))
}
func selected(c config.Config, langs []string, only string) ([]string, error) {
	tools := policy.Tools(c, langs)
	if only == "" {
		return tools, nil
	}
	if only == "security" || only == runnerOnly {
		return slices.DeleteFunc(tools, func(s string) bool { return s == "sonar" }), nil
	}
	list := strings.Split(only, ",")
	slices.Sort(list)
	for _, name := range list {
		if !slices.Contains(tools, name) {
			return nil, errors.New("unknown or inapplicable scanner")
		}
	}
	return slices.Compact(list), nil
}
func (r *report) evaluate(c config.Config, repo, head, only string) error {
	if err := policy.Validate(c); err != nil {
		return err
	}
	actual, err := analysis.Git(repo, "rev-parse", "HEAD")
	if err != nil || head != "" && head != actual {
		return errors.New("requested checkout revision changed")
	}
	r.Head = actual
	tmp, err := os.MkdirTemp("", "factory-quality-")
	if err != nil {
		return err
	}
	defer os.RemoveAll(tmp)
	root := filepath.Join(tmp, "src")
	files, err := analysis.Snapshot(repo, r.Head, root)
	if err != nil {
		return err
	}
	return r.evaluateFiles(c, repo, root, files, only)
}
func (r *report) evaluateFiles(c config.Config, repo, root string, files []string, only string) error {
	if err := checkTree(os.DirFS(root), files); err != nil {
		return err
	}
	entries, err := registry(c, root, files)
	if err != nil {
		return err
	}
	r.Languages = policy.Languages(files)
	tools, err := selected(c, r.Languages, only)
	if err != nil {
		return err
	}
	if useDocker(c, tools, only) {
		if err = r.runDocker(c, root, tools); err != nil {
			return err
		}
	} else {
		r.scanAll(c, root, files, tools, entries)
	}
	if only == runnerOnly {
		if err = r.coverage(c, repo, root, root, files); err != nil {
			return err
		}
		return analysis.Checkout(root, r.Head)
	}
	if !r.Partial || slices.Contains(tools, "sonar") {
		if err = r.analyze(c, repo, root, files, slices.Contains(tools, "sonar")); err != nil {
			return err
		}
	}
	updated, err := analysis.Git(repo, "rev-parse", "HEAD")
	if err != nil || updated != r.Head {
		return errors.New("commit changed during analysis")
	}
	return nil
}

func (r *report) scanAll(c config.Config, root string, files, tools []string, entries map[policy.Identity]string) {
	for _, name := range tools {
		if name == "sonar" {
			continue
		}
		e := evidence{root: root, files: files, tool: name, seen: map[string]bool{}, langs: map[string]bool{}, exceptions: entries}
		code, problem := e.scan(c)
		r.record(c, e, code, problem)
	}
}
func registry(c config.Config, root string, files []string) (map[policy.Identity]string, error) {
	name := c.Raw["quality"].(object)["exceptions_path"].(string)
	if !slices.Contains(files, name) {
		return nil, nil
	}
	data, err := fs.ReadFile(os.DirFS(root), name)
	if err != nil {
		return nil, err
	}
	return policy.Registry(data, time.Now())
}

func (e *evidence) scan(c config.Config) (int, error) {
	list, err := commands(c, e.tool, e.root, e.files)
	if err != nil {
		return 0, err
	}
	exit := 0
	for _, cmd := range list {
		out, log, code, err := cmd.execute(c, e.root)
		exit = max(exit, code)
		if err != nil {
			return exit, err
		}
		before := len(e.findings)
		if err = e.parse(cmd, out, log); err != nil {
			return exit, fmt.Errorf("%s %s: %w", cmd.name, cmd.manifest, err)
		}
		if code != 0 && len(e.findings) == before {
			return exit, errScan
		}
	}
	e.finish()
	return exit, nil
}
func (r *report) record(c config.Config, e evidence, code int, err error) {
	count := 0
	for _, f := range e.findings {
		if f["exception"] == nil {
			count++
		} else {
			r.Exceptions = append(r.Exceptions, str(f["exception"]))
		}
	}
	r.Findings = append(r.Findings, e.findings...)
	r.Issues += count
	status := "pass"
	switch {
	case err != nil:
		status = "blocked"
		r.Blockers = append(r.Blockers, e.tool+": "+err.Error())
	case count > 0:
		status = "fail"
		r.Failures = append(r.Failures, e.tool+": counted findings")
	case len(e.findings) > 0:
		status = "exempt"
	}
	for _, lang := range r.Languages {
		if !slices.Contains(policy.Tools(c, []string{lang}), e.tool) {
			continue
		}
		row := object{"tool": e.tool, "language": lang, "status": status, "mode": "local", "exit_code": code, "findings": count, "covers": slices.Sorted(maps.Keys(e.langs))}
		if err == nil && !e.langs[lang] {
			row["status"] = "blocked"
			r.Blockers = append(r.Blockers, e.tool+": no "+lang+" targets")
		}
		r.Tools = append(r.Tools, row)
	}
}

func (r *report) analyze(c config.Config, repo, root string, files []string, sonar bool) error {
	clean := filepath.Join(filepath.Dir(root), "analysis")
	tracked, err := analysis.Snapshot(repo, r.Head, clean)
	if err != nil || !slices.Equal(files, tracked) {
		return errors.New("analysis tree changed")
	}
	if !r.Partial {
		if err = r.coverage(c, repo, root, clean, files); err != nil {
			return err
		}
	}
	if !sonar {
		return nil
	}
	if err = analysis.Checkout(root, r.Head); err != nil {
		return err
	}
	mode := "local"
	if c.Raw["quality"].(object)["sonar_url"] == "" {
		mode = "ci"
		err = r.sonarJob(repo)
	} else {
		err = analysis.LocalSonar(c, clean, r.Head, files, r.Paths)
	}
	if err != nil {
		return err
	}
	for _, lang := range r.Languages {
		if slices.Contains(policy.Tools(c, []string{lang}), "sonar") {
			r.Tools = append(r.Tools, object{"tool": "sonar", "language": lang, "status": "pass", "mode": mode, "findings": 0})
		}
	}
	return nil
}
func (r *report) sonarJob(repo string) error {
	name, _, _ := strings.Cut(r.Key, "#")
	name = cmp.Or(r.prRepo, name)
	if !target.MatchString(name) {
		return errors.New("CI requires a repository key")
	}
	return checks.SonarJob(func(args ...string) ([]byte, error) {
		cmd := spawn.NoConsole(exec.Command("gh"))
		cmd.Args = append(cmd.Args, args...)
		cmd.Dir = repo
		return cmd.Output()
	}, name, r.Head)
}

func (r *report) needCoverage(lang string) bool {
	if r.Partial {
		return lang == "go" || lang == "python"
	}
	return r.Coverage[lang] == nil
}
func (r *report) coverage(c config.Config, repo, root, clean string, files []string) error {
	q := c.Raw["quality"].(object)
	imports, err := r.imports(repo, clean, files)
	if err != nil {
		return err
	}
	for _, lang := range r.Languages {
		if !r.needCoverage(lang) {
			continue
		}
		if slices.Contains(policy.StringList(q["iac_no_coverage"]), lang) {
			r.Coverage[lang] = "exempt"
			continue
		}
		work := root
		if lang == "javascript" || lang == "kotlin" {
			work = clean
		}
		value, paths, err := analysis.Measure(lang, work, files, imports)
		if err != nil {
			return err
		}
		r.Coverage[lang] = value
		r.Paths[lang] = paths
		if value < float64(q["coverage_min"].(int)) {
			r.Failures = append(r.Failures, lang+" coverage below threshold")
		}
		if err = copyReports(work, clean, paths, files); err != nil {
			return err
		}
	}
	return nil
}
func copyReports(root, clean string, paths, files []string) error {
	if root == clean {
		return nil
	}
	src, err := os.OpenRoot(root)
	if err != nil {
		return err
	}
	defer src.Close()
	dst, err := os.OpenRoot(clean)
	if err != nil {
		return err
	}
	defer dst.Close()
	for _, p := range paths {
		if !filepath.IsLocal(p) || strings.Contains(p, ",") || slices.Contains(files, p) || config.Redirected(filepath.Join(root, p)) {
			return errors.New("invalid coverage report")
		}
		data, err := src.ReadFile(p)
		if err != nil {
			return err
		}
		f, err := dst.OpenFile(p, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600)
		if err != nil {
			return err
		}
		_, err = f.Write(data)
		closeErr := f.Close()
		if err != nil || closeErr != nil {
			return errors.Join(err, closeErr)
		}
	}
	return nil
}
func (r *report) summarize() error {
	slices.Sort(r.Exceptions)
	r.Exceptions = slices.Compact(r.Exceptions)
	if len(r.Blockers) > 0 {
		r.Status = "blocked"
		return ErrBlocked
	}
	if len(r.Failures) > 0 || r.Issues > 0 {
		r.Status = "fail"
		return ErrFailed
	}
	r.Status = "ok"
	return nil
}
func joined(list []string) string {
	if len(list) == 0 {
		return "none"
	}
	return strings.Join(list, ",")
}
func pairs(m object) string {
	var items []string
	for _, k := range slices.Sorted(maps.Keys(m)) {
		items = append(items, fmt.Sprint(k, "=", m[k]))
	}
	return joined(items)
}
func (r *report) receipt() string {
	tools := object{}
	for _, row := range r.Tools {
		key := str(row["tool"])
		value := fmt.Sprintf("local(%v)", row["findings"])
		if row["mode"] == "ci" {
			value = "ci"
		}
		if row["status"] == "blocked" || tools[key] == "blocked" {
			value = "blocked"
		}
		tools[key] = value
	}
	risks := strings.Join(slices.Concat(r.Blockers, r.Failures), "; ")
	if risks == "" {
		risks = "none reported by the configured scanners"
	}
	return strings.Join([]string{"Factory quality: " + r.Status + " N=" + r.Head, "Factory head: " + r.Head, "Languages: " + joined(r.Languages), "Coverage: " + pairs(r.Coverage), "Tools: " + pairs(tools), fmt.Sprintf("Exceptions: %d", len(r.Exceptions)), "Command: bin/factory quality-gate --repo-path . --head " + r.Head, "Remaining risks: " + risks, "<!-- factory-bot -->"}, "\n")
}

func (r *report) imports(repo, clean string, files []string) (map[string][]string, error) {
	if !r.Partial && (slices.Contains(r.Languages, "kotlin") || slices.Contains(r.Languages, "javascript")) {
		return analysis.ImportReports(repo, clean, files, r.Head)
	}
	return nil, nil
}
