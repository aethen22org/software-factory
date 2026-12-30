package analysis

import (
	"crypto/sha256"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"software-factory/config"
)

func TestBuildCoverageAgainstSeparateTree(t *testing.T) {
	c := testConfig(t)
	root, head := fixture(t, sample())
	t.Chdir(root)
	t.Setenv("FACTORY_EXPECTED_HEAD", head)
	out := filepath.Join(t.TempDir(), "reports")
	if err := Build(c, []string{out}); err != nil {
		t.Fatal(err)
	}
	clean := filepath.Join(t.TempDir(), "clean")
	files, err := Snapshot(root, head, clean)
	if err != nil {
		t.Fatal(err)
	}
	t.Setenv("FACTORY_COVERAGE_DIR", out)
	reports, err := ciReports(root, clean, head, files, 80)
	if err != nil {
		t.Fatal(err)
	}
	hits, err := validatedHits(clean, files, reports, 80)
	if err != nil || !hits["src/value.go"] {
		t.Fatal(err, hits)
	}
	for _, item := range []struct{ dir, want string }{{out, "example.org/fixture/value.go:"}, {clean, "src/value.go:"}} {
		content, err := readReport(item.dir, "src/coverage.out")
		if err != nil || !strings.Contains(string(content), item.want) {
			t.Fatal(err, string(content))
		}
	}
	if _, err = ciReports(root, clean, head, files, 80); err == nil {
		t.Fatal("overwrote prior report")
	}
	if _, err = ciReports(root, clean, "different", files, 80); err == nil {
		t.Fatal("accepted stale report")
	}
	if _, err = Snapshot(root, "wrong", clean); err == nil {
		t.Fatal("accepted wrong checkout")
	}
	if err = config.WriteFile(filepath.Join(root, "settings.yml"), []byte("value: 2\n")); err != nil {
		t.Fatal(err)
	}
	if Checkout(root, head) == nil {
		t.Fatal("accepted dirty tracked files")
	}
	if Sonar(c, nil) == nil || Build(c, []string{out}) == nil {
		t.Fatal("accepted dirty build")
	}
}

func TestRejectMalformedGoEvidence(t *testing.T) {
	root := t.TempDir()
	files := sample()
	paths := []string{"src/go.mod", "src/value.go"}
	for name, body := range files {
		if err := createReport(root, name, []byte(body)); err != nil {
			t.Fatal(err)
		}
	}
	good := "mode: set\nexample.org/fixture/value.go:3.1,3.31 1 1\n"
	for _, bad := range []string{"", "mode: set\n", strings.Replace(good, "set", "other", 1), strings.Replace(good, "fixture", "wrong", 1), strings.Replace(good, "value.go", "missing.go", 1), strings.Replace(good, "3.31", "8.31", 1), strings.Replace(good, "1 1", "1 0", 1)} {
		if _, err := goCoverage(root, "src/coverage.out", []byte(bad), index(paths), map[string]bool{}, true); err == nil {
			t.Fatal("accepted", bad)
		}
	}
	if _, _, err := Measure("go", root, nil, nil); err == nil {
		t.Fatal("missing module")
	}
	if _, _, err := Measure("go", root, append(paths, "src/coverage.out"), nil); err == nil {
		t.Fatal("tracked report")
	}
	if _, _, err := Measure("unknown", root, nil, nil); err == nil {
		t.Fatal("unknown language")
	}
}

func TestRestrictedEnvironment(t *testing.T) {
	for _, key := range []string{"SONAR_TOKEN", "FACTORY_REPO", "GH_TOKEN", "GITHUB_TOKEN", "SONAR_BOOTSTRAP_PASSWORD"} {
		t.Setenv(key, "credential-test")
	}
	t.Setenv("GIT_ALLOW_PROTOCOL", "file")
	env := Env()
	if strings.Contains(strings.Join(env, "\n"), "credential-test") || !slices.Contains(env, "GIT_ALLOW_PROTOCOL=file") {
		t.Fatal("credential/transport isolation failed")
	}
	if Build(config.Config{}, nil) == nil || Sonar(config.Config{}, []string{"bad"}) == nil || LocalSonar(config.Config{}, "", "", nil, nil) == nil {
		t.Fatal("accepted invalid configuration")
	}
}

func TestPythonReport(t *testing.T) {
	root := t.TempDir()
	file := "scripts/app.py"
	if err := createReport(root, file, []byte("value=1\n")); err != nil {
		t.Fatal(err)
	}
	report := `<coverage lines-covered="1" lines-valid="1"><sources><source>` + filepath.Join(root, "scripts") + `</source></sources><packages><package><classes><class filename="app.py"><lines><line number="1" hits="1"/></lines></class></classes></package></packages></coverage>`
	data, value, err := pythonCoverage([]byte(report), root)
	if err != nil || value != 100 || !strings.Contains(string(data), "<source>scripts</source>") {
		t.Fatal(err, value, string(data))
	}
	if err = createReport(root, pythonXML, data); err != nil {
		t.Fatal(err)
	}
	hits, err := validatedHits(root, []string{file}, map[string][]string{"python": {pythonXML}}, 80)
	if err != nil || !hits[file] {
		t.Fatal(err, hits)
	}
	for _, bad := range []string{strings.Replace(string(data), "app.py", "other.py", 1), strings.Replace(string(data), `hits="1"`, `hits="0"`, 1), strings.Replace(string(data), `number="1"`, `number="5"`, 1), "<invalid"} {
		if pythonHits(root, []byte(bad), map[string]bool{file: true}, hits) == nil {
			t.Fatal("accepted invalid Python data")
		}
	}
	if _, _, err = pythonCoverage([]byte(strings.Replace(string(data), ">scripts<", ">..<", 1)), root); err == nil {
		t.Fatal("outside root")
	}
	if _, _, err = Measure("python", root, []string{pythonXML}, nil); err == nil {
		t.Fatal("tracked output")
	}
	if _, err = readReport(root, "../coverage.xml"); err == nil {
		t.Fatal("escaped root")
	}
}

func TestStampedNativeCoverage(t *testing.T) {
	repo := t.TempDir()
	var files []string
	head := strings.Repeat("a", 40)
	for i, mod := range []string{"one", "two"} {
		for _, f := range []string{"package.json", "build.gradle.kts", "src/app.ts", "src/main/kotlin/org/example/App.kt"} {
			files = append(files, mod+"/"+f)
		}
		lcov := fmt.Sprintf("SF:src/app.ts\nLF:10\nLH:%d\nend_of_record\n", 9-i)
		xml := fmt.Sprintf(`<!DOCTYPE report PUBLIC "-//JACOCO//DTD Report 1.1//EN" "report.dtd"><report><package name="org/example"><sourcefile name="App.kt"/></package><counter type="LINE" missed="%d" covered="%d"/></report>`, 1+i, 9-i)
		for rel, data := range map[string]string{"coverage/lcov.info": lcov, "build/reports/jacoco/test/jacoco.xml": xml} {
			if err := createReport(repo, mod+"/"+rel, []byte(data)); err != nil {
				t.Fatal(err)
			}
			stamp := fmt.Sprintf("%s %x\n", head, sha256.Sum256([]byte(data)))
			if err := createReport(repo, mod+"/"+rel+".factory", []byte(stamp)); err != nil {
				t.Fatal(err)
			}
		}
	}
	clean := t.TempDir()
	reports := map[string][]string{}
	t.Setenv("FACTORY_NATIVE_REPORTS", repo)
	if err := includeNative(repo, clean, head, files, []string{"javascript", "kotlin"}, 80, reports); err != nil {
		t.Fatal(err)
	}
	for _, lang := range []string{"javascript", "kotlin"} {
		value, paths, err := Measure(lang, clean, files, reports)
		if err != nil || value != 80 || len(paths) != 2 {
			t.Fatal(err, value, paths)
		}
	}
	data, err := readReport(clean, reports["javascript"][0])
	if err != nil || !strings.Contains(string(data), "SF:one/src/app.ts") {
		t.Fatal(err, string(data))
	}
	if _, err = ImportReports(repo, t.TempDir(), files, "wrong"); err == nil {
		t.Fatal("wrong head")
	}
	files = append(files, "one/sub/package.json", "one/sub/inner.js")
	if _, err = ImportReports(repo, t.TempDir(), files, head); err == nil {
		t.Fatal("missing nested module")
	}
	if err = os.Remove(filepath.Join(repo, "two/coverage/lcov.info.factory")); err != nil {
		t.Fatal(err)
	}
	if _, err = ImportReports(repo, t.TempDir(), files, head); err == nil {
		t.Fatal("missing stamp")
	}
}

func TestRejectMalformedNative(t *testing.T) {
	for _, bad := range []string{"", "SF:a\n", "LF:1\n", "SF:a\nLF:1\nLH:2\nend_of_record\n", "SF:a\nSF:b\n", "SF:a\nLH:1\nLH:2\n", "SF:a\nLF:-1\n"} {
		if _, _, err := lcov([]byte(bad)); err == nil {
			t.Fatal("bad lcov accepted")
		}
	}
	for _, bad := range []string{"<report/>", "<!DOCTYPE not-allowed><report/>", "<!ENTITY x>", "<report>\x00</report>", "<report><counter type=\"LINE\"/><counter type=\"LINE\"/></report>"} {
		if _, _, err := nativeReport("kotlin", []byte(bad)); err == nil {
			t.Fatal("bad XML accepted")
		}
	}
	owners := map[string]string{"one/app.ts": "one", "two/app.ts": "two"}
	for _, name := range []string{"../app.ts", "app.ts", "missing.ts"} {
		if _, err := resolveSource(".", name, owners); err == nil {
			t.Fatal("unsafe or ambiguous", name)
		}
	}
	if _, _, err := Measure("javascript", t.TempDir(), nil, nil); err == nil {
		t.Fatal("missing native coverage")
	}
}

func TestRejectMismatchedCoverage(t *testing.T) {
	root := t.TempDir()
	data := []byte("SF:one/app.ts\nLF:10\nLH:10\nend_of_record\nSF:two/app.ts\nLF:10\nLH:2\nend_of_record\n")
	owners := map[string]string{"one/app.ts": "one", "two/app.ts": "two"}
	if _, _, err := rebaseNative(data, "javascript", ".", owners); err == nil {
		t.Fatal("multi-module aggregate accepted")
	}
	if _, err := verified(root, "report", "head", map[string]bool{"report": true}); err == nil {
		t.Fatal("trusted a tracked report")
	}
	if err := createReport(root, "../escape", nil); err == nil {
		t.Fatal("unsafe report destination")
	}
	if _, err := pythonSource([]string{"one", "two"}, "app.py", map[string]bool{"one/app.py": true, "two/app.py": true}); err == nil {
		t.Fatal("ambiguous source")
	}
	if _, err := pythonSource([]string{"."}, "../escape.py", nil); err == nil {
		t.Fatal("unsafe Python source")
	}
	if _, err := percent(0, 0); err == nil {
		t.Fatal("empty report accepted")
	}
	if _, _, err := Measure("kotlin", root, nil, map[string][]string{"kotlin": {"missing.xml"}}); err == nil {
		t.Fatal("accepted absent report")
	}
}
