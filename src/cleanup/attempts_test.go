package cleanup

import (
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestInspectAttempts(t *testing.T) {
	dir := t.TempDir()
	p := &plan{}
	p.cfg.State, p.cfg.Runs = filepath.Join(dir, "state"), filepath.Join(dir, "runs")
	name := safe(key) + "-"
	prompt := "Assignment\r\nRun data: {\"ci_failed_head\":\"" + strings.Repeat("a", 40) + "\",\"title\":\"private\"}\r\nRun data: {}"
	write(t, filepath.Join(p.cfg.State, name+"coding-2.prompt"), prompt)
	write(t, filepath.Join(p.cfg.State, name+"coding-10.prompt"), "Run data: {}")
	write(t, filepath.Join(p.cfg.Runs, name+"review-recheck-1.out"), "private unfinished output")
	write(t, filepath.Join(p.cfg.Runs, name+"coding-2.out"), "$ git status\n$ git status 1.3s\n✗ $ private [BLOCKED: secret]\n"+
		"Resume this session with:\nSession: private\nDuration: 2m 8s\nMessages: 8 (1 user, 6 tool calls)")
	write(t, filepath.Join(p.cfg.State, name+"coding-2.md"), "private")
	files, err := p.scratch(key)
	must(t, err)
	files[filepath.Join(p.cfg.Runs, safe(key+"0")+"-coding-1.out")] = stamp{}
	got, err := inspectAttempts(key, files)
	must(t, err)
	if len(got) != 3 {
		t.Fatal(got)
	}
	a, b, c := got[0], got[1], got[2]
	if a.Stage != "coding" || a.Attempt != 2 || a.Mode != "ci-repair" || a.PromptBytes != int64(len(prompt)) || a.MissingOutput || a.MissingPrompt {
		t.Fatal(a)
	}
	if a.Incomplete || a.Duration != 128 || a.ToolCalls != 6 || a.RepeatedCommands != 1 || a.BlockedCommands != 1 {
		t.Fatal(a)
	}
	if b.Attempt != 10 || !b.MissingOutput || b.Incomplete || b.Mode != "standard" {
		t.Fatal(b)
	}
	if c.Stage != "review-recheck" || c.Attempt != 1 || !c.MissingPrompt || !c.Incomplete || c.MissingOutput {
		t.Fatal(c)
	}
	data, err := json.Marshal(got)
	must(t, err)
	for _, s := range []string{"private", "secret", "git status", "Run data", name, "aaaaaa"} {
		if strings.Contains(string(data), s) {
			t.Error("leaked worker contents or identifiers")
		}
	}
}

func TestAssignmentMode(t *testing.T) {
	for prompt, want := range map[string]string{
		"": "unknown", "Run data: null": "unknown", "Run data: broken": "unknown",
		"Run data: {\"verify_head\":\"" + strings.Repeat("b", 40) + "\"}": "verify-head",
		`Run data: {"repair":{"H":"private"}}`:                            "repair",
		`Run data: {"ci_quality":true,"title":"verify_head"}`:             "standard",
	} {
		if got := assignmentMode([]byte(prompt)); got != want {
			t.Errorf("got %s, want %s", got, want)
		}
	}
}

func TestAttemptReadRefusesLostEvidence(t *testing.T) {
	path := write(t, filepath.Join(t.TempDir(), safe(key)+"-triage-1.out"), "original")
	check := func() stamp {
		t.Helper()
		s, err := file(path)
		must(t, err)
		return s
	}
	reject := func(s stamp) {
		t.Helper()
		if got, err := inspectAttempts(key, map[string]stamp{path: s}); !errors.Is(err, errInvalidFile) || got != nil {
			t.Fatal("accepted unverifiable evidence")
		}
	}
	original := check()
	must(t, os.Truncate(path, maxAttemptBytes+1))
	reject(original)
	reject(check())
	must(t, os.Remove(path))
	reject(original)
}
