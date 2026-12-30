//go:build !windows

package spawn_test

import "syscall"

var wantOrdinary *syscall.SysProcAttr
var wantDetached = &syscall.SysProcAttr{Setsid: true}
