package provision

import (
	"errors"
	"slices"
	"software-factory/config"
	"testing"
)

func TestApprovedManagers(t *testing.T) {
	for _, platform := range []string{"windows", "linux"} {
		for _, manager := range managers(platform) {
			tools := map[string]string{manager: "path"}
			count := 0
			host := system{platform, func(name string) string { return tools[name] }, func(m string, args []string) error {
				if m != manager || !slices.Contains(args, "GitHub.cli") {
					t.Fatal(m, args)
				}
				count++
				tools["gh"] = "installed"
				return nil
			}}
			ids := map[string]any{manager: "GitHub.cli"}
			if host.ensure("gh", ids, false) == nil {
				t.Fatal("check installed software")
			}
			for _, bad := range []string{"--force", "evil;cmd", "https://invalid", "file/path", "two packages", ""} {
				if host.ensure("gh", map[string]any{manager: bad}, true) == nil {
					t.Fatal(bad)
				}
			}
			for range 2 {
				if err := host.ensure("gh", ids, true); err != nil {
					t.Fatal(err)
				}
			}
			if count != 1 {
				t.Fatal(count)
			}
		}
	}
	if request("other", "github") != nil || managers("other") != nil {
		t.Fatal("unknown manager")
	}
}
func TestGuards(t *testing.T) {
	cfg := config.Config{Raw: map[string]any{"host_packages": map[string]any{"git": map[string]any{}}}}
	if err := Run(cfg, []string{"--check"}); err != nil {
		t.Fatal(err)
	}
	if Run(cfg, nil) == nil || Run(cfg, []string{"unknown"}) == nil || !errors.Is(ForJob(cfg, "factory-scan.py"), errDenied) {
		t.Fatal()
	}
	t.Setenv("FACTORY_STAGE_WORKER", "1")
	if !errors.Is(Run(cfg, []string{"--install"}), errDenied) {
		t.Fatal()
	}
	host := system{"linux", func(name string) string {
		if name == "apt-get" {
			return name
		}
		return ""
	}, func(string, []string) error { return nil }}
	if host.ensure("gh", map[string]any{"apt-get": "gh"}, true) == nil {
		t.Fatal("missing tool after successful install")
	}
	if host.ensure("../outside", nil, true) == nil || host.check(config.Config{}, true) == nil || install("unknown-manager-for-test", nil) == nil {
		t.Fatal("invalid manager")
	}
	if host.check(cfg, false) == nil {
		t.Fatal("missing git")
	}
}
