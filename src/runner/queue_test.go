package runner

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"software-factory/config"
	"software-factory/workflow"
)

const head = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
const mainHead = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
const queued = "/actions/runs?status=queued&per_page=100"
const running = "/actions/runs?status=in_progress&per_page=100"
const pulls = "/pulls?state=open&base=main&per_page=100"
const ref = "/git/ref/heads/main"
const jobsURL = "/actions/runs/12/attempts/2/jobs?per_page=100"
const dailyURL = "/actions/runs/13/attempts/2/jobs?per_page=100"
const contents = "/contents/" + workflow.Path + "?ref="
const emptyQueue = `{"total_count":0,"workflow_runs":[]}`
const privateRepo = `{"full_name":"aethen22org/software-factory","private":true,"permissions":{"admin":true}}`

var pin = fmt.Sprintf("%x", sha256.Sum256([]byte("approved")))

func runnerFixture(t *testing.T) (manager, map[string]string) {
	t.Helper()
	page := map[string]string{
		"":                                    privateRepo,
		"/actions/permissions":                `{"enabled":true}`,
		"/actions/runners?per_page=1":         "{}",
		queued:                                emptyQueue,
		running:                               `{"total_count":1,"workflow_runs":[{"id":12,"run_attempt":2,"path":"` + workflow.Path + `","event":"pull_request","repository":{"full_name":"` + repository + `"},"head_repository":{"full_name":"` + repository + `"},"head_sha":"` + head + `"}]}`,
		jobsURL:                               `{"total_count":1,"jobs":[{"status":"queued","labels":["self-hosted","Linux","X64","factory-ci"],"head_sha":"` + head + `"}]}`,
		pulls:                                 `[{"head":{"repo":{"full_name":"` + repository + `"},"sha":"` + head + `"}}]`,
		contents + head:                       `{"type":"file","encoding":"base64","path":"` + workflow.Path + `","content":"YXBwcm92ZWQ="}`,
		"/actions/runners/generate-jitconfig": `{"runner":{"id":37},"encoded_jit_config":"private"}`,
	}
	m := manager{options: options{mode: "once", repo: repository, lane: ciLane}, cfg: config.Config{Root: t.TempDir(), State: t.TempDir()}, pin: pin}
	m.request = func(method, path string, input, out any) error {
		if method == "DELETE" && path == runnerPath(37) {
			page["deleted"] = "yes"
			return nil
		}
		value, ok := page[path]
		if !ok {
			return fmt.Errorf("unexpected request %s", path)
		}
		if method == "POST" {
			blob, _ := json.Marshal(input)
			page["registered"] = string(blob)
		}
		return json.Unmarshal([]byte(value), out)
	}
	m.cmd = func(ctx context.Context, args ...string) (*exec.Cmd, error) {
		key := strings.Join(args, " ")
		if strings.Contains(key, "private") {
			t.Fatal("exposed JIT credential on command line")
		}
		page["commands"] += key + "\n"
		action := "ready"
		if slices.Contains(args, "exec") {
			action = "listen"
		}
		return helperCommand(action), nil
	}
	return m, page
}

// Use the test binary as a real pipe peer, without GitHub or Docker access.
func helperCommand(action string) *exec.Cmd {
	exe, err := os.Executable()
	if err != nil {
		panic(err)
	}
	cmd := &exec.Cmd{Path: exe, Args: []string{exe, "-test.run=^TestCommand$"}}
	cmd.Env = append(os.Environ(), "TEST_RUNNER_ACTION="+action)
	return cmd
}
func TestCommand(t *testing.T) {
	switch os.Getenv("TEST_RUNNER_ACTION") {
	case "json":
		fmt.Print(os.Getenv("TEST_RUNNER_JSON"))
	case "ready":
		fmt.Println("linux")
	case "fail":
		fmt.Fprintln(os.Stderr, "private HTTP 404")
		os.Exit(1)
	case "listen":
		var value string
		if _, err := fmt.Scanln(&value); err != nil || value != "private" {
			os.Exit(2)
		}
	case "echo":
		var v string
		if json.NewDecoder(os.Stdin).Decode(&v) != nil {
			os.Exit(3)
		}
		fmt.Printf("%q", v)
	default:
		return
	}
	os.Exit(0)
}

func addSchedule(page map[string]string) {
	page[queued] = `{"total_count":1,"workflow_runs":[{"id":13,"run_attempt":2,"path":"` + workflow.Path + `","event":"schedule","head_branch":"main","repository":{"full_name":"` + repository + `","id":21},"head_repository":{"full_name":"` + repository + `","id":21},"head_sha":"` + mainHead + `"}]}`
	page[dailyURL] = strings.ReplaceAll(strings.ReplaceAll(page[jobsURL], head, mainHead), ciLane, sonarLane)
	page[contents+mainHead] = page[contents+head]
	page[ref] = `{"ref":"refs/heads/main","object":{"type":"commit","sha":"` + mainHead + `"}}`
}

func TestQueue(t *testing.T) {
	m, page := runnerFixture(t)
	expect := func(prefer, want string) {
		t.Helper()
		lane, err := m.queuedLane(prefer)
		if err != nil || lane != want {
			t.Fatalf("expected %q, got %q %v", want, lane, err)
		}
	}
	expect("", ciLane)
	expect(sonarLane, "")
	addSchedule(page)
	expect(sonarLane, sonarLane)
	page[ref] = strings.ReplaceAll(page[ref], mainHead, head)
	expect(sonarLane, "")
	expect("", ciLane)
	page[dailyURL] = strings.ReplaceAll(page[dailyURL], sonarLane, ciLane)
	expect("", "")
	page[queued] = emptyQueue
	page[jobsURL] = strings.ReplaceAll(page[jobsURL], ciLane, "ubuntu-latest")
	expect("", "")
	page[jobsURL] = strings.ReplaceAll(page[jobsURL], "queued", "completed")
	expect("", "")
}

func TestRefuseUnexpectedJobs(t *testing.T) {
	for _, change := range [][3]string{
		{queued, "total_count", "missing"}, {running, "total_count\":1", "total_count\":101"}, {jobsURL, "total_count", "missing"},
		{jobsURL, "factory-ci", "factory-ci\",\"factory-sonar"}, {jobsURL, "factory-ci", "x64"}, {jobsURL, head, mainHead},
		{running, "pull_request", "pull_request_target"}, {running, repository, "other/fork"}, {running, workflow.Path, "wrong"},
		{pulls, head, mainHead}, {pulls, repository, "other/fork"}, {contents + head, "file", "symlink"},
		{queued, "schedule", "push"}, {queued, "main", "dev"}, {queued, "21", "22"}, {ref, "refs/heads/main", "unexpected"},
		{dailyURL, mainHead, head}, {contents + mainHead, "YXBwcm92ZWQ=", "Zm9v"},
	} {
		m, page := runnerFixture(t)
		addSchedule(page)
		page[change[0]] = strings.Replace(page[change[0]], change[1], change[2], 1)
		if _, err := m.queuedLane(""); err == nil {
			t.Errorf("accepted %v", change)
		}
	}
}

func TestProductRepository(t *testing.T) {
	m, page := runnerFixture(t)
	m.repo = "aethen22org/product"
	if _, err := m.queuedLane(""); err == nil {
		t.Fatal("accepted different repository")
	}
	for k, v := range page {
		page[k] = strings.ReplaceAll(v, repository, m.repo)
	}
	if lane, err := m.queuedLane(""); err != nil || lane != ciLane {
		t.Fatal(lane, err)
	}
	m.pin = strings.Repeat("0", 64)
	if _, err := m.queuedLane(""); err == nil {
		t.Fatal("accepted wrong pin")
	}
}

func TestCommands(t *testing.T) {
	for _, args := range [][]string{{}, {"--check", "--watch"}, {"--once"}, {"--smoke", "bad"}, {"--factory", "--repo", "aethen22org/product"}, {"--watch", "--repo", "other/repo"}, {"--other"}} {
		if err := Run(config.Config{}, args); err == nil {
			t.Fatalf("accepted %v", args)
		}
	}
	o, err := parse([]string{"--repo", "AETHEN22ORG/PRODUCT", "--smoke"})
	if err != nil || o.repo != "aethen22org/product" || o.lane != ciLane {
		t.Fatal(o, err)
	}
	if _, err = parse([]string{"--once", sonarLane}); err != nil {
		t.Fatal(err)
	}
	t.Setenv("GITHUB_ACTIONS", "")
	t.Setenv("FACTORY_STAGE_WORKER", "")
	if Run(config.Config{}, []string{"--check"}) == nil {
		t.Fatal("accepted unenrolled repo")
	}
	cfg := config.Config{State: t.TempDir(), CIRepositories: map[string]string{repository: pin}}
	if err := Run(cfg, []string{"--factory"}); err != nil {
		t.Fatal(err)
	}
	for _, env := range []string{"GITHUB_ACTIONS", "FACTORY_STAGE_WORKER"} {
		t.Setenv(env, "1")
		if err := Run(cfg, []string{"--factory"}); err == nil {
			t.Fatalf("accepted %s", env)
		}
		t.Setenv(env, "")
	}
}

func TestEndToEndOnce(t *testing.T) {
	m, page := runnerFixture(t)
	if err := m.start(t.Context()); err != nil {
		t.Fatal(err)
	}
	for _, part := range []string{filepath.Join("runtime", "runner-compose.yml"), "config --quiet", "image inspect", "up -d", "exec -T factory-ci", "down --volumes"} {
		if !strings.Contains(page["commands"], part) {
			t.Errorf("missing %s", part)
		}
	}
	if !strings.Contains(page["registered"], ciLane) || page["deleted"] != "yes" {
		t.Fatal("registration leak")
	}
	if !strings.Contains(listenerScript(sonarLane), "SONAR_BOOTSTRAP_PASSWORD") {
		t.Fatal("missing Sonar bootstrap")
	}
	page[running] = emptyQueue
	if err := m.serve(t.Context()); err == nil {
		t.Fatal("idle one-shot accepted")
	}
	page[""] = strings.Replace(privateRepo, "true", "false", 1)
	if err := m.ready(t.Context()); err == nil {
		t.Fatal("accepted public repo")
	}
}

func TestPublicRepositoryNeverRegistersLocalRunner(t *testing.T) {
	m, page := runnerFixture(t)
	page[""] = strings.Replace(privateRepo, "true", "false", 1)
	m.mode = "check"
	if err := m.start(t.Context()); err != nil || page["commands"] != "" {
		t.Fatal("public readiness must not use Docker", err)
	}
	m.mode = "watch"
	if m.start(t.Context()) == nil || m.serve(t.Context()) == nil || page["commands"] != "" {
		t.Fatal("public watcher was allowed to start or keep serving")
	}
	if m.launch(t.Context(), ciLane) == nil || page["registered"] != "" {
		t.Fatal("registration allowed after a visibility change")
	}
	m.mode = "check"
	page[""] = `{"full_name":"aethen22org/software-factory","permissions":{"admin":true}}`
	if m.start(t.Context()) == nil {
		t.Fatal("unverified visibility accepted")
	}
}

func TestCleanupAndRecheck(t *testing.T) {
	m, page := runnerFixture(t)
	m.mode = "smoke"
	if err := m.launch(t.Context(), ciLane); err == nil || page["registered"] != "" {
		t.Fatal("smoke stole queued job")
	}
	page[running] = emptyQueue
	m.mode = "once"
	if err := m.launch(t.Context(), ciLane); err != nil || page["registered"] != "" {
		t.Fatal("registered for missing job")
	}
	m.mode = "smoke"
	if err := m.launch(t.Context(), ciLane); err == nil {
		t.Fatal("smoke success before online")
	}
	if page["registered"] == "" || strings.Contains(page["registered"], ciLane) || page["deleted"] != "yes" {
		t.Fatal("unsafe smoke registration")
	}
	if strings.Count(page["commands"], "down --volumes") != 3 {
		t.Fatal("cleanup failed")
	}
}

func TestRedactedGitHubTransport(t *testing.T) {
	m, _ := runnerFixture(t)
	m.cmd = func(ctx context.Context, args ...string) (*exec.Cmd, error) {
		if !slices.Contains(args, "--input") || slices.Contains(args, "private") {
			t.Fatal(args)
		}
		return helperCommand("echo"), nil
	}
	var output string
	if err := m.github(t.Context(), "POST", "/a", "private", &output); err != nil || output != "private" {
		t.Fatal(err)
	}
	m.cmd = func(ctx context.Context, args ...string) (*exec.Cmd, error) { return helperCommand("fail"), nil }
	if err := m.github(t.Context(), "DELETE", "/a", nil, nil); err != nil {
		t.Fatal(err)
	}
	err := m.github(t.Context(), "GET", "/a", nil, nil)
	if err == nil || strings.Contains(err.Error(), "private") || !strings.Contains(err.Error(), "HTTP 404") {
		t.Fatal(err)
	}
	m.cmd = func(context.Context, ...string) (*exec.Cmd, error) { return nil, errors.New("missing cli") }
	if err = m.github(t.Context(), "GET", "/a", nil, nil); err == nil {
		t.Fatal("ignored missing cli")
	}
}
