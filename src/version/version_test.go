package version

import (
	"os"
	"path/filepath"
	"testing"
)

func TestVersionAndTree(t *testing.T) {
	old := Source
	t.Cleanup(func() { Source = old })
	root := t.TempDir()
	write := func(name, value string) {
		p := filepath.Join(root, "src", name)
		if err := os.MkdirAll(filepath.Dir(p), 0700); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(p, []byte(value), 0600); err != nil {
			t.Fatal(err)
		}
	}
	if Check(root) == nil {
		t.Fatal("missing source accepted")
	}
	for _, invalid := range []string{"01.0.0", "latest", "2.1", "v1.0.0", "0.1.0.2"} {
		write("version/VERSION", invalid)
		if Check(root) == nil {
			t.Fatal(invalid)
		}
	}
	write("version/VERSION", Number())
	write("code.go", "package code")
	write("go.mod", "module example")
	n, hash, err := Inputs(root)
	if err != nil || n != Number() || Binary() == "" {
		t.Fatal(n, err)
	}
	if Check(root) == nil {
		t.Fatal("missing metadata accepted")
	}
	Source = hash
	write("code_test.go", "package code")
	if err = Check(root); err != nil {
		t.Fatal(err)
	}
	for _, change := range []string{"code.go", "go.mod", "go.sum", "version/VERSION"} {
		write(change, "2.0.1")
		if Check(root) == nil {
			t.Fatal(change)
		}
		_, Source, err = Inputs(root)
		if err != nil {
			t.Fatal(err)
		}
	}
}
