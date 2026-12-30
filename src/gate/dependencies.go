package gate

import (
	"io/fs"
	"os"
	"path"
	"regexp"
	"strings"
)

var (
	inventory  = regexp.MustCompile(`(?m)^Scanned (.+) file and found [0-9]+ packages?\s*$`)
	skipped    = regexp.MustCompile(`(?im)^(?:error|failed|skipped|could not|unable to)\b`)
	pin        = regexp.MustCompile(`^([A-Za-z0-9._-]+)\s*==\s*([0-9]+(?:\.[0-9]+)*)$`)
	separators = regexp.MustCompile("[-_.]+")
)

func pkg(name, version string) string {
	return separators.ReplaceAllString(strings.ToLower(name), "-") + "==" + version
}
func (e *evidence) verifyPins(file string, covered map[string]bool) error {
	if !requirements(file) {
		return nil
	}
	b, err := fs.ReadFile(os.DirFS(e.root), file)
	if err != nil {
		return err
	}
	for _, line := range strings.Split(strings.TrimPrefix(string(b), "\ufeff"), "\n") {
		text, _, _ := strings.Cut(line, "#")
		if m := pin.FindStringSubmatch(strings.TrimSpace(text)); m != nil && !covered[pkg(m[1], m[2])] {
			return errScan
		}
	}
	return nil
}
func (e *evidence) checkModules() {
	types := map[string]string{"package.json": "javascript", "build.gradle": "kotlin", "build.gradle.kts": "kotlin", "pyproject.toml": "python"}
	for _, file := range e.files {
		lang := types[path.Base(file)]
		if lang == "" {
			continue
		}
		found := false
		for f := range e.seen {
			if manifest(f) == lang && (path.Dir(f) == path.Dir(file) || lang == "kotlin" && f == path.Join(path.Dir(file), "gradle/verification-metadata.xml")) {
				found = true
				break
			}
		}
		if !found {
			delete(e.langs, lang)
		}
	}
}
func (e *evidence) dependencies(c command, data object, stderr string) error {
	covered := map[string]bool{}
	if e.tool == "pip-audit" {
		if err := e.audit(c, data, covered); err != nil {
			return err
		}
		e.langs["python"] = true
	} else {
		matches := inventory.FindAllStringSubmatch(stderr, -1)
		if len(matches) != 1 || e.relative("", matches[0][1]) != c.manifest || skipped.MatchString(stderr) {
			return errScan
		}
		results, err := rows(data, "results", true)
		if err != nil {
			return err
		}
		for _, src := range results {
			if err = e.osv(c, src, covered); err != nil {
				return err
			}
		}
		e.langs[manifest(c.manifest)] = true
		e.seen[c.manifest] = true
	}
	return e.verifyPins(c.manifest, covered)
}
func (e *evidence) audit(c command, data object, covered map[string]bool) error {
	deps, err := rows(data, "dependencies", false)
	if err != nil {
		return err
	}
	for _, d := range deps {
		name, version := str(d["name"]), str(d["version"])
		if name == "" || version == "" || str(d["skip_reason"]) != "" {
			return errScan
		}
		covered[pkg(name, version)] = true
		vulns, err := rows(d, "vulns", false)
		if err != nil {
			return err
		}
		for _, v := range vulns {
			if err = e.add(str(v["id"]), c.manifest, []string{name, version}, object{"package": name, "version": version}); err != nil {
				return err
			}
		}
	}
	return nil
}
func (e *evidence) osv(c command, src object, covered map[string]bool) error {
	source := obj(src["source"])
	file := e.relative("", str(source["path"]))
	packages, err := rows(src, "packages", false)
	if err != nil {
		return err
	}
	for _, p := range packages {
		info := obj(p["package"])
		name, version := str(info["name"]), str(info["version"])
		if file == c.manifest && source["type"] == "lockfile" && info["ecosystem"] == "PyPI" {
			covered[pkg(name, version)] = true
		}
		if _, ok := p["vulnerabilities"]; !ok {
			continue
		}
		vulns, err := rows(p, "vulnerabilities", false)
		if err != nil {
			return err
		}
		for _, v := range vulns {
			if err = e.add(str(v["id"]), file, info, object{"package": name, "version": version}); err != nil {
				return err
			}
		}
	}
	return nil
}
