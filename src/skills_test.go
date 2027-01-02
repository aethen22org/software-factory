package main

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func skillText(t *testing.T, name string) string {
	t.Helper()
	path := filepath.Join("..", "skills", name, "SKILL.md")
	data, err := os.ReadFile(filepath.Clean(path))
	if err != nil {
		t.Fatal(err)
	}
	body := string(data)
	if name == "software-factory" {
		// Only the fenced query goes into the generated worker prompt.
		_, query, _ := strings.Cut(body, "```factory-worker")
		body, _, _ = strings.Cut(query, "```")
	}
	return strings.Join(strings.Fields(body), " ")
}

func TestScopeBlockerInstructions(t *testing.T) {
	for _, name := range []string{"software-factory", "factory-adversary", "factory-review", "factory-coding"} {
		body := skillText(t, name)
		required := []string{"Factory blocker: <id> expand approved scope to <path>", "--status blocked", "receipt or lock release"}
		if name != "factory-review" {
			required = append(required, "scope authorization", "unchanged PR head", "every outstanding ID",
				"Skip duplicate suite runs, tool probes and PR reports", "Never reuse a receipt")
		}
		for _, rule := range required {
			if !strings.Contains(body, rule) {
				t.Errorf("%s missing %q", name, rule)
			}
		}
	}
}

func TestSpecChecksScopeBeforeDelivery(t *testing.T) {
	before, _, found := strings.Cut(skillText(t, "factory-spec"), "Paste the WHOLE spec")
	if !found {
		t.Fatal("missing spec delivery step")
	}
	for _, rule := range []string{"every test, path and command", "callers and shared fixtures", "runs/wt-*",
		"all packages", "triage comment ID", "extra path in scope or narrow the criterion", "keep the draft and lock", "factory:spec-approval"} {
		if !strings.Contains(before, rule) {
			t.Errorf("missing pre-delivery check %q", rule)
		}
	}
}

func TestWorkerExitInstructions(t *testing.T) {
	for _, stage := range []string{"triage", "spec"} {
		body := skillText(t, "factory-"+stage)
		for _, rule := range []string{"--verify-" + stage, "before posting", "Post the verified file once", "exit immediately without another tool call", "The scanner verifies"} {
			_, rest, found := strings.Cut(body, rule)
			if !found {
				t.Fatalf("%s missing or out of order %q", stage, rule)
			}
			body = rest
		}
	}
	query := skillText(t, "software-factory")
	for _, rule := range []string{"Leave readback, labels, lock release and success logging to the scanner",
		"before logging success", "Except for successful issue triage and spec, log once as your final tool call"} {
		if !strings.Contains(query, rule) {
			t.Errorf("worker query missing %q", rule)
		}
	}
}
