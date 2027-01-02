package install

import (
	"bytes"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"maps"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"

	"go.yaml.in/yaml/v3"

	"software-factory/config"
	"software-factory/progress"
	"software-factory/version"
)

type result struct {
	*plan
	sha               string
	details           map[string]string
	diagnostics, live []string
	updates           map[string][]byte
}

type options struct {
	check, paths, dry, preserve, restore, stopped bool
	ping, setupRepo, qualityRef                   string
}

func parse(args []string) (options, error) {
	var o options
	fs := flag.NewFlagSet("sync-runtime", flag.ContinueOnError)
	fs.BoolVar(&o.check, "check", false, "compare only")
	fs.BoolVar(&o.paths, "user-paths", false, "include local file grouping")
	fs.BoolVar(&o.dry, "dry-run", false, "preview without writing")
	fs.StringVar(&o.ping, "ping", "", "issue for owner decisions")
	fs.StringVar(&o.setupRepo, "setup-repo", "", "bootstrap one public organization repository instead of syncing Hermes")
	fs.StringVar(&o.qualityRef, "quality-ref", "", "verify the approved quality caller at this commit and require its check on main")
	fs.BoolVar(&o.preserve, "preserve-untracked", false, "preserve legacy logs and specs")
	fs.BoolVar(&o.restore, "restore-untracked", false, "restore legacy logs and specs")
	fs.BoolVar(&o.stopped, "writers-stopped", false, "confirm legacy writers stopped")
	if err := fs.Parse(args); err != nil {
		return o, err
	}
	if fs.NArg() > 0 {
		return o, errors.New("sync-runtime accepts flags only")
	}
	empty := false
	fs.Visit(func(f *flag.Flag) { empty = empty || f.Value.String() == "" })
	if empty {
		return o, errors.New("empty sync option")
	}
	if err := o.validateSetup(); err != nil {
		return o, err
	}
	if o.ping != "" && !issue.MatchString(o.ping) {
		return o, errors.New("--ping needs owner/repo#issue")
	}
	o.check = o.check || o.dry || o.paths || o.ping != ""
	if o.stopped || o.restore || o.preserve {
		if !o.stopped || o.restore == o.preserve || o.check || len(args) != 2 {
			return o, errors.New("confirm --writers-stopped and exactly one migration action")
		}
	}
	return o, nil
}

func approved(cfg config.Config, blob []byte, check bool) error {
	var merged object
	if err := yaml.Unmarshal(blob, &merged); err != nil || (merged["owners"] == nil && merged["gate_owner"] == nil) {
		return errors.New("default branch has no factory configuration")
	}
	if !check {
		for _, key := range []string{"sync_surface", "assert_surface", "paths", "local_root", "default_branch", "owners", "working_labels", "repository_labels", "ci_repositories", "new_repo_ci_release"} {
			if !reflect.DeepEqual(cfg.Raw[key], merged[key]) {
				return fmt.Errorf("unmerged %s declaration, nothing copied", key)
			}
		}
	}
	return nil
}

func mappings(cfg config.Config) (map[string]string, map[string]string, error) {
	sources, err := surface(cfg, "sync_surface")
	if err != nil {
		return nil, nil, err
	}
	live, err := surface(cfg, "assert_surface")
	return sources, live, err
}

func load(cfg config.Config, check, canAudit bool) (*result, error) {
	repo := repository(cfg.Root)
	sha, diagnostics, err := repo.source(cfg, check)
	if err != nil {
		return nil, err
	}
	sources, live, err := mappings(cfg)
	if err != nil {
		return nil, err
	}
	prefixes := keys(sources)
	objects, err := repo.tree(sha, append(append(slices.Clone(prefixes), configFile), keys(live)...)...)
	if err != nil {
		return nil, err
	}
	blobs, err := repo.blobs(objects)
	if err != nil {
		return nil, err
	}
	if err = approved(cfg, blobs[configFile], check); err != nil {
		return nil, err
	}
	tracked, err := repo.tracked(prefixes)
	if err != nil {
		return nil, err
	}
	defs := assertions(cfg, live, blobs, canAudit)
	configData := blobs[configFile]
	delete(blobs, configFile)
	p := inventory(cfg, sources, blobs, tracked)
	binaryName := "bin/" + version.Binary()
	binaryPath := filepath.Join(cfg.Home, filepath.FromSlash(runtimeDir), filepath.FromSlash(binaryName))
	if !safePath(cfg.Home, binaryPath, true) {
		p.blockers = append(p.blockers, "DESTINATION-PROTECTED "+binaryName)
	} else {
		p.register(binaryName, binaryName, binaryPath)
	}
	if err = p.ownership(cfg, blobs, binaryPath); err != nil {
		return nil, err
	}
	slices.Sort(p.blockers)
	if !check && len(p.blockers) > 0 {
		return nil, errors.New(strings.Join(p.blockers, "\n"))
	}
	binary, err := releaseBinary(cfg)
	if err != nil {
		return nil, fmt.Errorf("build the release in bin before syncing: %w", err)
	}
	blobs[binaryName] = binary
	blobs[marker] = configData
	r := &result{plan: p, sha: sha, diagnostics: diagnostics, live: defs, details: map[string]string{}, updates: map[string][]byte{}}
	if err = r.compare(blobs, binaryName); err != nil {
		return nil, err
	}
	return r, nil
}

func (r *result) compare(blobs map[string][]byte, binaryName string) error {
	for _, file := range r.files {
		name, path := file.source, file.path
		data, ok := blobs[name]
		if !ok {
			continue
		}
		have, err := os.ReadFile(filepath.Clean(path))
		if err != nil && !os.IsNotExist(err) {
			return err
		}
		if err == nil && bytes.Equal(have, data) {
			continue
		}
		r.updates[config.Canonical(path)] = data
		switch name {
		case marker:
			if err == nil {
				r.diagnostics = append(r.diagnostics, "MARKER-DRIFT "+marker+" differs from origin/main:config.yaml")
			} else {
				r.diagnostics = append(r.diagnostics, "MARKER-MISSING "+marker+" absent from runtime scripts")
			}
		case binaryName:
			r.details[name] = "DRIFT-DETAIL " + name + " executable differs"
		default:
			r.details[name] = driftDetail(name, data, have)
		}
	}
	return nil
}

func (r *result) report(w io.Writer, userPaths bool) {
	names := keys(r.details)
	if len(r.blockers) == 0 {
		fmt.Fprintln(w, "DRIFT", join(names, "none"))
	}
	for _, name := range names[:min(len(names), 20)] {
		fmt.Fprintln(w, r.details[name])
	}
	if len(names) > 20 {
		fmt.Fprintf(w, "DRIFT-DETAIL TRUNCATED hidden=%d\n", len(names)-20)
	}
	for _, msg := range r.blockers {
		fmt.Fprintln(w, msg)
	}
	for _, name := range r.empty {
		fmt.Fprintln(w, "SURFACE-EMPTY", name)
	}
	for _, name := range keys(r.retire) {
		fmt.Fprintln(w, "RETIRE-LEGACY", name)
	}
	for _, group := range keys(r.users) {
		fmt.Fprintln(w, "USER-CONFIG", userLabel(group, r.users[group]))
	}
	if userPaths && len(r.users) > 0 {
		data, _ := json.Marshal(r.users)
		fmt.Fprintln(w, "USER-PATHS", string(data))
	}
	for _, line := range slices.Concat(r.diagnostics, r.live) {
		fmt.Fprintln(w, line)
	}
}

func join(names []string, otherwise string) string {
	if len(names) == 0 {
		return otherwise
	}
	return strings.Join(names, " ")
}

func (r *result) apply(cfg config.Config, w io.Writer) error {
	if err := validateProgress(cfg); err != nil {
		return err
	}
	current, err := repository(cfg.Root).remote()
	if err != nil || current != r.sha {
		return errors.New("remote changed during sync, retry from verified main")
	}
	// Validations above cover the complete plan before any writes. Place the
	// binary first for cron adapters and publish the configuration marker last.
	changed, err := r.writeUpdates(cfg)
	if err != nil {
		return err
	}
	if err = r.retireScripts(cfg); err != nil {
		return err
	}
	note := "copied " + join(changed, "nothing") + " from commit:" + r.sha
	row := object{"kind": "sync", "item": "runtime", "stage": "sync", "status": "ok", "note": note, "sha": r.sha, "files": changed, "retired": keys(r.retire)}
	if err = progress.Append(cfg, row); err != nil {
		return err
	}
	fmt.Fprintln(w, "synced", join(changed, "nothing"))
	return nil
}

func (r *result) writeUpdates(cfg config.Config) ([]string, error) {
	var err error
	paths := keys(r.updates)
	rank := func(path string) int {
		switch r.files[path].source {
		case marker:
			return 2
		case "bin/" + version.Binary():
			return 0
		default:
			return 1
		}
	}
	slices.SortStableFunc(paths, func(a, b string) int { return rank(a) - rank(b) })
	changed := []string{}
	for _, key := range paths {
		file := r.files[key]
		if !safePath(cfg.Home, file.path, true) {
			return nil, fmt.Errorf("destination changed: %s", file.source)
		}
		if err = config.WriteFile(file.path, r.updates[key]); err != nil {
			return nil, err
		}
		if rank(key) == 0 {
			if err = executable(file.path); err != nil {
				return nil, err
			}
		}
		changed = append(changed, file.source)
	}
	return changed, nil
}

// Set only owner execute permission, relative to the verified bin directory.
func executable(path string) error {
	dir, err := os.OpenRoot(filepath.Dir(path))
	if err != nil {
		return err
	}
	defer dir.Close()
	return dir.Chmod(filepath.Base(path), 0700)
}

// Audit makes the read-only daily check available without launching another process.
func Audit(cfg config.Config, w io.Writer) error {
	cfg = defaults(cfg)
	r, err := load(cfg, true, authority(cfg) != "worker")
	if err != nil {
		return err
	}
	r.report(w, true)
	return nil
}

func defaults(cfg config.Config) config.Config {
	cfg.Paths = maps.Clone(cfg.Paths)
	if cfg.Paths == nil {
		cfg.Paths = map[string]string{}
	}
	if cfg.Paths[scriptsKey] == "" {
		cfg.Paths[scriptsKey] = filepath.Join(cfg.Home, rootScripts)
	}
	if cfg.Paths["skill_dir"] == "" {
		cfg.Paths["skill_dir"] = filepath.Join(cfg.Home, legacySkill)
	}
	return cfg
}

func run(cfg config.Config, args []string, w io.Writer, verify func(config.Config) error, send func(string, string) error) error {
	o, err := parse(args)
	if err != nil {
		return err
	}
	role := authority(cfg)
	if (!o.check || o.ping != "") && role != "orchestrator" {
		return fmt.Errorf("sync requires the orchestrator context (role=%s)", role)
	}
	if o.preserve || o.restore {
		return migrate(cfg.Root, o.restore, w)
	}
	if !o.check {
		if err = verify(cfg); err != nil {
			return err
		}
	}
	cfg = defaults(cfg)
	r, err := load(cfg, o.check, role == "orchestrator" || role == "audit")
	if err != nil {
		return err
	}
	if o.setupRepo != "" {
		return setupPublic(cfg, o, w, github, writeGitHub)
	}
	if o.ping != "" {
		return r.ping(cfg, o, w, send)
	}
	if o.check {
		r.report(w, o.paths)
		return nil
	}
	expected := os.Getenv("FACTORY_MERGED_SHA")
	if expected != "" && r.sha != expected {
		return errors.New("runtime release no longer matches the confirmed merge")
	}
	if err = r.apply(cfg, w); err != nil {
		return err
	}
	if err = bootstrapLabels(cfg, github, w); err != nil || expected == "" {
		return err
	}
	return verifyRefresh(cfg, expected)
}

// Run executes sync-runtime. Only an authorized orchestrator installs releases.
func Run(cfg config.Config, args []string) error {
	return run(cfg, args, os.Stdout, verifyRelease, post)
}
