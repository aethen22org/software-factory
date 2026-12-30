package analysis

import (
	"bytes"
	"encoding/xml"
	"errors"
	"fmt"
	"io"
	"os"
	"path"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"unicode/utf8"

	"software-factory/config"
)

const pythonXML = "coverage.xml"

var errCoverage = errors.New("invalid or inconsistent coverage evidence")

func percent(hit, total int64) (float64, error) {
	if hit < 0 || hit > total || total <= 0 {
		return 0, errCoverage
	}
	return 100 * float64(hit) / float64(total), nil
}

func decodeXML(data []byte, v any) error {
	data = bytes.TrimPrefix(data, []byte{0xef, 0xbb, 0xbf})
	data = bytes.Replace(data, []byte(`<!DOCTYPE report PUBLIC "-//JACOCO//DTD Report 1.1//EN" "report.dtd">`), nil, 1)
	if !utf8.Valid(data) || bytes.Contains(data, []byte("<!ENTITY")) || bytes.Contains(data, []byte("<!DOCTYPE")) || bytes.IndexByte(data, 0) >= 0 {
		return errCoverage
	}
	if len(data) > 64<<20 {
		return errCoverage
	}
	decoder := xml.NewDecoder(io.LimitReader(bytes.NewReader(data), 64<<20))
	decoder.Strict = true
	return decoder.Decode(v)
}

type pythonReport struct {
	XMLName xml.Name `xml:"coverage"`
	Hit     int64    `xml:"lines-covered,attr"`
	Total   int64    `xml:"lines-valid,attr"`
	Sources []string `xml:"sources>source"`
	Classes []struct {
		Name  string `xml:"filename,attr"`
		Lines []struct {
			Number int    `xml:"number,attr"`
			Hits   *int64 `xml:"hits,attr"`
		} `xml:"lines>line"`
	} `xml:"packages>package>classes>class"`
}

func sourceRoot(root, source string) (string, error) {
	if !filepath.IsAbs(source) {
		source = filepath.Join(root, source)
	}
	rel, err := filepath.Rel(root, source)
	if err != nil || !filepath.IsLocal(rel) {
		return "", errCoverage
	}
	return filepath.ToSlash(rel), nil
}

func sourceTag(name string) []byte {
	var buf bytes.Buffer
	buf.WriteString("<source>")
	_ = xml.EscapeText(&buf, []byte(name))
	buf.WriteString("</source>")
	return buf.Bytes()
}

// Rebase coverage.py's absolute source roots without changing filenames, lines or branch evidence.
func pythonCoverage(data []byte, root string) ([]byte, float64, error) {
	var r pythonReport
	if err := decodeXML(data, &r); err != nil {
		return nil, 0, err
	}
	for _, source := range r.Sources {
		relative, err := sourceRoot(root, source)
		if err != nil {
			return nil, 0, err
		}
		data = bytes.ReplaceAll(data, sourceTag(source), sourceTag(relative))
	}
	value, err := percent(r.Hit, r.Total)
	return data, value, err
}

func linesIn(root, file string) (int, error) {
	dir, err := os.OpenRoot(root)
	if err != nil {
		return 0, err
	}
	defer dir.Close()
	data, err := dir.ReadFile(file)
	if err != nil {
		return 0, err
	}
	return bytes.Count(bytes.TrimSuffix(data, []byte("\n")), []byte("\n")) + 1, nil
}

func pythonSource(roots []string, name string, tracked map[string]bool) (string, error) {
	name = strings.ReplaceAll(name, "\\", "/")
	if !strings.HasSuffix(name, ".py") || !filepath.IsLocal(name) {
		return "", errCoverage
	}
	var found string
	for _, root := range roots {
		candidate := path.Join(root, name)
		if !tracked[candidate] {
			continue
		}
		if found != "" && found != candidate {
			return "", errCoverage
		}
		found = candidate
	}
	if found == "" {
		return "", errCoverage
	}
	return found, nil
}

func pythonHits(root string, data []byte, tracked, hits map[string]bool) error {
	var report pythonReport
	if err := decodeXML(data, &report); err != nil {
		return err
	}
	var hit, total int64
	seen := map[string]bool{}
	for _, class := range report.Classes {
		file, err := pythonSource(report.Sources, class.Name, tracked)
		if err != nil {
			return err
		}
		size, err := linesIn(root, file)
		if err != nil {
			return err
		}
		for _, line := range class.Lines {
			key := fmt.Sprintf("%s:%d", file, line.Number)
			if seen[key] || line.Number < 1 || line.Number > size || line.Hits == nil || *line.Hits < 0 {
				return errCoverage
			}
			seen[key] = true
			total++
			if *line.Hits > 0 {
				hits[file] = true
				hit++
			}
		}
	}
	if total == 0 || hit != report.Hit || total != report.Total {
		return errCoverage
	}
	return nil
}

var moduleName = regexp.MustCompile(`(?m)^module\s+(\S+)`)
var goBlock = regexp.MustCompile(`^(.+\.go):([0-9]+)\.[0-9]+,([0-9]+)\.[0-9]+ ([0-9]+) ([0-9]+)$`)

type profile struct {
	dir, module, root string
	tracked, hits     map[string]bool
	sizes             map[string]int
	total, covered    int64
}

func (p *profile) block(line string) (string, error) {
	match := goBlock.FindStringSubmatch(line)
	if match == nil || !strings.HasPrefix(match[1], p.module+"/") || strings.HasSuffix(match[1], "_test.go") {
		return "", errCoverage
	}
	name := strings.TrimPrefix(match[1], p.module+"/")
	file := path.Join(p.dir, name)
	if !filepath.IsLocal(name) || path.Clean(name) != name || !p.tracked[file] {
		return "", errCoverage
	}
	if _, ok := p.sizes[file]; !ok {
		size, err := linesIn(p.root, file)
		if err != nil {
			return "", err
		}
		p.sizes[file] = size
	}
	var values [4]int
	for i, s := range match[2:] {
		n, err := strconv.Atoi(s)
		if err != nil {
			return "", errCoverage
		}
		values[i] = n
	}
	if values[0] < 1 || values[0] > values[1] || values[1] > p.sizes[file] || values[2] > 1<<30 {
		return "", errCoverage
	}
	p.total += int64(values[2])
	if values[2] > 0 && values[3] > 0 {
		p.covered += int64(values[2])
		p.hits[file] = true
	}
	return file + line[len(match[1]):], nil
}

// Preserve the module-relative build artifact. Only the analysis copy uses Sonar paths.
func goCoverage(root, report string, data []byte, tracked, hits map[string]bool, rebase bool) (float64, error) {
	dir := path.Dir(report)
	manifest, err := readReport(root, path.Join(dir, "go.mod"))
	if err != nil {
		return 0, err
	}
	module := moduleName.FindAllSubmatch(manifest, -1)
	rows := strings.Split(strings.TrimSuffix(strings.ReplaceAll(string(data), "\r\n", "\n"), "\n"), "\n")
	if len(module) != 1 || (rows[0] != "mode: set" && rows[0] != "mode: count" && rows[0] != "mode: atomic") {
		return 0, errCoverage
	}
	p := profile{root: root, dir: dir, module: string(module[0][1]), tracked: tracked, hits: hits, sizes: map[string]int{}}
	for i := 1; i < len(rows); i++ {
		rows[i], err = p.block(rows[i])
		if err != nil {
			return 0, err
		}
	}
	if rebase {
		if p.covered == 0 {
			return 0, errCoverage
		}
		if err = config.WriteFile(filepath.Join(root, report), []byte(strings.Join(rows, "\n")+"\n")); err != nil {
			return 0, err
		}
	}
	return percent(p.covered, p.total)
}
