package install

import (
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	"software-factory/version"
)

func TestRefreshRequiresConfirmedMain(t *testing.T) {
	cfg, _ := fixture(t)
	root := cfg.Root
	write(t, root, ".git/info/exclude", "/bin/\n/state/\n/src/*.ignored\n")
	repo := repository(root)
	base := git(t, root, "rev-parse", "HEAD")
	git(t, root, "switch", "-c", "candidate")
	write(t, root, "src/main.go", "package main")
	git(t, root, "add", "src/main.go")
	git(t, root, "commit", "-m", "release")
	git(t, root, "push", "origin", "HEAD:main")
	tip := git(t, root, "rev-parse", "HEAD")
	hold := func(sha string) {
		t.Helper()
		start := git(t, root, "rev-parse", "HEAD")
		if err := repo.fastForward(cfg, sha); err == nil || git(t, root, "rev-parse", "HEAD") != start {
			t.Fatal("unsafe refresh", err)
		}
	}
	hold(tip) // wrong branch
	git(t, root, "switch", "main")
	hold(base) // stale approval
	write(t, root, tick, "operator change")
	hold(tip)
	write(t, root, tick, sampleTick)
	for range 2 { // a retry after the first fast-forward must be harmless
		if err := repo.fastForward(cfg, tip); err != nil {
			t.Fatal(err)
		}
	}
	write(t, root, "src/local.ignored", "do not build")
	hold(tip)
	git(t, root, "commit", "--allow-empty", "-m", "ahead of remote")
	hold(tip)
}

func TestRefreshChecksManagedFilesAtExactMerge(t *testing.T) {
	cfg, _ := fixture(t)
	sha := git(t, cfg.Root, "rev-parse", "HEAD")
	t.Setenv("FACTORY_MERGED_SHA", strings.Repeat("a", 40))
	if err := run(cfg, nil, io.Discard, trusted, nil); err == nil {
		t.Fatal("installed an unexpected commit")
	}
	t.Setenv("FACTORY_MERGED_SHA", sha)
	if err := run(cfg, nil, io.Discard, trusted, nil); err != nil {
		t.Fatal(err)
	}
	receipt := contents(t, cfg.Root, "logs/progress.jsonl")
	if !strings.Contains(receipt, `"sha":"`+sha+`"`) || !strings.Contains(receipt, `"kind":"sync"`) {
		t.Fatal("missing release receipt")
	}
	write(t, cfg.Home, "scripts/"+marker, "drift")
	if err := verifyRefresh(cfg, sha); err == nil {
		t.Fatal("ignored marker drift")
	}
}

func TestRefreshMarkerRetriesWithoutTrustingAnotherRepo(t *testing.T) {
	cfg, _ := fixture(t)
	cfg.Installed = true
	cfg.Bin = filepath.Join(cfg.Home, runtimeDir, "bin")
	exe := filepath.Join(cfg.Bin, version.Binary())
	if handled, err := ResumeRefresh(cfg, exe); handled || err != nil {
		t.Fatal("ordinary tick interrupted")
	}
	if err := QueueRefresh(cfg, "invalid"); err == nil {
		t.Fatal("invalid marker")
	}
	sha := git(t, cfg.Root, "rev-parse", "HEAD")
	if err := QueueRefresh(cfg, sha); err != nil {
		t.Fatal(err)
	}
	path := filepath.Join(cfg.State, refreshFile)
	if err := refresh(cfg, path); err == nil || !strings.Contains(err.Error(), "factory origin") {
		t.Fatal("accepted a different repository", err)
	}
	if contents(t, cfg.State, refreshFile) != sha {
		t.Fatal("lost the pending release")
	}
	write(t, cfg.State, refreshFile, "bad")
	if err := refresh(cfg, path); err == nil {
		t.Fatal("accepted damaged marker")
	}
}

func TestRefreshBuildAndSync(t *testing.T) {
	cfg, _ := fixture(t)
	t.Setenv("GOPROXY", "off")
	t.Setenv("GOTOOLCHAIN", "local")
	write(t, cfg.Root, "src/go.mod", "module fixture\n\ngo 1.26\n")
	// This tiny local release records the order of the two commands. Never
	// run the real installer or reach GitHub from the build test.
	file := "src/cmd/build/main.go"
	write(t, cfg.Root, file, `package main
import ("os"; "strings")
func main() {
	if len(os.Args)==1 {
		exe,_:=os.Executable()
		data,_:=os.ReadFile(exe)
		if os.WriteFile("../bin/`+version.Binary()+`",data,0700)!=nil {os.Exit(1)}
		return
	}
	if os.Getenv("FACTORY_REPO")!="" || (os.Getenv("FACTORY_ORCHESTRATOR")=="1")!=(os.Args[1]=="sync-runtime") {os.Exit(2)}
	data,_:=os.ReadFile("commands")
	line:=strings.Join(os.Args[1:]," ")+" "+os.Getenv("FACTORY_MERGED_SHA")+"\n"
	if os.WriteFile("commands",append(data,line...),0600)!=nil {os.Exit(3)}
}`)
	if err := os.Remove(filepath.Join(cfg.Root, "bin", version.Binary())); err != nil {
		t.Fatal(err)
	}
	sha := strings.Repeat("b", 40)
	if err := buildAndSync(cfg, sha); err != nil {
		t.Fatal(err)
	}
	if got := contents(t, cfg.Root, "commands"); got != "version --check "+sha+"\nsync-runtime "+sha+"\n" {
		t.Fatal(got)
	}
	t.Run("local SDK outside PATH", func(t *testing.T) {
		out, err := exec.Command("go", "env", "GOROOT").Output()
		if err != nil {
			t.Fatal(err)
		}
		root := strings.TrimSpace(string(out))
		local := filepath.Join(cfg.Root, "state", "tools", "go", "bin")
		if err := os.CopyFS(local, os.DirFS(filepath.Join(root, "bin"))); err != nil {
			t.Fatal(err)
		}
		t.Setenv("GOROOT", root)
		t.Setenv("PATH", t.TempDir())
		if err := buildAndSync(cfg, sha); err != nil {
			t.Fatal(err)
		}
	})
	write(t, cfg.Root, file, "invalid")
	if err := buildAndSync(cfg, sha); err == nil {
		t.Fatal("ignored build failure")
	}
}
