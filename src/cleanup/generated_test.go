package cleanup

import (
	"os"
	"os/exec"
	"path/filepath"
	"testing"

	"software-factory/version"
)

const sampleProfile = "mode: set\nsoftware-factory/cleanup/item.go:1.2,3.4 1 1\n"

func testBinary(t *testing.T, dest string) {
	t.Helper()
	dir := t.TempDir()
	write(t, filepath.Join(dir, "go.mod"), "module software-factory\n\ngo 1.26\n")
	write(t, filepath.Join(dir, "main.go"), "package main\nfunc main(){ panic(\"never execute\") }\n")
	cmd := exec.Command("go", "build", "-buildvcs=false", "-o", "fixture", ".")
	cmd.Dir = dir
	cmd.Env = append(os.Environ(), "GOWORK=off", "GOPROXY=off")
	if out, err := cmd.CombinedOutput(); err != nil {
		t.Fatal(err, string(out))
	}
	must(t, os.MkdirAll(filepath.Dir(dest), 0700))
	must(t, os.Rename(filepath.Join(dir, "fixture"), dest))
}

func TestFactoryWorktreeOutputs(t *testing.T) {
	f := localFixture(t, true)
	p := f.p
	must(t, p.load())
	it := p.items[key]
	write(t, filepath.Join(f.root, ".git", "info", "exclude"), "/bin/\ncoverage.out\n")
	testBinary(t, filepath.Join(f.wt, "bin", version.Binary()))
	profile := write(t, filepath.Join(f.wt, coverageFile), sampleProfile)
	if _, err := p.checkout(it); err == nil {
		t.Fatal("foreign worktree accepted")
	}
	it.repo = "aethen22org/software-factory"
	if _, err := p.checkout(it); err == nil {
		t.Fatal("wrong checkout root accepted")
	}
	p.cfg.Root = f.root
	c, err := p.checkout(it)
	must(t, err)
	if c.binary.id == "" || c.coverage.id == "" || c.spec.id == "" {
		t.Fatal("missing artifact identity")
	}
	it.checkout = c
	must(t, p.check(key, it))
	must(t, p.removeWorktree(key, it))
	if p.counts[filesRemoved] != 3 || !exists(f.wt) {
		t.Fatal("preview counts or side effects")
	}
	write(t, profile, sampleProfile+"software-factory/main.go:1.1,2.2 1 0\n")
	if p.check(key, it) == nil {
		t.Fatal("replacement after preview accepted")
	}
	notes := write(t, filepath.Join(f.wt, "bin", "notes"), "private")
	if _, err := p.checkout(it); err == nil {
		t.Fatal("extra ignored file accepted")
	}
	must(t, os.Remove(notes))
	runGit(t, f.wt, "add", "-f", coverageFile)
	runGit(t, f.wt, "commit", "-m", "track profile")
	if _, err := p.checkout(it); err == nil {
		t.Fatal("tracked profile accepted as a disposable output")
	}
}

func TestRejectUnverifiedOutputs(t *testing.T) {
	root := t.TempDir()
	path := filepath.Join(root, coverageFile)
	const ignored = "!! " + coverageFile + "\x00"
	for _, invalid := range []string{"mode: set\n", sampleProfile + "private notes\n",
		"mode: set\nother/main.go:1.2,3.4 1 1\n", "mode: set\nsoftware-factory/../other.go:1.2,3.4 1 1\n"} {
		write(t, path, invalid)
		if checkStatus(root, ignored, "", &checkout{}) == nil {
			t.Fatal("invalid profile accepted", invalid)
		}
	}
	write(t, path, sampleProfile)
	if checkStatus(root, ignored, "", nil) == nil {
		t.Fatal("clone accepted ignored file")
	}
	bin := "bin/" + version.Binary()
	write(t, filepath.Join(root, bin), "personal")
	for _, status := range []string{"!! " + bin + "\x00", "?? " + coverageFile + "\x00", "A  " + coverageFile + "\x00", ignored + ignored} {
		if checkStatus(root, status, "", &checkout{}) == nil {
			t.Fatal("unverified output accepted", status)
		}
	}
	if err := os.Link(path, filepath.Join(root, "other")); err == nil && checkStatus(root, ignored, "", &checkout{}) == nil {
		t.Fatal("linked profile accepted")
	}
	linked := t.TempDir()
	target := write(t, filepath.Join(linked, "outside", "coverage.out"), sampleProfile)
	if err := os.Symlink(filepath.Dir(target), filepath.Join(linked, "src")); err == nil && checkStatus(linked, ignored, "", &checkout{}) == nil {
		t.Fatal("redirected profile accepted")
	}
}
