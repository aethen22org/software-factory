package install

import (
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

const managed = "skills/software-factory/SKILL.md"

func TestCronRepairsOnlyDeclaredSkills(t *testing.T) {
	cfg, _ := fixture(t)
	cfg.Installed = true
	repo := repository(cfg.Root)
	const ref = "skills/software-factory/references/guide.md"
	const private = "skills/software-factory/personal.md"
	write(t, cfg.Root, ref, "merged reference")
	write(t, cfg.Root, "skills/other/SKILL.md", "unmanaged")
	git(t, cfg.Root, "add", "skills")
	git(t, cfg.Root, "commit", "-m", "reference")
	git(t, cfg.Root, "push", "origin", "main")
	write(t, cfg.Root, managed, "unmerged edit")
	write(t, cfg.Home, managed, "# Agent edit\r\n")
	write(t, cfg.Home, private, "personal")
	write(t, cfg.Home, control, "unchanged")
	write(t, cfg.Home, "skills/other/SKILL.md", "private")

	// Exercise the real apply path against the test's offline origin. The
	// production entry must reject this origin before making any change.
	if err := ReconcileSkills(cfg); err == nil || !strings.Contains(err.Error(), "factory origin") {
		t.Fatal(err)
	}
	r, err := repo.skillPlan(cfg)
	if err != nil || len(r.updates) != 2 {
		t.Fatal(err)
	}
	if err = r.apply(cfg, io.Discard); err != nil {
		t.Fatal(err)
	}
	for name, want := range map[string]string{
		managed: "# Approved", ref: "merged reference", private: "personal",
		"skills/other/SKILL.md": "private", control: "unchanged", "cron/jobs.json": cronContent,
	} {
		if contents(t, cfg.Home, name) != want {
			t.Errorf("unexpected contents for %s", name)
		}
	}
	log := contents(t, cfg.Root, "logs/progress.jsonl")
	if !strings.Contains(log, managed) || !strings.Contains(log, ref) || !strings.Contains(log, r.sha) {
		t.Fatal(log)
	}
	if err = ReconcileSkills(cfg); err != nil || contents(t, cfg.Root, "logs/progress.jsonl") != log {
		t.Fatal("clean tick wrote another sync", err)
	}
}

func TestCronRejectsUntrustedSkillRepairs(t *testing.T) {
	cfg, remote := fixture(t)
	if ReconcileSkills(cfg) == nil {
		t.Fatal("accepted checkout binary")
	}
	cfg.Installed = true
	t.Setenv("FACTORY_STAGE_WORKER", "1")
	if ReconcileSkills(cfg) == nil {
		t.Fatal("accepted worker")
	}
	t.Setenv("FACTORY_STAGE_WORKER", "")
	repo := repository(cfg.Root)
	r, err := repo.skillPlan(cfg)
	if err != nil {
		t.Fatal(err)
	}
	git(t, remote, "symbolic-ref", "HEAD", "refs/heads/other")
	if r.apply(cfg, io.Discard) == nil {
		t.Fatal("changed remote authorized a repair")
	}
	if _, err = os.Stat(filepath.Join(cfg.Home, managed)); !os.IsNotExist(err) {
		t.Fatal("wrote an unverified skill")
	}
	cfg.Paths["skill_dir"] = filepath.Join(cfg.Home, "skills", "other")
	if _, err = repo.skillPlan(cfg); err == nil {
		t.Fatal("accepted a remapped skill")
	}
	cfg.Paths["skill_dir"] = filepath.Join(cfg.Home, "skills", "software-factory")
	write(t, cfg.Home, "skills/software-factory", "not a directory")
	if _, err = repo.skillPlan(cfg); err == nil {
		t.Fatal("accepted an unsafe destination")
	}
}
