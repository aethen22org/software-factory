package gate

import (
	"bytes"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path"
	"path/filepath"
	"regexp"
	"slices"
	"strings"

	"software-factory/policy"
)

type object = map[string]any
type evidence struct {
	root, tool  string
	files       []string
	exceptions  map[policy.Identity]string
	seen, langs map[string]bool
	findings    []object
}

func obj(v any) object { m, _ := v.(object); return m }
func str(v any) string { s, _ := v.(string); return s }
func num(v any) int    { n, _ := v.(float64); return int(n) }
func rows(data object, key string, nullable bool) ([]object, error) {
	value, exists := data[key]
	if nullable && exists && value == nil {
		return nil, nil
	}
	raw, ok := value.([]any)
	if !ok {
		return nil, errScan
	}
	result := make([]object, 0, len(raw))
	for _, r := range raw {
		if obj(r) == nil {
			return nil, errScan
		}
		result = append(result, obj(r))
	}
	return result, nil
}
func (e *evidence) relative(dir, name string) string {
	name = strings.ReplaceAll(name, "\\", "/")
	if filepath.IsAbs(name) {
		if rel, err := filepath.Rel(e.root, name); err == nil && filepath.IsLocal(rel) {
			return filepath.ToSlash(rel)
		}
		return strings.TrimPrefix(name, "/")
	}
	return path.Join(dir, name)
}
func (e *evidence) add(rule, file string, detail any, extra object) error {
	if rule == "" || file == "" || !filepath.IsLocal(file) {
		return errScan
	}
	var b bytes.Buffer
	encoder := json.NewEncoder(&b)
	encoder.SetEscapeHTML(false)
	if err := encoder.Encode([]any{e.tool, rule, file, detail}); err != nil {
		return err
	}
	hash := fmt.Sprintf("%x", sha256.Sum256(bytes.TrimSuffix(b.Bytes(), []byte("\n"))))
	item := object{"tool": e.tool, "rule": rule, "path": file, "hash": hash, "exception": nil}
	if id := e.exceptions[policy.Identity{Tool: e.tool, Rule: rule, Path: file, Hash: hash}]; id != "" {
		item["exception"] = id
	}
	for k, v := range extra {
		item[k] = v
	}
	e.findings = append(e.findings, item)
	return nil
}
func (e *evidence) static(row object) error {
	var first, last int
	var rule, file, message string
	if e.tool == "bandit" {
		span, _ := row["line_range"].([]any)
		if len(span) < 1 || span[0] != row["line_number"] {
			return errScan
		}
		first, last = num(span[0]), num(span[len(span)-1])
		rule, file, message = str(row["test_id"]), str(row["filename"]), str(row["issue_text"])
	} else {
		first, last = num(obj(row["start"])["line"]), num(obj(row["end"])["line"])
		rule, file, message = str(row["check_id"]), str(row["path"]), str(obj(row["extra"])["message"])
	}
	file = e.relative("", file)
	if !slices.Contains(e.files, file) || first < 1 || first > last || strings.TrimSpace(message) == "" {
		return errScan
	}
	b, err := fs.ReadFile(os.DirFS(e.root), file)
	if err != nil {
		return err
	}
	source := strings.TrimPrefix(strings.ReplaceAll(string(b), "\r\n", "\n"), "\ufeff")
	lines := strings.Split(strings.TrimSuffix(source, "\n"), "\n")
	if last > len(lines) {
		return errScan
	}
	anchor := strings.Join(lines[first-1:last], "\n")
	if strings.TrimSpace(anchor) == "" {
		return errScan
	}
	return e.add(rule, file, []string{message, anchor}, object{"line": first})
}
func (e *evidence) staticResults(data object) error {
	problems, err := rows(data, "errors", false)
	if err != nil || len(problems) > 0 {
		return errScan
	}
	list, err := rows(data, "results", false)
	if err != nil {
		return err
	}
	for _, r := range list {
		if err = e.static(r); err != nil {
			return err
		}
	}
	if e.tool == "semgrep" {
		files, ok := obj(data["paths"])["scanned"].([]any)
		if !ok {
			return errScan
		}
		for _, p := range files {
			e.seen[e.relative("", str(p))] = true
		}
	} else {
		for file := range obj(data["metrics"]) {
			e.seen[e.relative("", file)] = true
		}
	}
	return nil
}

func (e *evidence) finish() {
	for _, file := range e.files {
		if e.seen[file] {
			e.langs[policy.Language(file)] = true
		}
	}
	for _, file := range e.files {
		lang := policy.Language(file)
		if (lang == "shell" || lang == "yaml") && !e.seen[file] {
			delete(e.langs, lang)
		}
	}
	delete(e.langs, "")
	if e.tool == "osv" {
		e.checkModules()
	}
	if e.tool != "semgrep" && e.tool != "bandit" {
		return
	}
	counts := map[any]int{}
	for _, f := range e.findings {
		counts[f["hash"]]++
	}
	for _, f := range e.findings {
		if counts[f["hash"]] > 1 {
			f["exception"] = nil
		}
	}
}

var goRule = regexp.MustCompile(`^G[0-9]{3}\b`)

func (e *evidence) lint(c command, data object) error {
	key := "Issues"
	if e.tool == "tflint" {
		key = "issues"
		problems, err := rows(data, "errors", false)
		if err != nil || len(problems) > 0 {
			return errScan
		}
		e.langs["terraform"] = true
	} else {
		if str(obj(data["Report"])["Error"]) != "" {
			return errScan
		}
		e.langs["go"] = true
	}
	list, err := rows(data, key, e.tool == "golangci")
	if err != nil {
		return err
	}
	for _, row := range list {
		if err = e.lintIssue(c, row); err != nil {
			return err
		}
	}
	return nil
}
func (e *evidence) lintIssue(c command, row object) error {
	if e.tool == "tflint" {
		rule := str(obj(row["rule"])["name"])
		rng := obj(row["range"])
		message := str(row["message"])
		resource, _, _ := strings.Cut(message, ":")
		return e.add(rule, e.relative(c.dir, str(rng["filename"])), []any{rng["start"], message}, object{"resource": resource})
	}
	rule := str(row["FromLinter"])
	message := str(row["Text"])
	if prefix := goRule.FindString(message); rule == "gosec" && prefix != "" {
		rule += "/" + prefix
	}
	pos := obj(row["Pos"])
	return e.add(rule, e.relative(c.dir, str(pos["Filename"])), []any{pos["Line"], message}, object{"line": pos["Line"]})
}
func (e *evidence) govuln(c command, out []byte) error {
	dec := json.NewDecoder(bytes.NewReader(out))
	configured := false
	for {
		var row object
		err := dec.Decode(&row)
		if err == io.EOF {
			break
		}
		if err != nil || row == nil || row["error"] != nil {
			return errScan
		}
		if str(obj(row["config"])["scanner_name"]) != "" {
			configured = true
		}
		if f := obj(row["finding"]); f != nil {
			if err = e.add(str(f["osv"]), c.manifest, f["trace"], nil); err != nil {
				return err
			}
		}
	}
	if !configured {
		return errScan
	}
	e.langs["go"] = true
	return nil
}
func (e *evidence) parse(c command, out []byte, stderr string) error {
	if e.tool == "govulncheck" {
		return e.govuln(c, out)
	}
	var data object
	if json.Unmarshal(out, &data) != nil || data == nil {
		return errScan
	}
	switch e.tool {
	case "semgrep", "bandit":
		return e.staticResults(data)
	case "golangci", "tflint":
		return e.lint(c, data)
	case "osv", "pip-audit":
		return e.dependencies(c, data, stderr)
	case "trivy":
		return e.trivy(c, data)
	}
	return errScan
}
