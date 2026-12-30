//go:build windows

package spawn_test

import (
	"fmt"
	"os"
	"os/exec"
	"strings"
	"syscall"
	"testing"

	"golang.org/x/sys/windows"
	"software-factory/spawn"
)

var wantOrdinary = &syscall.SysProcAttr{HideWindow: true, CreationFlags: windows.CREATE_NO_WINDOW}
var wantDetached = &syscall.SysProcAttr{
	HideWindow:    true,
	CreationFlags: windows.DETACHED_PROCESS | windows.CREATE_NEW_PROCESS_GROUP | windows.CREATE_NO_WINDOW,
}

func consoleChild(t *testing.T, role string) *exec.Cmd {
	t.Helper()
	exe, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	cmd := &exec.Cmd{Path: exe, Args: []string{exe, "-test.run=^TestConsoleWindow$"}}
	cmd.Env = append(os.Environ(), "FACTORY_CONSOLE_TEST="+role)
	return cmd
}

func TestConsoleWindow(t *testing.T) {
	// x/sys/windows does not export these two console APIs.
	kernel := windows.NewLazySystemDLL("kernel32.dll")
	window := kernel.NewProc("GetConsoleWindow")
	switch os.Getenv("FACTORY_CONSOLE_TEST") {
	case "probe":
		hwnd, _, _ := window.Call()
		fmt.Println(hwnd != 0)
		os.Exit(0)
	case "parent":
		if hwnd, _, _ := window.Call(); hwnd != 0 {
			t.Fatal("detached launch allocated a console")
		}
		if ok, _, err := kernel.NewProc("FreeConsole").Call(); ok == 0 {
			t.Fatal("FreeConsole:", err)
		}
		if hwnd, _, _ := window.Call(); hwnd != 0 {
			t.Fatal("probe parent still has a console")
		}
		check := func(cmd *exec.Cmd, want string) {
			t.Helper()
			out, err := cmd.CombinedOutput()
			if err != nil || strings.TrimSpace(string(out)) != want {
				t.Fatalf("expected console=%s, got %q (%v)", want, out, err)
			}
		}
		check(spawn.NoConsole(consoleChild(t, "probe")), "false")
		check(consoleChild(t, "probe"), "true") // Deliberately unwrapped control.
	default:
		// Never detach the test runner itself from its console.
		if out, err := spawn.Detached(consoleChild(t, "parent")).CombinedOutput(); err != nil {
			t.Fatalf("console probe: %s (%v)", out, err)
		}
	}
}
