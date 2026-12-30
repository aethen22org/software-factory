// Package host resolves the limited set of host commands used by the runner and pilot.
package host

import (
	"context"
	"errors"
	"os"
	"os/exec"
	"path/filepath"

	"software-factory/spawn"
)

// Command never invokes a shell or searches the working directory for a program.
func Command(ctx context.Context, args ...string) (*exec.Cmd, error) {
	var cmd *exec.Cmd
	switch {
	case len(args) >= 2 && args[0] == "gh" && args[1] == "api":
		cmd = spawn.NoConsole(exec.CommandContext(ctx, "gh", "api"))
	case len(args) >= 3 && args[0] == "gh" && args[1] == "repo" && args[2] == "list":
		cmd = spawn.NoConsole(exec.CommandContext(ctx, "gh", "repo", "list"))
	case len(args) >= 3 && args[0] == "gh" && args[1] == "run" && args[2] == "download":
		cmd = spawn.NoConsole(exec.CommandContext(ctx, "gh", "run", "download"))
	case len(args) >= 2 && args[0] == "docker" && dockerCommand(args[1:]):
		cmd = spawn.NoConsole(exec.CommandContext(ctx, "docker"))
	default:
		return nil, errors.New("unsupported host command")
	}
	if cmd.Err != nil {
		return nil, cmd.Err
	}
	path, err := filepath.EvalSymlinks(cmd.Path)
	if err != nil {
		return nil, err
	}
	here, err := os.Stat(".")
	if err != nil {
		return nil, err
	}
	dir, err := os.Stat(filepath.Dir(path))
	if err != nil || !filepath.IsAbs(path) || os.SameFile(dir, here) {
		return nil, errors.New("refusing untrusted host executable")
	}
	cmd.Args = append(cmd.Args, args[len(cmd.Args):]...)
	return cmd, nil
}

func dockerCommand(args []string) bool {
	switch args[0] {
	case "compose", "info", "build", "run":
		return true
	case "image":
		return len(args) > 1 && args[1] == "inspect"
	}
	return false
}
