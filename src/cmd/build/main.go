// Run from src with go run ./cmd/build. No binaries are copied into Git.
package main

import (
	"fmt"
	"os"
	"os/exec"
	"path/filepath"

	"software-factory/spawn"
	"software-factory/version"
)

func build() error {
	root, err := filepath.Abs("..")
	if err != nil {
		return err
	}
	n, digest, err := version.Inputs(root)
	if err != nil {
		return err
	}
	dest := filepath.Join(root, "bin", version.Binary())
	if err = os.MkdirAll(filepath.Dir(dest), 0700); err != nil {
		return err
	}
	cmd := spawn.NoConsole(exec.Command("go", "build", "-mod=readonly", "-trimpath", "-buildvcs=false"))
	cmd.Args = append(cmd.Args, "-ldflags", "-X software-factory/version.Source="+digest, "-o", dest, ".")
	cmd.Stdout, cmd.Stderr = os.Stdout, os.Stderr
	if err = cmd.Run(); err != nil {
		return err
	}
	fmt.Printf("Built %s %s (%s)\n", dest, n, digest[:12])
	return nil
}
func main() {
	if err := build(); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
