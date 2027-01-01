package runner

import (
	"context"
	"errors"
	"os"
	"os/exec"
	"strings"
	"testing"
	"time"
)

func TestWatchEnrolledPrivateOnly(t *testing.T) {
	cfg, _ := watcherFixture(t)
	const product = "aethen22org/product"
	cfg.CIRepositories["Aethen22org/Product"] = pin
	cfg.CIRepositories["owner/ignored"] = pin
	data := "gate_owner: owner\nci_repositories:\n  " + repository + ": " + pin + "\n  Aethen22org/Product: " + pin + "\n  owner/ignored: " + pin + "\n"
	put(t, cfg.File, data)
	if err := touch(cfg, tick, func() error { return nil }); err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	m, page := runnerFixture(t)
	m.cfg, m.options = cfg, options{repo: repository, mode: "factory"}
	private, registered, retired := false, false, false
	docker := m.cmd
	m.cmd = func(ctx context.Context, args ...string) (*exec.Cmd, error) {
		if args[0] == "docker" {
			return docker(ctx, args...)
		}
		method, url := args[3], args[4]
		var reply string
		switch {
		case url == "repos/"+repository:
			reply = strings.Replace(privateRepo, "true", "false", 1)
		case strings.HasPrefix(url, "repos/"+product):
			path := strings.TrimPrefix(url, "repos/"+product)
			if method == "DELETE" && path == runnerPath(37) {
				retired = true
				cancel()
				return helperCommand("ready"), nil
			}
			value, ok := page[path]
			if !ok {
				t.Fatal("unexpected target", url)
			}
			reply = strings.ReplaceAll(value, repository, product)
			if !private {
				reply = strings.Replace(reply, "true", "false", 1)
			}
			if method == "POST" {
				registered = true
			}
		default:
			t.Fatal("unexpected repository", url)
		}
		cmd := helperCommand("json")
		cmd.Env = append(cmd.Env, "TEST_RUNNER_JSON="+reply)
		return cmd, nil
	}
	if err := m.start(ctx); err != nil || registered || page["commands"] != "" {
		t.Fatal("all hosted repositories should exit idle", err)
	}
	private = true
	work := page[running]
	page[running] = emptyQueue
	idle, stop := context.WithTimeout(ctx, 10*time.Second)
	defer stop()
	if err := m.start(idle); err != nil || registered {
		t.Fatal("idle installed watcher should exit between ticks", err)
	}
	page[running] = work
	if err := m.start(ctx); !errors.Is(err, context.Canceled) || !registered || !retired {
		t.Fatal("missing verified private runner", registered, retired, err)
	}
	put(t, cfg.File, strings.Replace(data, "Product: "+pin, "Product: "+strings.Repeat("b", 64), 1))
	if leaseValid(cfg) {
		t.Fatal("stale product pin did not expire")
	}
	if _, err := os.Stat(beatPath(cfg)); err != nil {
		t.Fatal(err)
	}
}
