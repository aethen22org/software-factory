// Package spawn configures non-interactive factory children at construction time.
package spawn

import "os/exec"

// Detached prepares a long-lived child to run independently of its launcher.
func Detached(cmd *exec.Cmd) *exec.Cmd {
	cmd.SysProcAttr = DetachedAttr()
	return cmd
}
