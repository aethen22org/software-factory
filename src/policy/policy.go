// Package policy derives scanner requirements from the tracked tree and factory config.
package policy

import (
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"path"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"

	"software-factory/config"
)

var extensions = map[string]string{".py": "python", ".kt": "kotlin", ".kts": "kotlin", ".go": "go", ".tf": "terraform", ".sh": "shell", ".yml": "yaml", ".yaml": "yaml"}
var manifests = map[string][]string{"go": {"go.mod"}, "javascript": {"package.json"}, "kotlin": {"build.gradle", "build.gradle.kts"}}

func Language(file string) string {
	if strings.EqualFold(path.Base(file), "Dockerfile") {
		return "dockerfile"
	}
	ext := strings.ToLower(path.Ext(file))
	switch ext {
	case ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts":
		return "javascript"
	}
	return extensions[ext]
}
func tracked(tree map[string]bool, file, lang string) bool {
	if manifests[lang] == nil {
		return true
	}
	for dir := path.Dir(file); ; dir = path.Dir(dir) {
		for _, name := range manifests[lang] {
			if tree[path.Join(dir, name)] {
				return true
			}
		}
		if dir == path.Dir(dir) {
			return false
		}
	}
}
func Languages(files []string) []string {
	tree, found := map[string]bool{}, map[string]bool{}
	for _, p := range files {
		tree[p] = true
	}
	for _, p := range files {
		if lang := Language(p); lang != "" && tracked(tree, p, lang) {
			found[lang] = true
		}
	}
	return slices.Sorted(maps.Keys(found))
}
func StringList(v any) []string {
	if typed, ok := v.([]string); ok {
		return typed
	}
	list, _ := v.([]any)
	var out []string
	for _, item := range list {
		s, ok := item.(string)
		if !ok {
			return nil
		}
		out = append(out, s)
	}
	return out
}
func Tools(cfg config.Config, languages []string) []string {
	q, _ := cfg.Raw["quality"].(map[string]any)
	tools, _ := q["tools"].(map[string]any)
	set := map[string]bool{}
	for _, lang := range languages {
		for _, tool := range StringList(tools[lang]) {
			set[tool] = true
		}
	}
	return slices.Sorted(maps.Keys(set))
}

var errPolicy = errors.New("invalid quality policy or receipt")
var digest = regexp.MustCompile("^[0-9a-f]{64}$")
var decimal = regexp.MustCompile("^[0-9]{1,3}([.][0-9]+)?$")
var exceptions = regexp.MustCompile("^Exceptions: ([0-9]{1,9})$")

func Validate(c config.Config) error {
	q, _ := c.Raw["quality"].(map[string]any)
	minCov, _ := q["coverage_min"].(int)
	dup, hasDup := q["duplication_max"].(int)
	if minCov < 80 || minCov > 100 || !hasDup || dup < 0 || dup > 3 || q["max_issues"] != 0 || q["ratings"] != "A" || q["receipt_required"] != true {
		return errPolicy
	}
	tools, _ := q["tools"].(map[string]any)
	if len(tools) != 8 {
		return errPolicy
	}
	for _, lang := range []string{"python", "go", "kotlin", "javascript", "shell", "yaml", "dockerfile", "terraform"} {
		names := StringList(tools[lang])
		if len(names) == 0 || lang != "shell" && !slices.Contains(names, "sonar") {
			return errPolicy
		}
	}
	file, _ := q["exceptions_path"].(string)
	if file == "" || strings.HasPrefix(file, "/") || strings.Contains(file, "..") || strings.ContainsAny(file, "?:\\#") {
		return errPolicy
	}
	return nil
}

func Fields(line, label string) (map[string]string, error) {
	text, ok := strings.CutPrefix(line, label+": ")
	if !ok {
		return nil, errPolicy
	}
	result := map[string]string{}
	if text == "none" {
		return result, nil
	}
	for _, pair := range strings.Split(text, ",") {
		name, value, ok := strings.Cut(pair, "=")
		if !ok || name == "" || value == "" || result[name] != "" {
			return nil, errPolicy
		}
		result[name] = value
	}
	return result, nil
}

func verifyCoverage(cov map[string]string, langs []string, q map[string]any) error {
	exempt := StringList(q["iac_no_coverage"])
	for _, lang := range langs {
		v := cov[lang]
		if slices.Contains(exempt, lang) {
			if v != "" && v != "exempt" {
				return errPolicy
			}
			if cov["iac"] == "exempt" {
				delete(cov, "iac")
			}
		} else {
			if !enough(v, q["coverage_min"].(int)) {
				return errPolicy
			}
		}
		delete(cov, lang)
	}
	if len(cov) != 0 {
		return errPolicy
	}
	return nil
}
func Evidence(c config.Config, lines, langs []string) (int, error) {
	if Validate(c) != nil || len(lines) < 6 {
		return 0, errPolicy
	}
	names, ok := strings.CutPrefix(lines[2], "Languages: ")
	if !ok {
		return 0, errPolicy
	}
	list := strings.Split(names, ",")
	if names == "none" {
		list = nil
	}
	slices.Sort(list)
	if !slices.Equal(list, langs) {
		return 0, errPolicy
	}
	q := c.Raw["quality"].(map[string]any)
	cov, err := Fields(lines[3], "Coverage")
	if err != nil || verifyCoverage(cov, langs, q) != nil {
		return 0, errPolicy
	}
	tools, err := Fields(lines[4], "Tools")
	if err != nil {
		return 0, err
	}
	for _, tool := range Tools(c, langs) {
		expected := "local(0)"
		if tool == "sonar" && q["sonar_url"] == "" {
			expected = "ci"
		}
		if tools[tool] != expected {
			return 0, fmt.Errorf("%w: %s", errPolicy, tool)
		}
		delete(tools, tool)
	}
	count := exceptions.FindStringSubmatch(lines[5])
	if len(tools) != 0 || count == nil {
		return 0, errPolicy
	}
	return strconv.Atoi(count[1])
}

const marker = "```factory-exceptions"

type Identity struct{ Tool, Rule, Path, Hash string }

func Registry(data []byte, today time.Time) (map[Identity]string, error) {
	text := strings.ReplaceAll(string(data), "\r\n", "\n")
	_, rest, ok := strings.Cut(text, marker)
	body, _, end := strings.Cut(rest, "\n```")
	var rows []map[string]string
	if !ok || !end || strings.Contains(rest, marker) || json.Unmarshal([]byte(body), &rows) != nil || rows == nil {
		return nil, errPolicy
	}
	entries := map[Identity]string{}
	ids := map[string]bool{}
	for _, row := range rows {
		if strings.TrimSpace(row["reason"]) == "" || row["expires"] == "" {
			continue
		}
		until, err := time.Parse(time.DateOnly, row["expires"])
		id := Identity{row["tool"], row["rule"], row["path"], row["hash"]}
		if err != nil || len(row) != 7 || !digest.MatchString(id.Hash) || id.Tool == "" || id.Rule == "" || id.Path == "" || row["id"] == "" {
			return nil, errPolicy
		}
		if !until.After(today.UTC()) {
			continue
		}
		if entries[id] != "" || ids[row["id"]] {
			return nil, errPolicy
		}
		entries[id] = row["id"]
		ids[row["id"]] = true
	}
	return entries, nil
}

func enough(v string, needed int) bool {
	value, err := strconv.ParseFloat(v, 64)
	return err == nil && decimal.MatchString(v) && value >= float64(needed) && value <= 100
}
