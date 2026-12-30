package install

import (
	"errors"
	"fmt"
	"io/fs"
	"maps"
	"os"
	"path/filepath"
	"slices"
	"strings"

	"software-factory/config"
)

const (
	protected   = "DESTINATION-PROTECTED "
	rootRuntime = "runtime"
	rootScripts = "scripts"
	runtimeDir  = "runtime/software-factory"
	scriptsKey  = "runtime_scripts"
	template    = ".env.example"
	legacySkill = "skills/software-factory"
)

func keys[V any](data map[string]V) []string { return slices.Sorted(maps.Keys(data)) }

func junk(name string) bool {
	for part := range strings.SplitSeq(name, "/") {
		if part == ".git" || part == "__pycache__" {
			return true
		}
	}
	return false
}

func validName(name string) bool {
	if name == "." || !fs.ValidPath(name) || !filepath.IsLocal(filepath.FromSlash(name)) || strings.ContainsAny(name, "\\:\r\n\t") {
		return false
	}
	for part := range strings.SplitSeq(name, "/") {
		if strings.EqualFold(part, ".env") || strings.HasSuffix(part, ".") || strings.HasSuffix(part, " ") {
			return false
		}
	}
	return true
}

// Walk every component before reading or copying. A symlink, junction,
// hard link or incompatible existing type invalidates the destination.
func safePath(root, path string, file bool) bool {
	if !filepath.IsAbs(root) || !filepath.IsAbs(path) || config.Redirected(root) {
		return false
	}
	rel, err := filepath.Rel(root, path)
	if err != nil || !validName(filepath.ToSlash(rel)) {
		return false
	}
	current := root
	for component := range strings.SplitSeq(rel, string(filepath.Separator)) {
		current = filepath.Join(current, component)
		if config.Redirected(current) {
			return false
		}
		stat, err := os.Lstat(current)
		if os.IsNotExist(err) {
			continue
		}
		if err != nil {
			return false
		}
		if file && config.Canonical(current) == config.Canonical(path) {
			return stat.Mode().IsRegular()
		} else if !stat.IsDir() {
			return false
		}
	}
	return true
}

func permitted(home, path string, file, grant bool) bool {
	if !safePath(home, path, file) {
		return false
	}
	rel, err := filepath.Rel(config.Canonical(home), config.Canonical(path))
	if err != nil {
		return false
	}
	rel = filepath.ToSlash(rel)
	first, _, _ := strings.Cut(rel, "/")
	switch first {
	case configFile, ".env", "cron":
		return false
	case rootRuntime:
		if !grant || rel == runtimeDir+"/bin" || strings.HasPrefix(rel, runtimeDir+"/bin/") {
			return false
		}
		return (!file && rel == runtimeDir) || strings.HasPrefix(rel, runtimeDir+"/")
	}
	return true
}

func authority(cfg config.Config) string {
	if config.WorkerContext(cfg) {
		return "worker"
	}
	if os.Getenv("FACTORY_ORCHESTRATOR") == "1" {
		return "orchestrator"
	}
	if os.Getenv("FACTORY_AUDIT") == "1" {
		return "audit"
	}
	return "unprivileged"
}

func validateProgress(cfg config.Config) error {
	path := cfg.Progress
	if !filepath.IsAbs(path) || config.Within(cfg.Home, path) || strings.EqualFold(filepath.Base(path), ".env") || config.Redirected(path) {
		return errors.New("DESTINATION-PROTECTED progress")
	}
	for dir := filepath.Dir(path); ; dir = filepath.Dir(dir) {
		if config.Redirected(dir) {
			return errors.New("redirected progress path")
		}
		if dir == filepath.Dir(dir) {
			break
		}
	}
	return nil
}

func surface(cfg config.Config, field string) (map[string]string, error) {
	declared, _ := cfg.Raw[field].(object)
	mappings := map[string]string{}
	for prefix, target := range declared {
		key, ok := target.(string)
		if !ok || !validName(prefix) || junk(prefix) || cfg.Paths[key] == "" {
			return nil, fmt.Errorf("invalid %s declaration %s, expected a valid paths key", field, prefix)
		}
		mappings[prefix] = cfg.Paths[key]
		if field == "assert_surface" {
			mappings[prefix] = key
		}
	}
	if len(mappings) == 0 && field == "sync_surface" {
		mappings[rootScripts] = cfg.Paths[scriptsKey]
		mappings[legacySkill] = cfg.Paths["skill_dir"]
	}
	return mappings, nil
}

func prefixFor(name string, surface map[string]string) string {
	best := ""
	for prefix := range surface {
		if len(prefix) > len(best) && (name == prefix || strings.HasPrefix(name, prefix+"/")) {
			best = prefix
		}
	}
	return best
}

type destination struct{ source, path string }
type plan struct {
	files           map[string]destination
	roots           map[string][]string
	users           map[string][]string
	retire          map[string]string
	pending         map[string]string
	blockers, empty []string
}

func (p *plan) register(prefix, name, path string) {
	key := config.Canonical(path)
	if prior, ok := p.files[key]; ok {
		p.blockers = append(p.blockers, protected+prefix+" (also "+prior.source+")")
		return
	}
	p.files[key] = destination{name, path}
}

func (p *plan) checkParents(path string) {
	for parent := path; parent != filepath.Dir(parent); parent = filepath.Dir(parent) {
		if other, found := p.files[parent]; found {
			p.blockers = append(p.blockers, protected+other.source+" (directory collision)")
			return
		}
	}
}

func inventory(cfg config.Config, sources map[string]string, blobs map[string][]byte, tracked []string) *plan {
	p := &plan{files: map[string]destination{}, roots: map[string][]string{}, users: map[string][]string{}, retire: map[string]string{}, pending: map[string]string{}}
	home := cfg.Home
	runtime := filepath.Join(home, filepath.FromSlash(runtimeDir))
	grant := config.Canonical(sources[rootRuntime]) == config.Canonical(runtime)
	p.collectRoots(home, grant, sources, blobs)
	markerPath := filepath.Join(cfg.Paths[scriptsKey], marker)
	if permitted(home, markerPath, true, false) {
		p.register(marker, marker, markerPath)
	} else {
		p.blockers = append(p.blockers, "DESTINATION-PROTECTED marker")
	}
	p.collectFiles(home, grant, sources, blobs, p.allNames(blobs, tracked))
	slices.Sort(p.empty)
	for path := range p.files {
		p.checkParents(filepath.Dir(path))
	}
	for root := range p.roots {
		p.checkParents(root)
	}
	return p
}

func (p *plan) collectRoots(home string, grant bool, sources map[string]string, blobs map[string][]byte) {
	for _, prefix := range keys(sources) {
		path := sources[prefix]
		_, file := blobs[prefix]
		if !permitted(home, path, file, grant || prefix == template) {
			p.blockers = append(p.blockers, protected+prefix)
			continue
		}
		if !file {
			root := config.Canonical(path)
			p.roots[root] = append(p.roots[root], prefix)
		}
	}
}
func (p *plan) allNames(blobs map[string][]byte, tracked []string) map[string]bool {
	names := map[string]bool{}
	for name := range blobs {
		names[name] = true
	}
	for _, name := range tracked {
		if !names[name] {
			p.blockers = append(p.blockers, "MISSING-IN-DEFAULT "+name)
			names[name] = true
		}
	}

	return names
}
func (p *plan) collectFiles(home string, grant bool, sources map[string]string, blobs map[string][]byte, names map[string]bool) {
	matched := map[string]bool{}
	for _, name := range keys(names) {
		prefix := prefixFor(name, sources)
		if prefix == "" {
			continue
		}
		matched[prefix] = true
		path := sources[prefix]
		if name != prefix {
			path = filepath.Join(path, filepath.FromSlash(strings.TrimPrefix(name, prefix+"/")))
		}
		if !validName(name) || !permitted(home, path, true, grant || prefix == template) {
			p.blockers = append(p.blockers, protected+prefix+" "+name)
			continue
		}
		p.register(prefix, name, path)
		p.checkTracked(name, path, blobs)
	}
	for prefix := range sources {
		if !matched[prefix] {
			p.empty = append(p.empty, prefix)
		}
	}

}
func (p *plan) checkTracked(name, path string, blobs map[string][]byte) {
	if _, merged := blobs[name]; !merged {
		if _, err := os.Lstat(path); err == nil {
			p.blockers = append(p.blockers, "STRAY-RUNTIME "+name)
		}
	}
}

func walk(root string, visit func(string, string)) error {
	if _, err := os.Lstat(root); os.IsNotExist(err) {
		return nil
	}
	return filepath.WalkDir(root, func(path string, d fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		if d.IsDir() {
			if junk(d.Name()) || config.Redirected(path) {
				return filepath.SkipDir
			}
			return nil
		}
		if !d.Type().IsRegular() || config.Redirected(path) {
			return nil
		}
		rel, err := filepath.Rel(root, path)
		if err != nil {
			return err
		}
		visit(filepath.ToSlash(rel), path)
		return nil
	})
}

func (p *plan) legacy(cfg config.Config, root, rel, path string, prefixes []string, ownedDirs map[string]bool) bool {
	dir := filepath.ToSlash(filepath.Dir(rel))
	if dir == "." && root == config.Canonical(filepath.Join(cfg.Home, rootScripts)) && strings.HasSuffix(rel, ".py") {
		p.pending[rootScripts+"/"+rel] = path
		return true
	}
	if config.Canonical(path) == config.Canonical(filepath.Join(cfg.Home, strataHelper)) {
		p.pending[strataHelper] = path
		return true
	}
	for _, prefix := range prefixes {
		if prefix != rootScripts && prefix != legacySkill {
			continue
		}
		if (dir == "." || ownedDirs[prefix+"/"+dir]) && (strings.HasSuffix(rel, ".py") || strings.HasSuffix(rel, ".md")) {
			p.pending[prefix+"/"+rel] = path
			return true
		}
	}

	return false
}

func (p *plan) ownership(cfg config.Config, blobs map[string][]byte, binary string) error {
	known := map[string]bool{config.Canonical(binary): true}
	for path := range p.files {
		known[path] = true
	}
	ownedDirs := map[string]bool{}
	for name := range blobs {
		ownedDirs[filepath.ToSlash(filepath.Dir(name))] = true
	}
	roots := keys(p.roots)
	slices.Reverse(roots)
	for _, root := range roots {
		prefixes := p.roots[root]
		err := walk(root, func(rel, path string) {
			if known[config.Canonical(path)] {
				return
			}
			known[config.Canonical(path)] = true
			if p.legacy(cfg, root, rel, path, prefixes, ownedDirs) {
				return
			}
			group, _, _ := strings.Cut(rel, "/")
			key := prefixes[0] + "/" + group
			p.users[key] = append(p.users[key], prefixes[0]+"/"+rel)
		})
		if err != nil {
			return err
		}
	}
	return p.classifyLegacy(cfg)
}
