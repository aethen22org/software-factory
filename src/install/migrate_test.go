package install

import (
	"bytes"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestPreserveAndRestore(t *testing.T) {
	cfg, origin := fixture(t)
	root := cfg.Root
	upstream := filepath.Join(filepath.Dir(root), "upstream")
	git(t, root, "clone", "--quiet", origin, upstream)
	git(t, upstream, "rm", "-q", "logs/progress.jsonl", "docs/specs/demo.md")
	git(t, upstream, "commit", "-m", "make progress local-only")
	git(t, upstream, "push", "origin", "main")
	git(t, root, "fetch", "origin")
	write(t, root, "logs/progress.jsonl", "old\nmore work\n")
	var out bytes.Buffer
	actions := func(option string) {
		t.Helper()
		out.Reset()
		if err := run(cfg, []string{option, "--writers-stopped"}, &out, nil, nil); err != nil {
			t.Fatal(err)
		}
	}
	actions("--restore-untracked")
	if !strings.Contains(out.String(), "no snapshot") {
		t.Fatal(out.String())
	}
	actions("--preserve-untracked")
	if !strings.Contains(out.String(), "preserved=2") {
		t.Fatal(out.String())
	}
	actions("--preserve-untracked")
	git(t, root, "merge", "--ff-only", "origin/main")
	write(t, root, "docs/specs/demo.md", "newer")
	actions("--restore-untracked")
	if !strings.Contains(out.String(), "kept-newer") || !strings.Contains(out.String(), "restored=1") {
		t.Fatal(out.String())
	}
	if contents(t, root, "logs/progress.jsonl") != "old\nmore work\n" || contents(t, root, "docs/specs/demo.md") != "newer" {
		t.Fatal("data lost")
	}
	if err := os.Remove(filepath.Join(root, "docs/specs/demo.md")); err != nil {
		t.Fatal(err)
	}
	actions("--restore-untracked")
	if contents(t, root, "docs/specs/demo.md") != "draft" {
		t.Fatal("missing draft")
	}
	actions("--restore-untracked")
	if !strings.Contains(out.String(), "restored=0") {
		t.Fatal(out.String())
	}
	if err := migrateLocked(root, false, io.Discard); err == nil {
		t.Fatal("replaced existing manifest")
	}
}

func TestMigrationRejectsTamper(t *testing.T) {
	root := t.TempDir()
	const name = "logs/active"
	path := write(t, root, name, "before")
	id, err := fileID(path)
	if err != nil {
		t.Fatal(err)
	}
	r := &record{ID: id}
	home := filepath.Join(root, "snapshot")
	if changed, err := moveFile(root, home, name, r, false); !changed || err != nil {
		t.Fatal(changed, err)
	}
	write(t, home, name, "tampered")
	if _, err := moveFile(root, home, name, r, true); err == nil {
		t.Fatal("unverified restore")
	}
	if _, err := moveFile(root, home, "../other", r, false); err == nil {
		t.Fatal("unsafe name")
	}
	if _, err := repository(root).removed("not a commit", "also invalid"); err == nil {
		t.Fatal("invalid commits")
	}
}
