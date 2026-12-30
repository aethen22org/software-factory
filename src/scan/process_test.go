package scan

import (
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"testing"
	"time"

	"software-factory/spawn"
)

const workerLog = "runs/fixture-coding-1.out"

// A short-lived launcher calls startWorker with only a link to this test
// executable on PATH. The worker waits for the test to confirm launcher exit.
func TestMain(m *testing.M) {
	if len(os.Args) < 2 || os.Getenv("FACTORY_WORKER_FIXTURE") != "1" {
		os.Exit(m.Run())
	}
	switch os.Args[1] {
	case "launch":
		pid, err := startWorker(worker{worktree: ".", output: workerLog})
		if err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		fmt.Println(pid)
		os.Exit(0)
	case "chat":
		for range 500 {
			if _, err := os.Stat("launcher-exited"); err == nil {
				fmt.Fprintln(os.Stdout, os.Getpid())
				fmt.Fprintln(os.Stderr, "finished")
				os.Exit(0)
			}
			time.Sleep(10 * time.Millisecond)
		}
	}
	os.Exit(1)
}

func TestDetachedWorker(t *testing.T) {
	exe, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	bin, dir := t.TempDir(), t.TempDir()
	name := "hermes"
	if runtime.GOOS == "windows" {
		name += ".exe"
	}
	if err = os.Link(exe, filepath.Join(bin, name)); err != nil {
		t.Fatal(err)
	}
	if err = os.Mkdir(filepath.Join(dir, "runs"), 0700); err != nil {
		t.Fatal(err)
	}
	launcher := spawn.NoConsole(&exec.Cmd{
		Path: exe, Args: []string{exe, "launch"}, Dir: dir,
		// Both children run this test binary. Keep coverage warnings out of
		// the launcher's PID output and the worker's combined log.
		Env: []string{"FACTORY_WORKER_FIXTURE=1", "PATH=" + bin, "GOCOVERDIR=" + t.TempDir()},
	})
	out, err := launcher.CombinedOutput()
	if err != nil {
		t.Fatalf("launcher: %s (%v)", out, err)
	}
	pid, err := strconv.Atoi(strings.TrimSpace(string(out)))
	if err != nil || probePID(pid) != alive {
		t.Fatalf("worker not alive after launcher exit: %q", out)
	}
	if err = os.WriteFile(filepath.Join(dir, "launcher-exited"), nil, 0600); err != nil {
		t.Fatal(err)
	}
	logPath := filepath.Join(dir, workerLog)
	want := fmt.Sprintf("%d\nfinished\n", pid)
	for range 500 {
		data, err := os.ReadFile(filepath.Clean(logPath))
		if err == nil && string(data) == want {
			return
		}
		time.Sleep(10 * time.Millisecond)
	}
	t.Fatal("worker did not write stdout and stderr after launcher exit")
}
