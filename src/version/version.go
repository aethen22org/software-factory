// Package version ties a stable semantic release to its exact build inputs.
package version

import (
	"crypto/sha256"
	_ "embed"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"regexp"
	"runtime"
	"strings"
)

//go:embed VERSION
var release string

// Source is supplied by the release build. A plain go build is unverified.
var Source string
var semver = regexp.MustCompile("^(0|[1-9][0-9]*)[.](0|[1-9][0-9]*)[.](0|[1-9][0-9]*)$")

func Number() string { return strings.TrimSpace(release) }
func Binary() string {
	if runtime.GOOS == "windows" {
		return "factory.exe"
	}
	return "factory"
}

func Inputs(root string) (string, string, error) {
	tree := os.DirFS(filepath.Join(root, "src"))
	data, err := fs.ReadFile(tree, "version/VERSION")
	if err != nil {
		return "", "", err
	}
	n := strings.TrimSpace(string(data))
	if !semver.MatchString(n) {
		return "", "", errors.New("VERSION must be MAJOR.MINOR.PATCH without leading zeros")
	}
	hash := sha256.New()
	err = fs.WalkDir(tree, ".", func(path string, d fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		if d.IsDir() || !input(path) {
			return nil
		}
		if !d.Type().IsRegular() {
			return fmt.Errorf("invalid build input %s", path)
		}
		b, err := fs.ReadFile(tree, path)
		if err != nil {
			return err
		}
		fmt.Fprintf(hash, "%s %d\n", path, len(b))
		hash.Write(b)
		return nil
	})
	return n, fmt.Sprintf("%x", hash.Sum(nil)), err
}

func input(path string) bool {
	return path == "go.mod" || path == "go.sum" || path == "version/VERSION" || strings.HasSuffix(path, ".go") && !strings.HasSuffix(path, "_test.go")
}
func Check(root string) error {
	n, digest, err := Inputs(root)
	if err != nil {
		return err
	}
	if n != Number() || Source == "" || Source != digest {
		return fmt.Errorf("factory %s is stale or unverified, rebuild %s from %s", Number(), n, root)
	}
	return nil
}
