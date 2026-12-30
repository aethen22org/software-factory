package progress

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	"software-factory/config"
)

func testConfig(t *testing.T) config.Config {
	t.Helper()
	root := t.TempDir()
	return config.Config{Root: root, Progress: filepath.Join(root, "logs", "progress.jsonl")}
}

func last(t *testing.T, cfg config.Config) map[string]any {
	t.Helper()
	raw, err := os.ReadFile(cfg.Progress)
	if err != nil {
		t.Fatal(err)
	}
	lines := strings.Split(strings.TrimSpace(string(raw)), "\n")
	var row map[string]any
	if err = json.Unmarshal([]byte(lines[len(lines)-1]), &row); err != nil {
		t.Fatal(err)
	}
	return row
}

func TestLogCLI(t *testing.T) {
	cfg := testConfig(t)
	for _, bad := range [][]string{{"--duration", "-1"}, {"--duration", "NaN"}, {"--duration", "+Inf"}, {"--duration", "86401"}, {"--duration", "no"}, {"--bad"}, {"foo"}} {
		if err := Run(cfg, bad); err == nil {
			t.Errorf("accepted %v", bad)
		}
	}
	if _, err := os.Stat(cfg.Progress); !os.IsNotExist(err) {
		t.Fatal("invalid duration touched log")
	}
	if err := Run(cfg, nil); err != nil {
		t.Fatal(err)
	}
	event := last(t, cfg)
	if len(event) != 9 || event["kind"] != "stage" || event["worker"] != "none" || event["status"] != "ok" || event["duration_s"] != 0.0 {
		t.Fatal(event)
	}
	if _, err := time.Parse(time.RFC3339, event["ts"].(string)); err != nil {
		t.Fatal(err)
	}
	args := []string{"--item", "org/repo#1", "--stage", "coding", "--worker", "codex", "--duration", "86400", "--attempt", "0", "--approved-by", "me", "--approved-at", "now", "--thought", "checking", "--commands", "git status, git diff", "--commands", "git status\ngh pr create", "--actions", `label-add:bug\,fix,tests:3/3`, "--tools", "terminal,patch,terminal", "--answer", "ok", "--tool-calls", "7", "--error", "some error", "--note", "note"}
	if err := Run(cfg, args); err != nil {
		t.Fatal(err)
	}
	event = last(t, cfg)
	for k, want := range map[string]any{"item": "org/repo#1", "stage": "coding", "worker": "codex", "duration_s": 86400.0, "attempt": 0.0, "approved_by": "me", "approved_at": "now", "thought": "checking", "commands": []any{"git status", "git diff", "gh pr create"}, "actions": []any{"label-add:bug,fix", "tests:3/3"}, "tools": []any{"patch", "terminal"}, "answers": "ok", "tool_calls": 7.0, "error": "some error", "note": "note"} {
		if !reflect.DeepEqual(event[k], want) {
			t.Errorf("%s=%v, want %v", k, event[k], want)
		}
	}
}

func TestConcurrentAppend(t *testing.T) {
	cfg := testConfig(t)
	var wg sync.WaitGroup
	for i := range 40 {
		wg.Go(func() {
			if err := Append(cfg, map[string]any{"n": i, "note": strings.Repeat("hi ", 500)}); err != nil {
				t.Error(err)
			}
		})
	}
	wg.Wait()
	raw, err := os.ReadFile(cfg.Progress)
	if err != nil {
		t.Fatal(err)
	}
	seen := map[int]bool{}
	for line := range strings.SplitSeq(strings.TrimSpace(string(raw)), "\n") {
		var row struct{ N int }
		if err := json.Unmarshal([]byte(line), &row); err != nil {
			t.Fatal(err)
		}
		seen[row.N] = true
	}
	if len(seen) != 40 {
		t.Fatal("missing or duplicate appends")
	}
	if Append(cfg, nil) == nil || Append(cfg, map[string]any{"bad": make(chan bool)}) == nil {
		t.Fatal("invalid row accepted")
	}
	cfg.Progress = cfg.Root
	if Append(cfg, map[string]any{}) == nil {
		t.Fatal("accepted directory as log")
	}
}

func TestCredentialBounds(t *testing.T) {
	cases := []string{
		"Authorization: Bearer abc\r\n  Basic tail-folded\r\n\tmore-tail\n",
		"Authorization: \"sample\ntail-quoted\"",
		"authorization: sample\\\ntail-slash\\\ntail-last",
		"Authorization:\n  Basic tail-empty", "Authorization: \"sample\ntail-open",
		"-----BEGIN PRIVATE KEY-----\ntail\n-----END PRIVATE KEY-----",
		"-----BEGIN PRIVATE KEY-----\ntail",
		"GH_TOKEN=abc\\\nmid\\\ntail-one", "GH_TOKEN =  \"start\\\"quoted\ntail-two\"",
		"export GH_TOKEN= 'start\ntail-three'", "GH_TOKEN = \"incomplete\ntail-four",
		"GH_TOKEN: |\n  sample\n  tail-block", "cat env OPENAI_API_KEY=tail-secret",
		"ghp_" + strings.Repeat("A", 7) + "tail", strings.Repeat("tail", 8),
	}
	for _, raw := range cases {
		if s := Sanitize(raw, 1000); strings.Contains(s, "tail") || !strings.Contains(s, redacted) {
			t.Errorf("unsafe text %q", s)
		}
		for _, item := range cliValues(raw) {
			if strings.Contains(item, "tail") {
				t.Errorf("unsafe list %q", item)
			}
		}
	}
	sha := strings.Repeat("0123456789", 4)
	for _, key := range []string{"commit:", "Factory head: ", "push:topic@"} {
		if Sanitize(key+sha, 100) != key+sha {
			t.Error("redacted git identity", key)
		}
	}
	if Sanitize("😀😀😀", 2) != "😀😀" {
		t.Error("split Unicode character")
	}
	if Sanitize("a b", 0) != "" {
		t.Error("empty cap")
	}
	var many []string
	for n := range 60 {
		many = append(many, fmt.Sprintf("cmd%d", n))
	}
	event := map[string]any{"commands": many, "tools": many, "actions": many, "answers": strings.Repeat("a ", 3000)}
	sanitizeEvent(event)
	if len(event["commands"].([]string)) != 40 || len(event["tools"].([]string)) != 20 || len(event["actions"].([]string)) != 40 || len(event["answers"].(string)) != 3000 {
		t.Fatal("caps")
	}
	if !slices.Equal(values([]any{"one", 2, "two"}), []string{"one", "two"}) {
		t.Fatal("bad list filtering")
	}
}

const footerText = "Resume this session with:\n  hermes --resume local-abc\nSession: local-abc\nDuration: 1h 2m 3s\nMessages: 23 (1 user, 21 tool calls)"
const rule = "\n─────────────────────────\n"

func TestTranscript(t *testing.T) {
	cfg := testConfig(t)
	path := filepath.Join(cfg.Root, "worker.out")
	if extract(path) != nil || Finished(path) || Finished("") {
		t.Fatal("nonexistent file finished")
	}
	for _, tail := range []string{"", footerText + "\nmore work", "~~~\n" + footerText, "> " + footerText, strings.Replace(footerText, "local-abc", "different", 1), strings.Replace(footerText, "1h", "unknown", 1), "truncated", "messages:"} {
		if err := os.WriteFile(path, []byte(tail), 0600); err != nil {
			t.Fatal(err)
		}
		if Finished(path) || extract(path) != nil {
			t.Errorf("accepted incomplete footer %q", tail)
		}
	}
	if err := AppendTranscript(cfg, map[string]any{"kind": "worker-summary"}, path); err == nil {
		t.Fatal("incomplete transcript consumed")
	}
	sha := strings.Repeat("a1", 20)
	branch := "factory-software-factory-45"
	text := strings.Join([]string{
		"Query: private prompt",
		"private content\n$ echo private\n\x1b[2m∴ Thought for 3s\x1b[0m",
		"☤ Hermes\nReading the spec.",
		"<think>private trace</think> 📖 Read spec\n🔧 Patch file",
		"💻 \x1b[32m$\x1b[0m git status  1.2s",
		"read_file(\"file.txt\")", "$ git commit -m fix\n[main " + sha + "] fix",
		"$ git push origin topic\n  abc1234..3456789 HEAD -> " + branch,
		"$ python -m unittest\nRan 5 tests in 0.1s\n\nOK (skipped=1)",
		"$ python -m pytest\n3/3 tests passed",
		"☤ Hermes\nFinished.\nAuthorization: Bearer private",
		"⏳ Waiting for background process completion", footerText,
	}, rule)
	if err := os.WriteFile(path, []byte(text), 0600); err != nil {
		t.Fatal(err)
	}
	if !Finished(path) {
		t.Fatal("missed session")
	}
	if err := Run(cfg, []string{"--transcript", path}); err != nil {
		t.Fatal(err)
	}
	row := last(t, cfg)
	if strings.Contains(fmt.Sprint(row), "private") || row["duration_s"] != 3723.0 || row["tool_calls"] != 21.0 || row["thought"] != "Reading the spec." || row["answers"] != "Finished. <redacted>" {
		t.Fatal(row)
	}
	if !slices.Equal(values(row["tools"]), []string{"patch", "read_file", "terminal"}) || !slices.Contains(values(row["commands"]), "git status") {
		t.Fatal(row)
	}
	want := []string{"commit:" + sha, "push:" + branch + "@3456789", "tests:4/5", "tests:3/3"}
	if !slices.Equal(values(row["actions"]), want) {
		t.Fatal(row)
	}
	if err := Run(cfg, []string{"--transcript", path, "--duration", "12", "--actions", "pr:42", "--answer", "override"}); err != nil {
		t.Fatal(err)
	}
	row = last(t, cfg)
	if row["duration_s"] != 12.0 || row["answers"] != "override" || len(values(row["actions"])) != 1 {
		t.Fatal(row)
	}
	summary := map[string]any{"kind": "worker-summary", "actions": []string{"pr:42"}}
	if err := AppendTranscript(cfg, summary, path); err != nil {
		t.Fatal(err)
	}
	if !slices.Equal(values(last(t, cfg)["actions"]), append([]string{"pr:42"}, want...)) {
		t.Fatal("missing evidence")
	}
	if len(values(summary["actions"])) != 1 {
		t.Fatal("mutated caller")
	}
}

func TestActionsNeedOwnResults(t *testing.T) {
	for i, block := range []string{"$ git push --dry-run origin HEAD:topic\nabc1234..3456789 HEAD -> topic", "$ git push -n origin topic\nabc1234..3456789 HEAD -> topic", "$ git push origin topic\n[rejected] topic -> topic", "$ git commit -m 'commit:abcdef0'\nnothing to commit", "$ echo git push\nabc1234..bbbbbbb main -> fake", "✗ $ git commit -m fix [BLOCKED: denied]\n[main abc1234] fix", "$ git push\n$ unrelated\nabc1234..bbbbbbb main -> fake", "Prose mentioning commit:abcd"} {
		t.Run(strconv.Itoa(i), func(t *testing.T) {
			var observed observations
			observed.block(block)
			if len(observed.actions) != 0 {
				t.Error(observed.actions)
			}
		})
	}
}

func TestTranscriptStats(t *testing.T) {
	text := strings.Join([]string{
		"Prompt: private\n$ repeated\n$ repeated",
		"<think>\n$ repeated\n$ repeated\n</think>",
		"$ git status 1.2s\n$ git status  0.9s\n$ git status",
		"$ echo GH_TOKEN=private\n$ echo GH_TOKEN=other",
		"✗ $ failed\n✗ $ another [BLOCKED: denied]",
	}, rule)
	want := TranscriptStats{Incomplete: true, RepeatedCommands: 2, BlockedCommands: 1}
	if got := InspectTranscript([]byte(text)); got != want {
		t.Fatal(got)
	}
	want.Incomplete, want.Duration, want.ToolCalls = false, 3723, 21
	if got := InspectTranscript([]byte(text + rule + footerText)); got != want {
		t.Fatal(got)
	}
}
