package install

import (
	"bytes"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"software-factory/config"
	"software-factory/version"
)

const sampleConfig = `gate_owner: owner
paths:
  runtime_scripts: "{hermes_home}/scripts"
  skill_dir: "{hermes_home}/skills/software-factory"
  factory_runtime: "{hermes_home}/runtime/software-factory"
  factory_env: "{factory_runtime}/.env.example"
  live_jobs: "{hermes_home}/cron/jobs.json"
sync_surface:
  scripts: runtime_scripts
  skills/software-factory: skill_dir
  runtime: factory_runtime
  .env.example: factory_env
assert_surface:
  runtime/tick.yaml: live_jobs
`
const control = "scripts/entry.py"
const tick = "runtime/tick.yaml"
const sampleTick = "job:\n  name: tick\n  enabled: true\n  prompt: hi\n"
const cronContent = `{"jobs":[{"name":"tick","enabled":false,"prompt":"hi"}]}`
const pingItem = "org/repo#22"

func write(t *testing.T, root, name, body string) string {
	t.Helper()
	path := filepath.Join(root, name)
	if err := os.MkdirAll(filepath.Dir(path), 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, []byte(body), 0600); err != nil {
		t.Fatal(err)
	}
	return path
}
func contents(t *testing.T, root, name string) string {
	t.Helper()
	b, err := os.ReadFile(filepath.Clean(filepath.Join(root, name)))
	if err != nil {
		t.Fatal(err)
	}
	return string(b)
}
func git(t *testing.T, repo string, args ...string) string {
	t.Helper()
	out, err := repository(repo).command(args...).CombinedOutput()
	if err != nil {
		t.Fatal(args, err, string(out))
	}
	return strings.TrimSpace(string(out))
}

func fixture(t *testing.T) (config.Config, string) {
	t.Chdir(t.TempDir())
	t.Helper()
	temp := t.TempDir()
	root := filepath.Join(temp, "checkout")
	home := filepath.Join(temp, "hermes")
	remote := filepath.Join(temp, "origin")
	for _, key := range []string{"FACTORY_STAGE_WORKER", "GITHUB_ACTIONS", "FACTORY_CONFIG", "FACTORY_PROGRESS", "FACTORY_RUNS", "FACTORY_STATE", "FACTORY_AUDIT", "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"} {
		t.Setenv(key, "")
		if err := os.Unsetenv(key); err != nil {
			t.Fatal(err)
		}
	}
	t.Setenv("HERMES_HOME", home)
	t.Setenv("FACTORY_REPO", root)
	t.Setenv("FACTORY_ORCHESTRATOR", "1")
	t.Setenv("GIT_ALLOW_PROTOCOL", "file")
	t.Setenv("GIT_CONFIG_NOSYSTEM", "1")
	t.Setenv("GIT_CONFIG_GLOBAL", os.DevNull)
	t.Setenv("GIT_AUTHOR_NAME", "Test")
	t.Setenv("GIT_COMMITTER_NAME", "Test")
	t.Setenv("GIT_AUTHOR_EMAIL", "test@example.invalid")
	t.Setenv("GIT_COMMITTER_EMAIL", "test@example.invalid")
	git(t, temp, "init", "--bare", "-b", "main", remote)
	git(t, temp, "init", "-b", "main", root)
	git(t, root, "remote", "add", "origin", remote)
	git(t, root, "config", "core.autocrlf", "false")
	for name, data := range map[string]string{
		configFile: sampleConfig, control: "trusted\n", "scripts/sub/test.py": "test",
		"skills/software-factory/SKILL.md": "# Approved", tick: sampleTick,
		template: "PARAM=value\n", "logs/progress.jsonl": "old\n", "docs/specs/demo.md": "draft",
	} {
		write(t, root, name, data)
	}
	git(t, root, "add", "-A")
	git(t, root, "commit", "-m", "base")
	git(t, root, "push", "origin", "main")
	write(t, home, "cron/jobs.json", cronContent)
	file := write(t, root, filepath.Join("bin", version.Binary()), "fake release")
	cfg, err := config.Load(file)
	if err != nil {
		t.Fatal(err)
	}
	return cfg, remote
}

func trusted(config.Config) error { return nil }

func TestMergedInstall(t *testing.T) {
	cfg, _ := fixture(t)
	var out bytes.Buffer
	check := func(args ...string) string {
		t.Helper()
		out.Reset()
		if err := run(cfg, args, &out, trusted, nil); err != nil {
			t.Fatal(args, err)
		}
		return out.String()
	}
	write(t, cfg.Root, control, "not merged")
	write(t, cfg.Root, tick, "job: {name: tick, enabled: false}")
	write(t, cfg.Root, "scripts/untracked.py", "not installed")
	write(t, cfg.Home, "scripts/owner/user.py", "private")
	write(t, cfg.Home, "scripts/owner/other.txt", "private")
	write(t, cfg.Home, "scripts/__pycache__/cached.py", "ignored")
	write(t, cfg.Home, ".env", "private")
	first := check("--check", "--user-paths")
	for _, key := range []string{"DRIFT-DETAIL ", "MARKER-MISSING ", "ASSERT-DRIFT runtime/tick.yaml enabled expected=true live=false", "USER-CONFIG scripts/owner files=2", "USER-PATHS ", "bin/" + version.Binary()} {
		if !strings.Contains(first, key) {
			t.Fatalf("missing %s in %s", key, first)
		}
	}
	if _, err := os.Stat(filepath.Join(cfg.Home, control)); !os.IsNotExist(err) {
		t.Fatal("check wrote a file")
	}
	check()
	for name, want := range map[string]string{control: "trusted\n", "scripts/" + marker: sampleConfig, "scripts/owner/user.py": "private", "cron/jobs.json": cronContent, ".env": "private", runtimeDir + "/tick.yaml": sampleTick, runtimeDir + "/bin/" + version.Binary(): "fake release", runtimeDir + "/.env.example": "PARAM=value\n"} {
		if got := contents(t, cfg.Home, name); got != want {
			t.Fatalf("%s=%s", name, got)
		}
	}
	if !strings.Contains(contents(t, cfg.Root, "logs/progress.jsonl"), git(t, cfg.Root, "rev-parse", "HEAD")) {
		t.Fatal("source missing from progress")
	}
	if _, err := os.Stat(filepath.Join(cfg.Home, "scripts/untracked.py")); !os.IsNotExist(err) {
		t.Fatal("installed untracked file")
	}
	after := check("--check")
	if !strings.Contains(after, "DRIFT none") || strings.Contains(after, "USER-CONFIG runtime/bin") || strings.Contains(after, "private") {
		t.Fatal(after)
	}
	write(t, cfg.Home, "scripts/"+marker, "wrong")
	write(t, cfg.Home, control, "broken")
	write(t, cfg.Home, runtimeDir+"/bin/"+version.Binary(), "wrong")
	if got := check("--check"); !strings.Contains(got, "MARKER-DRIFT") || !strings.Contains(got, "DRIFT-DETAIL "+control) {
		t.Fatal(got)
	}
	check()
	if got := check("--check"); got != after {
		t.Fatal("unstable output", got)
	}
	preview := check("--ping", pingItem, "--dry-run")
	if !strings.Contains(preview, "<!-- factory-bot -->") || strings.Contains(preview, "private") || strings.Contains(preview, "expected=true") {
		t.Fatal(preview)
	}
	t.Setenv("FACTORY_STAGE_WORKER", "1")
	if got := check("--check"); !strings.Contains(got, "AUDIT-SKIPPED") || strings.Contains(got, "ASSERT-DRIFT") {
		t.Fatal(got)
	}
}

func TestBlocksBeforeCopy(t *testing.T) {
	cfg, _ := fixture(t)
	refused := func(want string) {
		t.Helper()
		err := run(cfg, nil, io.Discard, trusted, nil)
		if err == nil || !strings.Contains(err.Error(), want) {
			t.Fatalf("wanted %s, got %v", want, err)
		}
		if _, err = os.Stat(filepath.Join(cfg.Home, control)); !os.IsNotExist(err) {
			t.Fatal("partial copy")
		}
	}
	if Run(cfg, nil) == nil {
		t.Fatal("unverified release allowed")
	}
	cfg.Progress = filepath.Join(cfg.Home, "config.yaml")
	refused("DESTINATION-PROTECTED")
	cfg.Progress = filepath.Join(cfg.Root, "logs", "progress.jsonl")
	cfg.Raw["default_branch"] = "topic"
	refused("DEFAULT-CONFLICT")
	delete(cfg.Raw, "default_branch")
	cfg.Raw["local_root"] = "bogus"
	refused("unmerged local_root")
	delete(cfg.Raw, "local_root")
	original := cfg.Paths[scriptsKey]
	cfg.Paths[scriptsKey] = filepath.Join(cfg.Home, "cron")
	refused("DESTINATION-PROTECTED")
	cfg.Paths[scriptsKey] = original
	write(t, cfg.Home, "scripts/stray.py", "modified")
	refused("STRAY-RUNTIME")
	write(t, cfg.Root, "scripts/extra.py", "new")
	git(t, cfg.Root, "add", "scripts/extra.py")
	refused("MISSING-IN-DEFAULT")
	git(t, cfg.Root, "switch", "-c", "topic")
	refused("HEAD topic")
	git(t, cfg.Root, "commit", "-m", "unmerged")
	git(t, cfg.Root, "branch", "-M", "main")
	refused("HEAD-STALE")
	t.Setenv("FACTORY_STAGE_WORKER", "1")
	refused("orchestrator")
	if err := Run(cfg, []string{"--ping", pingItem, "--dry-run"}); err == nil {
		t.Error("worker ping allowed")
	}
	t.Setenv("FACTORY_STAGE_WORKER", "")
	t.Setenv("FACTORY_ORCHESTRATOR", "")
	if authority(cfg) != "unprivileged" {
		t.Fatal("unexpected authority")
	}
	t.Setenv("FACTORY_AUDIT", "1")
	if authority(cfg) != "audit" {
		t.Fatal("unexpected authority")
	}
	cfg.Bin = filepath.Join(cfg.Runs, "wt-code", "bin")
	if authority(cfg) != "worker" {
		t.Fatal("worktree authority")
	}
}

func TestPreflightAndRetirement(t *testing.T) {
	root := t.TempDir()
	home := filepath.Join(root, "hermes")
	cfg := config.Config{Root: root, State: filepath.Join(root, "state"), Home: home, Paths: map[string]string{scriptsKey: filepath.Join(home, "scripts")}}
	for _, bad := range []string{"../outside", "./relative", ".env", "a/.env", "x:stream", "empty.", "end ", "bad\\escape", "x\r\n", ""} {
		if validName(bad) {
			t.Error("unsafe name", bad)
		}
	}
	for _, bad := range []string{"", "../outside", "config.yaml", "cron/jobs.json", "runtime/other", "runtime/software-factory/bin/factory"} {
		if permitted(home, filepath.Join(home, bad), true, true) {
			t.Error("unsafe target", bad)
		}
	}
	if permitted(home, filepath.Join(home, runtimeDir, "x"), true, false) {
		t.Error("runtime lacks grant")
	}
	original := write(t, home, control, "trusted")
	link := filepath.Join(home, "scripts", "link")
	if err := os.Link(original, link); err == nil {
		if safePath(home, link, true) {
			t.Error("hard link allowed")
		}
		if err = os.Remove(link); err != nil {
			t.Fatal(err)
		}
	}
	sources := map[string]string{"scripts": cfg.Paths[scriptsKey], "scripts/two.py": original}
	blobs := map[string][]byte{control: []byte("trusted"), "scripts/two.py": []byte("bad")}
	p := inventory(cfg, sources, blobs, nil)
	if len(p.blockers) == 0 {
		t.Fatal("collision missed")
	}
	p = inventory(cfg, map[string]string{}, nil, nil)
	p.pending[control] = original
	if err := p.matchLegacy(cfg, blobs); err != nil || len(p.retire) != 1 {
		t.Fatal(err, p)
	}
	write(t, home, control, "changed")
	p.retire = map[string]string{}
	if err := p.matchLegacy(cfg, blobs); err != nil || len(p.retire) > 0 || len(p.blockers) != 1 {
		t.Fatal(err, p)
	}
	if contents(t, home, control) != "changed" {
		t.Fatal("modified user file")
	}
	for _, args := range [][]string{{"--ping", "bad"}, {"--ping="}, {"--ping"}, {"--restore-untracked"}, {"--writers-stopped"}, {"--unknown"}, {"argument"}} {
		if _, err := parse(args); err == nil {
			t.Fatal("accepted", args)
		}
	}
	cfg.Raw = object{"sync_surface": object{"scripts": "unknown"}}
	if _, _, err := mappings(cfg); err == nil {
		t.Fatal("unknown mapping")
	}
	cfg.Raw = nil
	if m, _, err := mappings(cfg); err != nil || len(m) != 2 {
		t.Fatal(m, err)
	}
}

func TestPing(t *testing.T) {
	root := t.TempDir()
	cfg := config.Config{Root: root, Home: filepath.Join(root, "hermes"), Progress: filepath.Join(root, "progress.jsonl")}
	r := result{plan: &plan{users: map[string][]string{"scripts/sub": {"scripts/sub/custom.py"}}}, live: []string{"ASSERT-MISSING runtime/a.yaml", "ASSERT-DRIFT runtime/b.yaml actual=private"}}
	var out bytes.Buffer
	sent := false
	send := func(item, body string) error {
		sent = true
		if item != pingItem || !strings.Contains(body, "adopt-repo") || !strings.HasSuffix(body, "<!-- factory-bot -->") || strings.Contains(body, "private") {
			t.Fatal(item, body)
		}
		return nil
	}
	if err := r.ping(cfg, options{ping: pingItem}, &out, send); err != nil || !sent {
		t.Fatal(err)
	}
	log := contents(t, root, "progress.jsonl")
	if strings.Contains(log, "private") || strings.Count(log, "\n") != 3 {
		t.Fatal(log)
	}
	if err := r.ping(cfg, options{ping: pingItem}, &out, func(string, string) error { return errors.New("offline") }); err == nil {
		t.Fatal("posting failure")
	}
	if contents(t, root, "progress.jsonl") != log {
		t.Fatal("logged failed ping")
	}
	empty := result{plan: &plan{}}
	if err := empty.ping(cfg, options{ping: pingItem}, &out, nil); err != nil || !strings.Contains(out.String(), "comment=none") {
		t.Fatal(err)
	}
	empty.details = map[string]string{}
	for i := range 22 {
		empty.details[fmt.Sprint(i)] = "detail"
	}
	empty.report(&out, true)
	if !strings.Contains(out.String(), "TRUNCATED hidden=2") {
		t.Fatal(out.String())
	}
}
