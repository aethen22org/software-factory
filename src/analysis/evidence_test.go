package analysis

import (
	"crypto/rand"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
)

func green(rules conditions) outcome {
	ignored := false
	result := outcome{Status: "OK", Ignored: &ignored}
	for key, r := range rules {
		v := strconv.Itoa(r.Limit)
		result.Conditions = append(result.Conditions, measurement{key, r.Op, v, v, "OK"})
	}
	return result
}

func TestOverallGate(t *testing.T) {
	for _, coverage := range []bool{false, true} {
		rules := gateRules(testConfig(t).Raw["quality"].(map[string]any), coverage)
		result := green(rules)
		if err := result.verify(rules, false); err != nil {
			t.Fatal(err)
		}
		for i, row := range result.Conditions {
			if strings.HasPrefix(row.Key, "new_") {
				t.Fatalf("new code gate %s", row.Key)
			}
			old := result.Conditions[i]
			outside := rules[row.Key].Limit + 1
			if row.Op == "LT" {
				outside -= 2
			}
			for _, bad := range []string{"", "NaN", "-1", strconv.Itoa(outside)} {
				result.Conditions[i].Actual = bad
				if result.verify(rules, false) == nil {
					t.Errorf("%s accepted %q", row.Key, bad)
				}
			}
			result.Conditions[i] = old
			result.Conditions[i].Threshold = "101"
			if result.verify(rules, false) == nil {
				t.Fatal("threshold drift")
			}
			result.Conditions[i] = old
			if row.Key == "coverage" {
				result.Status = "ERROR"
				result.Conditions[i].Status = "ERROR"
				result.Conditions[i].Actual = "50"
				if result.verify(rules, true) != nil || result.verify(rules, false) == nil {
					t.Fatal("canary not distinguished")
				}
				result.Conditions[i] = old
				result.Status = "OK"
			}
		}
		result.Conditions[1] = result.Conditions[0]
		if result.verify(rules, false) == nil {
			t.Fatal("duplicate condition")
		}
		result.Ignored = nil
		if result.verify(rules, false) == nil {
			t.Fatal("missing ignored marker")
		}
	}
}

func TestSourceProof(t *testing.T) {
	files := []string{"src/app.go", "scripts/helper.py", "tests/test_helper.py", "src/app_test.go", "settings.yaml", "Dockerfile"}
	langs := []string{"python", "go", "yaml", "dockerfile"}
	makeRow := func(lang string, total, missed string) component {
		return component{Language: lang, Measures: []struct{ Metric, Value string }{{"lines_to_cover", total}, {"uncovered_lines", missed}, {"ncloc", "2"}}}
	}
	rows := map[string]component{"src/app.go": makeRow("go", "1", "0"), "scripts/helper.py": makeRow("py", "5", "1"), "Dockerfile": {Language: "docker"}}
	hits := map[string]bool{"src/app.go": true}
	if err := verifySources(rows, files, langs, 80, hits); err != nil {
		t.Fatal(err)
	}
	for _, bad := range []component{{}, makeRow("py", "1", "0"), makeRow("go", "2", "1"), makeRow("go", "1", "9"), makeRow("go", "invalid", "0"), {Language: "go"}} {
		rows["src/app.go"] = bad
		if verifySources(rows, files, langs, 80, hits) == nil {
			t.Fatalf("accepted %+v", bad)
		}
	}
	rows["src/app.go"] = makeRow("go", "2", "0")
	hits["missing.go"] = true
	if verifySources(rows, files, langs, 80, hits) == nil {
		t.Fatal("missing coverage mapping")
	}
}

type reply func(*http.Request) string

func (f reply) RoundTrip(req *http.Request) (*http.Response, error) {
	data := f(req)
	code := 200
	if data == "fail" {
		code = 403
	}
	return &http.Response{StatusCode: code, Body: io.NopCloser(strings.NewReader(data))}, nil
}

func mockServer(t *testing.T, f reply) *server {
	t.Helper()
	s, err := connect(localURL, "")
	if err != nil {
		t.Fatal(err)
	}
	s.transport = f
	return s
}

func TestServer(t *testing.T) {
	for _, invalid := range []string{"http://remote.test", "file:///tmp/file", "https://user:pw@example.org", "http://localhost:9000?a=1"} {
		if _, err := connect(invalid, ""); err == nil {
			t.Fatalf("accepted %q", invalid)
		}
	}
	token := rand.Text()
	routes := map[string]string{
		"system/status":               `{"status":"UP"}`,
		"user_tokens/generate":        `{"token":"` + token + `"}`,
		"projects/search":             `{"components":[]}`,
		"qualitygates/list":           `{"qualitygates":[]}`,
		"qualitygates/show":           `{"conditions":[{"id":"a","metric":"new_violations","op":"GT","error":"1"},{"id":"b","metric":"coverage","op":"LT","error":"75"}]}`,
		"qualitygates/get_by_project": `{"qualityGate":{"name":"Factory strict coverage"}}`,
	}
	called := map[string]int{}
	s := mockServer(t, func(r *http.Request) string {
		route := strings.TrimPrefix(r.URL.Path, "/api/")
		called[route]++
		body := routes[route]
		if route == "qualitygates/show" {
			routes[route] = `{"conditions":[{"id":"a","metric":"violations","op":"GT","error":"0"},{"id":"b","metric":"coverage","op":"LT","error":"80"}]}`
		}
		if r.Method == "POST" && body == "" {
			return "{}"
		}
		return body
	})
	t.Setenv("SONAR_BOOTSTRAP_PASSWORD", "test-only")
	t.Setenv("GITHUB_ACTIONS", "")
	if s.bootstrap() == nil {
		t.Fatal("bootstrapped outside Actions")
	}
	t.Setenv("GITHUB_ACTIONS", "true")
	if err := s.ready(); err != nil {
		t.Fatal(err)
	}
	if err := s.bootstrap(); err != nil || s.token != token || os.Getenv("SONAR_BOOTSTRAP_PASSWORD") != "" {
		t.Fatal(err)
	}
	rules := conditions{"violations": {"GT", 0}, "coverage": {"LT", 80}}
	if err := s.configure("project", rules, []string{"go", "python"}); err != nil {
		t.Fatal(err)
	}
	for _, route := range []string{"qualitygates/delete_condition", "qualitygates/update_condition", "qualitygates/create_condition", "qualitygates/select", "projects/create", "qualityprofiles/add_project"} {
		if called[route] == 0 {
			t.Errorf("missing %s", route)
		}
	}
	routes["qualitygates/get_by_project"] = "{}"
	if s.configure("project", rules, nil) == nil {
		t.Fatal("wrong gate selected")
	}
	routes["qualitygates/show"] = `{"conditions":[{"metric":"coverage","error":"oops"}]}`
	if _, _, err := s.rules("gate"); err == nil {
		t.Fatal("malformed conditions")
	}
}

func TestLatestTaskAndSanitizedArtifact(t *testing.T) {
	routes := map[string]string{
		"ce/task":                     `{"task":{"id":"task","componentKey":"p","status":"SUCCESS","analysisId":"analysis"}}`,
		"qualitygates/project_status": `{"projectStatus":{"status":"OK"}}`,
		"project_analyses/search":     `{"analyses":[{"key":"analysis","projectVersion":"head","revision":"head"}]}`,
		"issues/search":               `{"paging":{"total":1},"issues":[{"rule":"go:S1","component":"p:main.go","message":"secret","line":2}]}`,
		"measures/component_tree":     `{"paging":{"pageIndex":1,"pageSize":100,"total":1},"baseComponent":{"key":"p"},"components":[{"path":"app.go","qualifier":"FIL"}]}`,
	}
	s := mockServer(t, func(r *http.Request) string { return routes[strings.TrimPrefix(r.URL.Path, "/api/")] })
	data := []byte("projectKey=p\nserverUrl=" + s.base + "/\nceTaskId=task\n")
	id, result, err := s.readTask(data, "p")
	if err != nil || id != "analysis" || result.Status != "OK" {
		t.Fatal(id, result, err)
	}
	if _, _, err = s.readTask(data, "wrong"); err == nil {
		t.Fatal("changed project")
	}
	if err = s.latest("p", "head", id); err != nil {
		t.Fatal(err)
	}
	if s.latest("p", "old", id) == nil {
		t.Fatal("accepted stale analysis")
	}
	dir := t.TempDir()
	if err = s.writeReport(filepath.Join(dir, "report.json"), "p", "head", result); err != nil {
		t.Fatal(err)
	}
	report, err := readReport(dir, "report.json")
	if err != nil || strings.Contains(string(report), "secret") || !strings.Contains(string(report), "main.go") {
		t.Fatal(err, string(report))
	}
	rows, err := s.components("p")
	if err != nil || rows["app.go"].Path == "" {
		t.Fatal(err)
	}
	if appendComponents(rows, []component{rows["app.go"]}) == nil {
		t.Fatal("accepted duplicate")
	}
	routes["measures/component_tree"] = strings.Replace(routes["measures/component_tree"], `total":1`, `total":9`, 1)
	if _, err = s.components("p"); err == nil {
		t.Fatal("truncated component tree")
	}
	for _, bad := range []string{"fail", "invalid", `{"task":{}}`, `{"task":{"id":"task","componentKey":"p","status":"FAILED"}}`} {
		routes["ce/task"] = bad
		if _, _, err = s.readTask(data, "p"); err == nil {
			t.Fatal("accepted malformed task")
		}
	}
}

func TestScannerMappings(t *testing.T) {
	root := t.TempDir()
	if err := os.Mkdir(filepath.Join(root, "tests"), 0700); err != nil {
		t.Fatal(err)
	}
	opts := scannerOptions(root, map[string][]string{"go": {"src/coverage.out", "test/coverage.out"}, "python": {"coverage.xml"}})
	joined := strings.Join(opts, " ")
	if !strings.Contains(joined, "-Dsonar.tests=tests") || !strings.Contains(joined, "src/coverage.out,test/coverage.out") {
		t.Fatal(opts)
	}
	if verifyYAML("DEBUG 'ci.yml' indexed with language 'yaml'", []string{"ci.yml"}) != nil || verifyYAML("DEBUG 'x.yml' indexed with language 'yaml'", []string{"ci.yml"}) == nil {
		t.Fatal("YAML index")
	}
	q := testConfig(t).Raw["quality"].(map[string]any)
	t.Setenv("SONAR_TOKEN", "")
	if _, err := configuredServer(q, false); err == nil {
		t.Fatal("local review without token")
	}
	if _, err := configuredServer(nil, false); err == nil {
		t.Fatal("missing token name")
	}
}

func TestSonarRefusesInconsistentServer(t *testing.T) {
	s := mockServer(t, func(*http.Request) string { return "fail" })
	if s.post("../other", nil) == nil || s.post("https://remote.test", nil) == nil {
		t.Fatal("accepted a non-API route")
	}
	if s.canary("p", "h", testConfig(t).Raw["quality"].(map[string]any)) == nil {
		t.Fatal("canary ran without a verified project")
	}
	if _, err := s.components("wrong"); err == nil {
		t.Fatal("missing component response")
	}
	if err := s.latest("p", "h", "id"); err == nil {
		t.Fatal("missing analysis")
	}
	if s.writeReport(filepath.Join(t.TempDir(), "report.json"), "p", "h", outcome{}) == nil {
		t.Fatal("published incomplete evidence")
	}
	for _, field := range []string{"bad", "ceTaskId=a\nceTaskId=b"} {
		if _, _, err := s.readTask([]byte(field), "p"); err == nil {
			t.Fatal("accepted ambiguous scanner metadata")
		}
	}
}
