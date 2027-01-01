package analysis

import (
	"crypto/rand"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"testing"

	"software-factory/config"
)

// A hard link back to this test binary implements the scanner's file protocol.
// A real scanner and server are tested separately by TestDisposableSonar.
func TestMain(m *testing.M) {
	if strings.TrimSuffix(filepath.Base(os.Args[0]), ".exe") == "npm" {
		fakeNPM()
		return
	}
	if strings.TrimSuffix(filepath.Base(os.Args[0]), ".exe") != "sonar-scanner" {
		os.Exit(m.Run())
	}
	fields := map[string]string{}
	for _, arg := range os.Args[1:] {
		key, value, _ := strings.Cut(arg, "=")
		fields[key] = value
	}
	if os.Getenv("SONAR_TOKEN") == "" || os.Getenv("GH_TOKEN") != "" {
		os.Exit(1)
	}
	report := "projectKey=" + fields["-Dsonar.projectKey"] + "\nserverUrl=" + fields["-Dsonar.host.url"] + "\nceTaskId=task\n"
	if config.WriteFile(fields["-Dsonar.scanner.metadataFilePath"], []byte(report)) != nil {
		os.Exit(2)
	}
	fmt.Println("DEBUG 'ci.yml' indexed with language 'yaml'")
	os.Exit(0)
}

func TestLocalScan(t *testing.T) {
	cfg := testConfig(t)
	q := cfg.Raw["quality"].(map[string]any)
	rules := gateRules(q, false)
	root, head := fixture(t, map[string]string{"ci.yml": "value: 1\n"})
	exe, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	bin := t.TempDir()
	name := "sonar-scanner"
	if runtime.GOOS == "windows" {
		name += ".exe"
	}
	if err = os.Link(exe, filepath.Join(bin, name)); err != nil {
		t.Skip(err)
	}
	t.Setenv("PATH", bin+string(os.PathListSeparator)+os.Getenv("PATH"))
	token := rand.Text()
	t.Setenv("SONAR_TOKEN", token)
	t.Setenv("GH_TOKEN", rand.Text())
	var conditions []params
	for key, r := range rules {
		conditions = append(conditions, params{"metric": key, "id": "id-" + key, "op": r.Op, "error": fmt.Sprint(r.Limit)})
	}
	var project string
	service := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer "+token {
			w.WriteHeader(403)
			return
		}
		switch r.URL.Path {
		case "/api/system/status":
			_, _ = fmt.Fprint(w, `{"status":"UP"}`)
		case "/api/projects/search":
			project = r.URL.Query().Get("projects")
			_, _ = fmt.Fprint(w, `{"components":[]}`)
		case "/api/qualitygates/list":
			_, _ = fmt.Fprint(w, `{"qualitygates":[]}`)
		case "/api/qualitygates/show":
			_ = json.NewEncoder(w).Encode(map[string]any{"conditions": conditions})
		case "/api/qualitygates/get_by_project":
			_, _ = fmt.Fprint(w, `{"qualityGate":{"name":"Factory strict IaC"}}`)
		case "/api/ce/task":
			_, _ = fmt.Fprintf(w, `{"task":{"id":"task","componentKey":"%s","status":"SUCCESS","analysisId":"analysis"}}`, project)
		case "/api/qualitygates/project_status":
			_ = json.NewEncoder(w).Encode(map[string]any{"projectStatus": green(rules)})
		case "/api/project_analyses/search":
			_, _ = fmt.Fprintf(w, `{"analyses":[{"key":"analysis","projectVersion":"%s"}]}`, head)
		case "/api/measures/component_tree":
			_, _ = fmt.Fprintf(w, `{"paging":{"pageIndex":1,"pageSize":100,"total":0},"baseComponent":{"key":"%s"},"components":[]}`, project)
		default:
			if r.Method != "POST" {
				w.WriteHeader(400)
			}
		}
	}))
	defer service.Close()
	q["sonar_url"] = service.URL
	if err = LocalSonar(cfg, root, head, []string{"ci.yml"}, nil); err != nil {
		t.Fatal(err)
	}
}

func TestPythonDiscovery(t *testing.T) {
	if _, err := exec.LookPath("coverage"); err != nil {
		t.Skip("requires runner Python toolchain")
	}
	for _, scope := range []string{"scripts", "src/pilot/bridge"} {
		module := scope + "/hermes_review.py"
		root, head := fixture(t, map[string]string{
			module:                 "def value():\n    return 42\n",
			"tests/test_sample.py": fmt.Sprintf("import runpy, unittest\nclass TestCase(unittest.TestCase):\n    def test_value(self):\n        self.assertEqual(runpy.run_path(%q)['value'](), 42)\n", module),
		})
		files, err := tracked(root)
		if err != nil {
			t.Fatal(err)
		}
		value, paths, err := Measure("python", root, files, nil)
		if err != nil || value != 100 {
			t.Fatal(value, err)
		}
		hits, err := validatedHits(root, files, map[string][]string{"python": paths}, 80)
		if err != nil || !hits[module] {
			t.Fatal(hits, err)
		}
		if err = Checkout(root, head); err != nil {
			t.Fatal(err)
		}
	}
}
