package main

import (
	"os"
	"path/filepath"
	"testing"

	"software-factory/version"
)

func TestBuild(t *testing.T) {
	root := t.TempDir()
	src := filepath.Join(root, "src")
	if err := os.MkdirAll(filepath.Join(src, "version"), 0700); err != nil {
		t.Fatal(err)
	}
	t.Chdir(src)
	t.Setenv("GOWORK", "off")
	if build() == nil {
		t.Fatal("missing release accepted")
	}
	for path, content := range map[string]string{
		"version/VERSION": "1.2.3\n",
		"go.mod":          "module example.com/fixture\n\ngo 1.26\n",
		"main.go":         "package main\nfunc main() {}\n",
	} {
		if err := os.WriteFile(filepath.Clean(path), []byte(content), 0600); err != nil {
			t.Fatal(err)
		}
	}
	if err := build(); err != nil {
		t.Fatal(err)
	}
	if info, err := os.Stat(filepath.Join(root, "bin", version.Binary())); err != nil || info.Size() == 0 {
		t.Fatal("missing binary", err)
	}
	if err := os.WriteFile("main.go", []byte("invalid source"), 0600); err != nil {
		t.Fatal(err)
	}
	if build() == nil {
		t.Fatal("failed build reported success")
	}
}
