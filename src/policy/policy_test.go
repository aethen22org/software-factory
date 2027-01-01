package policy

import (
	"fmt"
	"path/filepath"
	"software-factory/config"
	"strings"
	"testing"
	"time"
)

func TestLanguagesAndEvidence(t *testing.T) {
	c, err := config.Load(filepath.Join("..", "..", "bin", "factory"))
	if err != nil {
		t.Fatal(err)
	}
	files := []string{"other/app.kt", "other/lone.go", "a/app.go", "a/go.mod", "a/b/x.go", "Dockerfile", "go.sh", "foo.txt", "app.py", "app.ts"}
	for _, file := range []string{"src/dockerfile", "src/Dockerfile", "src/DOCKERFILE"} {
		if Language(file) != "dockerfile" {
			t.Fatal(file)
		}
	}
	for _, file := range []string{"script.mjs", "app.cjs", "index.jsx", "typed.mts", "index.cts"} {
		if Language(file) != "javascript" {
			t.Fatal(file)
		}
	}
	langs := Languages(files)
	if strings.Join(langs, ",") != "dockerfile,go,python,shell" {
		t.Fatal(langs)
	}
	lines := []string{"", "", "Languages: dockerfile,go,python,shell", "Coverage: go=80,python=100,iac=exempt", "Tools: bandit=local(0),golangci=local(0),govulncheck=local(0),osv=local(0),pip-audit=local(0),semgrep=local(0),sonar=ci,trivy=local(0)", "Exceptions: 3"}
	if n, err := Evidence(c, lines, langs); err != nil || n != 3 {
		t.Fatal(n, err)
	}
	for _, change := range []struct {
		i int
		s string
	}{{2, "unknown"}, {2, "Languages: go"}, {3, "Coverage: none"}, {3, "Coverage: go=79.999,python=100"}, {3, "Coverage: go=80,python=89,iac=ok"}, {3, "Coverage: go=99,python=89,shell=2"}, {3, "Coverage: go=90,go=80"}, {3, "Coverage: go"}, {3, "unreadable"}, {4, "Tools: none"}, {4, "Tools: invalid"}, {4, lines[4] + ",bad=local(0)"}, {5, "Exceptions: -1"}} {
		copy := append([]string{}, lines...)
		copy[change.i] = change.s
		if _, err = Evidence(c, copy, langs); err == nil {
			t.Fatal(change)
		}
	}
	q := c.Raw["quality"].(map[string]any)
	for k, v := range map[string]any{"coverage_min": 79, "max_issues": 1, "duplication_max": 4, "receipt_required": false, "tools": nil, "exceptions_path": "../bad"} {
		old := q[k]
		q[k] = v
		if Validate(c) == nil {
			t.Fatal(k)
		}
		q[k] = old
	}
	if _, err = Evidence(c, nil, nil); err == nil {
		t.Fatal()
	}
	if _, err = Evidence(c, []string{"", "", "Languages: none", "Coverage: none", "Tools: none", "Exceptions: 0"}, nil); err != nil {
		t.Fatal(err)
	}
	if len(StringList([]string{"go"})) != 1 || StringList([]any{1}) != nil {
		t.Fatal("type coercion")
	}
}
func TestRegistry(t *testing.T) {
	now := time.Date(2030, 1, 1, 0, 0, 0, 0, time.UTC)
	wrap := func(s string) []byte { return []byte(marker + "\n[" + s + "]\n```") }
	row := fmt.Sprintf(`{"id":"id","tool":"bandit","rule":"B1","hash":"%s","path":"p","expires":"2030-01-02","reason":"reviewed"}`, strings.Repeat("a", 64))
	if entries, err := Registry(wrap(row), now); err != nil || len(entries) != 1 {
		t.Fatal(entries, err)
	}
	if entries, err := Registry(wrap(row), now.AddDate(0, 0, 1)); err != nil || len(entries) != 0 {
		t.Fatal(entries, err)
	}
	for _, data := range [][]byte{nil, wrap(row + "," + row), wrap("bad"), wrap(strings.Replace(row, "2030-01-02", "garbage", 1)), append(wrap(row), wrap(row)...)} {
		if _, err := Registry(data, now); err == nil {
			t.Fatal(string(data))
		}
	}
}
