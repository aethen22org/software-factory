package analysis

import (
	"crypto/sha256"
	"encoding/xml"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path"
	"path/filepath"
	"strconv"
	"strings"

	"software-factory/policy"
)

func lineCount(row map[string]int64, key, value string) error {
	if _, exists := row[key]; row == nil || exists {
		return errCoverage
	}
	n, err := strconv.ParseUint(value, 10, 31)
	if err != nil {
		return errCoverage
	}
	row[key] = int64(n)
	return nil
}

func lcov(data []byte) (float64, []string, error) {
	var files []string
	var hit, total int64
	var row map[string]int64
	for _, line := range strings.Split(strings.ReplaceAll(string(data), "\r\n", "\n"), "\n") {
		key, value, _ := strings.Cut(line, ":")
		switch key {
		case "SF":
			if row != nil || value == "" {
				return 0, nil, errCoverage
			}
			files = append(files, value)
			row = map[string]int64{}
		case "LF", "LH":
			if err := lineCount(row, key, value); err != nil {
				return 0, nil, err
			}
		case "end_of_record":
			if len(row) != 2 || row["LH"] > row["LF"] {
				return 0, nil, errCoverage
			}
			hit += row["LH"]
			total += row["LF"]
			row = nil
		}
	}
	if row != nil {
		return 0, nil, errCoverage
	}
	value, err := percent(hit, total)
	return value, files, err
}

type counter struct {
	Type    string `xml:"type,attr"`
	Missed  int64  `xml:"missed,attr"`
	Covered int64  `xml:"covered,attr"`
}

type sourceFile struct {
	Name string `xml:"name,attr"`
}
type kotlinPackage struct {
	Name   string       `xml:"name,attr"`
	Java   []sourceFile `xml:"sourcefile"`
	Kotlin []sourceFile `xml:"sourceFile"`
}
type kotlinReport struct {
	XMLName  xml.Name        `xml:"report"`
	Counters []counter       `xml:"counter"`
	Packages []kotlinPackage `xml:"package"`
	Groups   []struct {
		Packages []kotlinPackage `xml:"package"`
	} `xml:"group"`
}

func nativeReport(lang string, data []byte) (float64, []string, error) {
	if lang == "javascript" {
		return lcov(data)
	}
	var report kotlinReport
	if err := decodeXML(data, &report); err != nil {
		return 0, nil, err
	}
	var files []string
	for _, g := range report.Groups {
		report.Packages = append(report.Packages, g.Packages...)
	}
	for _, pkg := range report.Packages {
		for _, source := range append(pkg.Java, pkg.Kotlin...) {
			if source.Name != "" {
				files = append(files, strings.Trim(pkg.Name+"/"+source.Name, "/"))
			}
		}
	}
	var lines *counter
	for _, c := range report.Counters {
		if c.Type == "LINE" {
			if lines != nil {
				return 0, nil, errCoverage
			}
			lines = &c
		}
	}
	if lines == nil {
		return 0, nil, errCoverage
	}
	value, err := percent(lines.Covered, lines.Covered+lines.Missed)
	return value, files, err
}

func isModule(dir, lang string, tracked map[string]bool) bool {
	if lang == "javascript" {
		return tracked[path.Join(dir, "package.json")]
	}
	return tracked[path.Join(dir, "build.gradle")] || tracked[path.Join(dir, "build.gradle.kts")]
}

func modules(files []string, lang string) map[string]string {
	tracked := index(files)
	owners := map[string]string{}
	for _, name := range files {
		if policy.Language(name) != lang || strings.HasSuffix(name, ".gradle.kts") {
			continue
		}
		for dir := path.Dir(name); ; dir = path.Dir(dir) {
			if isModule(dir, lang, tracked) {
				owners[name] = dir
				break
			}
			if dir == "." {
				break
			}
		}
	}
	return owners
}

func resolveSource(module, raw string, owners map[string]string) (string, error) {
	name := strings.ReplaceAll(raw, "\\", "/")
	if !filepath.IsLocal(name) || path.Clean(name) != name {
		return "", errCoverage
	}
	if exact := path.Join(module, name); owners[exact] != "" {
		return exact, nil
	}
	found := ""
	for file := range owners {
		if module != "." && !strings.HasPrefix(file, module+"/") {
			continue
		}
		if strings.HasSuffix(file, "/"+name) {
			if found != "" {
				return "", errCoverage
			}
			found = file
		}
	}
	if found == "" {
		return "", errCoverage
	}
	return found, nil
}

func verified(repo, name, head string, tracked map[string]bool) ([]byte, error) {
	if tracked[name] || tracked[name+".factory"] {
		return nil, errCoverage
	}
	data, err := readReport(repo, name)
	if err != nil {
		return nil, err
	}
	stamp, err := readReport(repo, name+".factory")
	if err != nil || strings.TrimSpace(string(stamp)) != fmt.Sprintf("%s %x", head, sha256.Sum256(data)) {
		return nil, errors.New("coverage report does not match this head and build")
	}
	return data, nil
}

func identify(name string) (string, string) {
	if name == "lcov.info" || strings.HasSuffix("/"+name, "/coverage/lcov.info") {
		return "javascript", path.Dir(path.Dir(name))
	}
	if !strings.HasSuffix(name, ".xml") {
		return "", ""
	}
	if !strings.Contains(name, "/") && (strings.HasPrefix(name, "jacoco") || strings.HasPrefix(name, "kover")) {
		return "kotlin", "."
	}
	for _, prefix := range []string{"jacoco", "kover"} {
		if mod, _, ok := strings.Cut("/"+name, "/build/reports/"+prefix+"/"); ok {
			return "kotlin", path.Clean(strings.TrimPrefix(mod, "/"))
		}
	}
	return "", ""
}

func rebaseNative(data []byte, lang, module string, owners map[string]string) ([]byte, string, error) {
	_, names, err := nativeReport(lang, data)
	if err != nil || len(names) == 0 {
		return nil, "", errCoverage
	}
	relative := map[string]string{}
	measured := ""
	for _, name := range names {
		source, err := resolveSource(module, name, owners)
		if err != nil {
			return nil, "", err
		}
		if measured != "" && owners[source] != measured {
			return nil, "", errCoverage
		}
		measured = owners[source]
		relative[name] = source
	}
	if lang == "javascript" {
		lines := strings.Split(strings.ReplaceAll(string(data), "\r\n", "\n"), "\n")
		for i, line := range lines {
			if value, ok := strings.CutPrefix(line, "SF:"); ok {
				lines[i] = "SF:" + relative[value]
			}
		}
		data = []byte(strings.Join(lines, "\n"))
	}
	return data, measured, nil
}

// ImportReports requires one measured module per report, and rejects partial
// aggregate coverage when a tracked module has no stamped native build output.
func ImportReports(repo, root string, files []string, head string) (map[string][]string, error) {
	if err := os.MkdirAll(root, 0700); err != nil {
		return nil, err
	}
	tracked := index(files)
	owners := map[string]map[string]string{"javascript": modules(files, "javascript"), "kotlin": modules(files, "kotlin")}
	result := map[string][]string{}
	seen := map[string]bool{}
	dir, err := os.OpenRoot(repo)
	if err != nil {
		return nil, err
	}
	defer dir.Close()
	err = fs.WalkDir(dir.FS(), ".", func(name string, e fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		if e.IsDir() {
			if e.Name() == ".git" || e.Name() == "node_modules" || e.Name() == "coverage-import" {
				return filepath.SkipDir
			}
			return nil
		}
		lang, module := identify(name)
		if lang == "" {
			return nil
		}
		data, err := verified(repo, name, head, tracked)
		if err != nil {
			return err
		}
		data, measured, err := rebaseNative(data, lang, module, owners[lang])
		if err != nil {
			return err
		}
		dest := path.Join("coverage-import", lang, name)
		if err = createReport(root, dest, data); err != nil {
			return err
		}
		seen[lang+"/"+measured] = true
		result[lang] = append(result[lang], dest)
		return nil
	})
	if err != nil {
		return nil, err
	}
	for lang := range result {
		for _, module := range owners[lang] {
			if !seen[lang+"/"+module] {
				return nil, fmt.Errorf("missing %s module coverage", lang)
			}
		}
	}
	return result, nil
}
