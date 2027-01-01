package workflow

import (
	"bytes"
	"encoding/base64"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"software-factory/config"
)

const oldPin = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
const nextPin = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"

func TestFactoryBytes(t *testing.T) {
	raw, err := os.ReadFile(filepath.Join("..", "..", Path))
	if err != nil {
		t.Fatal(err)
	}
	pin := strings.TrimSpace(strings.SplitAfter(string(raw), "shared-quality.yml@")[1])
	got, err := Render(pin, "main", true)
	if err != nil || !bytes.Equal(got, raw) {
		t.Fatalf("generated caller differs from checked-in file: %v\n%s", err, got)
	}
}

func TestDailyDispatchUpgrade(t *testing.T) {
	oldDaily, _ := Render(oldPin, "main", true)
	legacy := strings.Replace(string(oldDaily), "  workflow_dispatch:\n", "", 1)
	legacy = strings.Replace(legacy, "((github.event_name == 'schedule' || github.event_name == 'workflow_dispatch') &&\n       github.repository", "(github.event_name == 'schedule' && github.repository", 1)
	if !bytes.Equal(upgradeSchedule([]byte(legacy)), oldDaily) || !strings.Contains(string(oldDaily), "  workflow_dispatch:\n") || !bytes.Equal(upgradeSchedule(oldDaily), oldDaily) {
		t.Fatal("daily dispatch migration mismatch")
	}
	if GeneratedPin("invalid") != "" || GeneratedPin(oldPin) == "" {
		t.Fatal("unverified release")
	}
}

func TestReadOnlyCaller(t *testing.T) {
	var out, diagnostics bytes.Buffer
	if err := run([]string{"--pin", oldPin}, &out, &diagnostics); err != nil {
		t.Fatal(err)
	}
	if strings.TrimSpace(diagnostics.String()) != digest(out.Bytes()) {
		t.Fatal("digest mismatch")
	}
	for _, want := range []string{"branches: [main]", "permissions:\n  contents: read", prGuard, "shared-quality.yml@" + oldPin} {
		if !strings.Contains(out.String(), want) {
			t.Errorf("missing %s", want)
		}
	}
	for _, bad := range []string{"schedule:", "secrets", "write", "\r"} {
		if strings.Contains(out.String(), bad) {
			t.Errorf("unexpected %q", bad)
		}
	}
}

func TestGitHubEvidence(t *testing.T) {
	raw := []byte("approved\n")
	cfg := config.Config{CIRepositories: map[string]string{"Org/Repo": digest(raw)}}
	pin, err := Pin(cfg, "org/repo")
	if err != nil {
		t.Fatal(err)
	}
	body := Content{"file", Path, "base64", base64.StdEncoding.EncodeToString(raw) + "\n"}
	if err := Verify(body, pin); err != nil {
		t.Fatal(err)
	}
	for _, change := range []func(*Content){
		func(c *Content) { c.Type = "symlink" }, func(c *Content) { c.Encoding = "text" },
		func(c *Content) { c.Path = "wrong" }, func(c *Content) { c.Content = "!" },
		func(c *Content) { c.Content = "Zm9v" },
	} {
		c := body
		change(&c)
		if Verify(c, pin) == nil {
			t.Errorf("unexpected content accepted: %+v", c)
		}
	}
	if _, err = Pin(cfg, "other/repo"); err == nil {
		t.Fatal("accepted unknown repo")
	}
	cfg.CIRepositories["org/repo"] = pin
	if _, err = Pin(cfg, "org/repo"); err == nil {
		t.Fatal("ambiguous pin")
	}
	cfg.CIRepositories = map[string]string{"org/repo": "short"}
	if _, err = Pin(cfg, "org/repo"); err == nil {
		t.Fatal("bad digest")
	}
}

func TestUpgrades(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, Path)
	cli := func(pin string, extra ...string) error {
		return run(append([]string{"--repo-path", dir, "--pin", pin}, extra...), io.Discard, io.Discard)
	}
	if cli(oldPin) == nil {
		t.Fatal("accepted non-repo")
	}
	if err := os.Mkdir(filepath.Join(dir, ".git"), 0700); err != nil {
		t.Fatal(err)
	}
	if cli(oldPin, "--check") == nil || cli(oldPin, "--previous-pin", nextPin) == nil {
		t.Fatal("missing caller accepted")
	}
	if err := cli(oldPin); err != nil {
		t.Fatal(err)
	}
	if cli(nextPin) == nil || cli(nextPin, "--previous-pin", nextPin) == nil {
		t.Fatal("unauthorized overwrite")
	}
	if err := cli(nextPin, "--daily", "--previous-pin", oldPin); err != nil {
		t.Fatal(err)
	}
	if cli(nextPin, "--check") == nil || cli(nextPin, "--check", "--daily") != nil {
		t.Fatal("daily drift")
	}
	if err := cli(oldPin, "--daily", "--previous-pin", nextPin); err != nil {
		t.Fatal(err)
	}
	if err := os.Link(path, filepath.Join(dir, "link")); err != nil {
		t.Skip(err)
	}
	if cli(oldPin, "--daily") == nil {
		t.Fatal("accepted hardlink")
	}
}

func TestRejectInvalidInputs(t *testing.T) {
	for _, base := range []string{"", "**", "main]\npermissions: write-all", "x.lock", "x..y", "main//dev", "x."} {
		if _, err := Render(oldPin, base, false); err == nil {
			t.Errorf("accepted base %s", base)
		}
	}
	out, err := Render(oldPin, "release/1.0", false)
	if err != nil || !bytes.Contains(out, []byte("['release/1.0']")) {
		t.Fatal(err)
	}
	for _, args := range [][]string{
		{"--pin", "main"}, {"--pin", strings.Repeat("0", 40)}, {"--pin", strings.ToUpper(oldPin)},
		{"--pin", oldPin, "--daily", "--base", "dev"}, {"--check"}, {"--pin", oldPin, "--bad"},
		{"--pin", oldPin, "--repo-path", ".", "--check", "--previous-pin", oldPin},
	} {
		if Run(config.Config{}, args) == nil {
			t.Errorf("accepted %v", args)
		}
	}
}

func TestLegacyHeaderUpgradeRequiresExactCaller(t *testing.T) {
	for _, daily := range []bool{false, true} {
		dir := t.TempDir()
		if err := os.Mkdir(filepath.Join(dir, ".git"), 0700); err != nil {
			t.Fatal(err)
		}
		path := filepath.Join(dir, Path)
		previous, err := Render(oldPin, "main", daily)
		if err != nil {
			t.Fatal(err)
		}
		legacy := bytes.Replace(previous, []byte(newHeader), []byte(oldHeader), 1)
		args := []string{"--daily", "--pin", nextPin, "--previous-pin", oldPin, "--repo-path", dir}
		if err = config.WriteFile(path, append(bytes.Clone(legacy), []byte("# extra\n")...)); err != nil {
			t.Fatal(err)
		}
		if run(args, io.Discard, io.Discard) == nil {
			t.Fatal("upgraded edited legacy workflow")
		}
		if err = config.WriteFile(path, legacy); err != nil {
			t.Fatal(err)
		}
		if err = run(args, io.Discard, io.Discard); err != nil {
			t.Fatal(err)
		}
		want, err := Render(nextPin, "main", true)
		if err != nil {
			t.Fatal(err)
		}
		got, err := os.ReadFile(filepath.Clean(path))
		if err != nil || !bytes.Equal(got, want) {
			t.Fatal("incorrect migrated caller", err)
		}
	}
}
