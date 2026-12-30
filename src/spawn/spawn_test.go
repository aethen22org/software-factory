package spawn_test

import (
	"fmt"
	"go/ast"
	"go/parser"
	"go/token"
	"os"
	"os/exec"
	"path"
	"reflect"
	"slices"
	"strconv"
	"strings"
	"testing"

	"software-factory/spawn"
)

func TestCommandAttributes(t *testing.T) {
	ordinary, worker := new(exec.Cmd), new(exec.Cmd)
	if spawn.NoConsole(ordinary) != ordinary || !reflect.DeepEqual(ordinary.SysProcAttr, wantOrdinary) {
		t.Fatalf("ordinary command: %+v", ordinary.SysProcAttr)
	}
	if spawn.Detached(worker) != worker || !reflect.DeepEqual(worker.SysProcAttr, wantDetached) {
		t.Fatalf("worker: %+v", worker.SysProcAttr)
	}
	if manager := spawn.DetachedAttr(); manager == worker.SysProcAttr || !reflect.DeepEqual(manager, wantDetached) {
		t.Fatalf("manager: %+v", manager)
	}
}

func TestProductionSpawns(t *testing.T) {
	cmd := spawn.NoConsole(exec.Command("git", "ls-files", "-z", "--", "*.go", ":!src/spawn/**", ":!*_test.go"))
	cmd.Dir = "../.."
	out, err := cmd.Output()
	if err != nil || len(out) == 0 {
		t.Fatalf("cannot enumerate tracked Go sources: %v", err)
	}
	root, err := os.OpenRoot(cmd.Dir)
	if err != nil {
		t.Fatal(err)
	}
	defer root.Close()
	for name := range strings.SplitSeq(strings.TrimSuffix(string(out), "\x00"), "\x00") {
		data, err := root.ReadFile(name)
		if err != nil {
			t.Fatal(err)
		}
		for _, location := range unrouted(t, name, data) {
			t.Errorf("%s: construct child processes through software-factory/spawn", location)
		}
	}
}

type imports map[string]string

func (packages imports) callee(call *ast.CallExpr) string {
	sel, ok := ast.Unparen(call.Fun).(*ast.SelectorExpr)
	if !ok {
		return ""
	}
	pkg, ok := sel.X.(*ast.Ident)
	if !ok {
		return ""
	}
	return packages[pkg.Name] + "." + sel.Sel.Name
}

// Parse all platforms, including files excluded by the current build tags.
func unrouted(t *testing.T, name string, data []byte) []string {
	t.Helper()
	positions := token.NewFileSet()
	file, err := parser.ParseFile(positions, name, data, parser.SkipObjectResolution)
	if err != nil {
		t.Fatal(err)
	}
	packages := imports{}
	for _, imp := range file.Imports {
		pkg, err := strconv.Unquote(imp.Path.Value)
		if err != nil {
			t.Fatal(err)
		}
		alias := path.Base(pkg)
		if imp.Name != nil {
			alias = imp.Name.Name
		}
		if alias == "." && (pkg == "os/exec" || pkg == "os") {
			t.Errorf("%s: qualify process calls so the spawn guard can check them", positions.Position(imp.Pos()))
		}
		packages[alias] = pkg
	}
	// Preorder visits a wrapper before its argument. Only mark the exact
	// expression it wraps, not other calls on the same line or nested inside it.
	wrapped := map[ast.Expr]bool{}
	var bad []string
	for node := range ast.Preorder(file) {
		call, ok := node.(*ast.CallExpr)
		if !ok {
			continue
		}
		switch packages.callee(call) {
		case "software-factory/spawn.NoConsole", "software-factory/spawn.Detached":
			if len(call.Args) == 1 {
				wrapped[ast.Unparen(call.Args[0])] = true
			}
			continue
		case "os/exec.Command", "os/exec.CommandContext":
			if wrapped[call] {
				continue
			}
		case "os.StartProcess":
			if packages.detachedProcess(call) {
				continue
			}
		default:
			continue
		}
		pos := positions.Position(call.Pos())
		bad = append(bad, fmt.Sprintf("%s:%d", name, pos.Line))
	}
	return bad
}

func (packages imports) detachedProcess(call *ast.CallExpr) bool {
	if len(call.Args) != 3 {
		return false
	}
	addr, ok := ast.Unparen(call.Args[2]).(*ast.UnaryExpr)
	if !ok || addr.Op != token.AND {
		return false
	}
	attrs, ok := ast.Unparen(addr.X).(*ast.CompositeLit)
	if !ok {
		return false
	}
	for _, field := range attrs.Elts {
		kv, ok := field.(*ast.KeyValueExpr)
		if !ok {
			continue
		}
		key, _ := kv.Key.(*ast.Ident)
		value, _ := ast.Unparen(kv.Value).(*ast.CallExpr)
		if key != nil && key.Name == "Sys" && value != nil && packages.callee(value) == "software-factory/spawn.DetachedAttr" {
			return true
		}
	}
	return false
}

func TestRejectUnroutedSpawns(t *testing.T) {
	source := `package fixture
import "os"
import "software-factory/spawn"
import run "os/exec"
func launch() {
	spawn.NoConsole(run.Command("ok")); run.Command("bad")
	run.CommandContext(ctx, "bad") // spawn.Detached(...)
	os.StartProcess(exe, args, &os.ProcAttr{Sys: nil})
	spawn.Detached(
		run.Command("ok"))
	os.StartProcess(exe, args, &os.ProcAttr{Sys: spawn.DetachedAttr()})
}`
	want := []string{"fixture.go:6", "fixture.go:7", "fixture.go:8"}
	if got := unrouted(t, "fixture.go", []byte(source)); !slices.Equal(got, want) {
		t.Fatalf("unrouted: got %v, want %v", got, want)
	}
}
