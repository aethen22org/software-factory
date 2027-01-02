package provision

import (
	"os"
	"path/filepath"
	"strings"
	"testing"

	"software-factory/config"
)

func TestRepositoryPackages(t *testing.T) {
	t.Setenv("FACTORY_AUDIT", "1")
	git := map[string]any{"git": map[string]any{}}
	repos := map[string]any{"Owner/One": git, "Owner/Two": map[string]any{"missing-for-test": map[string]any{}}}
	c := config.Config{Raw: map[string]any{"repository_packages": repos, "host_packages": map[string]any{"go": map[string]any{}}}}
	if err := ForRepository(c, "owner/one"); err != nil {
		t.Fatal(err)
	}
	if ForRepository(c, "owner/other") != nil || ForRepository(c, "owner/two") == nil {
		t.Fatal("repository isolation")
	}
	check := func(repo string) error { return Run(c, []string{"--check", "--repo", repo}) }
	if check("owner/one") != nil || check("owner/other") == nil || check("owner/two") == nil || len(git) != 1 {
		t.Fatal("unexpected combined checks")
	}
	c.Raw["host_packages"] = git
	if check("owner/one") == nil {
		t.Fatal("duplicate package")
	}
	repos["owner/ONE"] = git
	if check("Owner/One") == nil {
		t.Fatal("ambiguous casing")
	}
	for name, spec := range map[string]any{"../path": git, "owner/nil": nil, "owner/bad": map[string]any{"tool": "bad"}} {
		repos[name] = spec
		if ForRepository(c, name) == nil {
			t.Fatal("accepted invalid repository entry", name)
		}
	}
	c.Raw["repository_packages"] = []string{}
	if ForRepository(c, "owner/one") == nil || ForRepository(config.Config{}, "unused") != nil {
		t.Fatal("invalid configuration handling")
	}
}

func TestProjectToolVersions(t *testing.T) {
	for name, v := range map[string]string{
		"node": "v24.22.3", "jq": "jq-1.7.1", "curl": "curl 8.10.1 (Windows)",
		"bash": "GNU bash, version 5.2.37(1)-release (x86_64-pc-msys)",
	} {
		got := toolVersion.FindStringSubmatch(v)
		if !versioned(name) || got == nil || !strings.Contains(v, got[1]) || detected("different", name) != "" {
			t.Fatal(name, v, got)
		}
	}
	if args := packageRequest("winget", "OpenJS.NodeJS.24", "node", "old"); args[0] != "install" {
		t.Fatal(args)
	}
}

func TestInstalledRepositoryCooldown(t *testing.T) {
	home := t.TempDir()
	t.Chdir(home)
	t.Setenv("HERMES_HOME", home)
	t.Setenv("PATH", t.TempDir())
	for _, k := range []string{"FACTORY_STAGE_WORKER", "FACTORY_AUDIT", "GITHUB_ACTIONS", "CI", "FACTORY_STATE", "FACTORY_PROGRESS"} {
		t.Setenv(k, "")
	}
	dir := filepath.Join(home, "runtime", "software-factory")
	for file, data := range map[string]string{
		"scripts/factory-config.yaml": "gate_owner: owner\nci_repositories:\n  aethen22org/software-factory: " +
			strings.Repeat("a", 64) + "\nrepository_packages:\n  owner/repo:\n    missing: {}\n",
		"scripts/factory-scan.sh":                     "",
		"runtime/software-factory/runner-compose.yml": "",
		"cron/jobs.json":                              `{"jobs":[{"name":"software-factory-tick","script":"factory-scan.sh","no_agent":true,"enabled":true}]}`,
	} {
		if err := config.WriteFile(filepath.Join(home, file), []byte(data)); err != nil {
			t.Fatal(err)
		}
	}
	c, err := config.Load(filepath.Join(dir, "bin", "factory"))
	if err != nil {
		t.Fatal(err)
	}
	if ForRepository(c, "other/repo") != nil || ForRepository(c, "Owner/Repo") == nil {
		t.Fatal("expected only the selected deployment to be held")
	}
	if _, err := os.Stat(filepath.Join(c.State, "provision-owner-repo.failed")); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(filepath.Join(c.State, "provision.failed")); !os.IsNotExist(err) {
		t.Fatal("repository failure held the host")
	}
}

func TestWindowsProjectPath(t *testing.T) {
	base := t.TempDir()
	t.Setenv("SystemRoot", base)
	t.Setenv("ProgramFiles", base)
	node := filepath.Join(base, "Programs", "nodejs", "node.exe")
	bash := filepath.Join(base, "Git", "bin", "bash.exe")
	for _, f := range []string{node, bash, filepath.Join(base, "nodejs", "node.exe")} {
		if err := config.WriteFile(f, nil); err != nil {
			t.Fatal(err)
		}
	}
	if windowsTool(base, "node") == node || windowsTool(base, "bash") != bash {
		t.Fatal("incomplete SDK or missing Git Bash")
	}
	if err := config.WriteFile(filepath.Join(filepath.Dir(node), "npm.cmd"), nil); err != nil {
		t.Fatal(err)
	}
	path := filepath.SplitList(workerPath("windows", base, "system"))
	if len(path) != 3 || path[0] != filepath.Dir(node) || path[1] != filepath.Dir(bash) || path[2] != "system" {
		t.Fatal(path)
	}
	curl := filepath.Join(base, "System32", "curl.exe")
	if err := config.WriteFile(filepath.Join(base, "component.exe"), nil); err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(filepath.Dir(curl), 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.Link(filepath.Join(base, "component.exe"), curl); err != nil {
		t.Fatal(err)
	}
	path = filepath.SplitList(workerPath("windows", base, "ucrt64"))
	if windowsTool(base, "curl") != curl || len(path) != 4 || path[1] != filepath.Dir(bash) || path[2] != filepath.Dir(curl) || path[3] != "ucrt64" {
		t.Fatal("expected Git Bash first, then Windows curl ahead of the bundled debug build", path)
	}
	if knownFile("relative", "node.exe") != "" || knownFile(base+string(os.PathListSeparator), "node.exe") != "" {
		t.Fatal("unsafe package directory")
	}
}
