package progress

import (
	"fmt"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"
	"strings"
)

// Only a complete, final Hermes session summary ends an attempt. A quoted
// example in a code block or output followed by more work cannot finish it.
var (
	session      = regexp.MustCompile(`(?m)^Resume this session with:[ \t]*\r?\n(?:[ \t]+hermes --resume ([-.\w]+)[ \t]*\r?\n)?\s*Session:[ \t]*([-.\w]+)[ \t]*\r?\n[ \t]*Duration:[ \t]*((?:\d{1,9}[ \t]*[hms][ \t]*){1,3})\r?\n[ \t]*(?i:Messages:\s*\d{1,12}\s*\(\d{1,12}\s*user[^)]*?(\d{1,12})\s*tool calls?\))\s*\z`)
	units        = regexp.MustCompile(`(\d{1,9})\s*([hms])`)
	fence        = regexp.MustCompile("(?m)^ {0,3}(?:`{3,}|~{3,})")
	ansi         = regexp.MustCompile(`\x1b\[[\d;]*m`)
	thinking     = regexp.MustCompile(`(?is)<think>.*?(?:</think>|\z)`)
	separator    = regexp.MustCompile(`(?m)^[ \t]*[─═]{8,}[ \t]*$`)
	private      = regexp.MustCompile(`(?im)^\s*(?:∴\s*Thought for\s+\d+s|Query:|Prompt:|User:|System:|Reasoning:|Thinking:|⏳ Waiting for background)`)
	resultPrefix = regexp.MustCompile(`(?im)^\s*(?:Tool(?: output| result)?:|Output:|Result:|\[tool)`)
	toolLabel    = regexp.MustCompile(`^\s*(?:📖|✍️?|🔧|🔎|⚙️?|✗)\s+(Read|Write|Patch|Grep|Find|Proc|Delegate)\b`)
	toolNames    = map[string]string{"Read": "read_file", "Write": "write_file", "Patch": "patch", "Grep": "search_files", "Find": "search_files", "Proc": "process_manage", "Delegate": "delegate_task"}
	toolCall     = regexp.MustCompile(`\b(read_file|write_file|patch|search_files|terminal|execute_code|browser_exec|browser_vault|vision_analyze|delegate_task|skill_view|skill_manage|memory|web_search|web_extract|process_manage|todo_list)\s*\(`)
	shell        = regexp.MustCompile(`^\s*[^\p{L}\d_\s]*\s*\$`)
	elapsed      = regexp.MustCompile(`\s+\d+(?:\.\d+)?s$`)
)

func footer(text string) (int, int, float64, bool) {
	tail := text[max(0, len(text)-2500):]
	match := session.FindStringSubmatch(tail)
	if match == nil || (match[1] != "" && match[1] != match[2]) {
		return 0, 0, 0, false
	}
	start := len(text) - len(match[0])
	if len(fence.FindAllString(tail[:len(tail)-len(match[0])], -1))%2 != 0 {
		return 0, 0, 0, false
	}
	calls, err := strconv.Atoi(match[4])
	if err != nil {
		return 0, 0, 0, false
	}
	seconds := 0.0
	for _, part := range units.FindAllStringSubmatch(match[3], -1) {
		amount, _ := strconv.ParseFloat(part[1], 64)
		seconds += amount * map[string]float64{"h": 3600, "m": 60, "s": 1}[part[2]]
	}
	return start, calls, seconds, true
}

func transcript(path string, tail bool) string {
	if path == "" {
		return ""
	}
	root, err := os.OpenRoot(filepath.Dir(path))
	if err != nil {
		return ""
	}
	defer root.Close()
	info, err := root.Lstat(filepath.Base(path))
	if err != nil || !info.Mode().IsRegular() {
		return ""
	}
	f, err := root.Open(filepath.Base(path))
	if err != nil {
		return ""
	}
	defer f.Close()
	if tail && info.Size() > 2500 {
		if _, err = f.Seek(-2500, io.SeekEnd); err != nil {
			return ""
		}
	}
	raw, err := io.ReadAll(f)
	if err != nil {
		return ""
	}
	return strings.ToValidUTF8(string(raw), "�")
}

// Finished checks a footer without loading the complete worker output.
func Finished(path string) bool {
	_, _, _, ok := footer(transcript(path, true))
	return ok
}

var (
	preview     = regexp.MustCompile(`(?:^|\s)--dry-run\b`)
	previewPush = regexp.MustCompile(`\s-[a-zA-Z]*n[a-zA-Z]*(?:\s|$)`)
	rejected    = regexp.MustCompile(`(?im)\[(?:remote )?rejected\]|\[blocked:|^(?:fatal:|error:|FAILED\b)`)
	gitCmd      = regexp.MustCompile(`^git (?:-C \S+ )?(commit|push)\b`)
	commit      = regexp.MustCompile(`(?m)^\[[^\]\n]+ ([0-9a-f]{7,40})\]`)
	push        = regexp.MustCompile(`(?m)^[0-9a-f]+\.\.([0-9a-f]{7,40})\s+\S+ -> ([\w./-]+)$`)
	testCmd     = regexp.MustCompile(`^(?:(?:python[\d.]*|py) -m (?:unittest|pytest)|pytest|npm test|go test)\b`)
	passed      = regexp.MustCompile(`(?im)^(\d+)/(\d+) tests? passed\b`)
	ran         = regexp.MustCompile(`(?m)^Ran (\d{1,9}) tests? in [\d.]+s\s+OK(?: \(skipped=(\d{1,9})\))?$`)
)

// A command is an attempt. Actions require a matching successful result
// in the same tool block. Only the scanner records gates, labels and votes.
func actions(command, result string) []string {
	if command == "" || preview.MatchString(command) || rejected.MatchString(result) {
		return nil
	}
	if git := gitCmd.FindStringSubmatch(command); git != nil {
		if git[1] == "commit" {
			if m := commit.FindStringSubmatch(result); m != nil {
				return []string{"commit:" + m[1]}
			}
		} else if !previewPush.MatchString(command) {
			var changes []string
			for _, m := range push.FindAllStringSubmatch(result, -1) {
				changes = append(changes, "push:"+m[2]+"@"+m[1])
			}
			return changes
		}
	}
	if !testCmd.MatchString(command) {
		return nil
	}
	if m := passed.FindStringSubmatch(result); m != nil {
		return []string{"tests:" + m[1] + "/" + m[2]}
	}
	if m := ran.FindStringSubmatch(result); m != nil {
		total, _ := strconv.Atoi(m[1])
		skipped, _ := strconv.Atoi(m[2])
		return []string{fmt.Sprintf("tests:%d/%d", total-skipped, total)}
	}
	return nil
}

type observations struct {
	commands, tools, actions []string
	blocked                  int
}

func (o *observations) block(text string) string {
	command := ""
	var output []string
	public := !resultPrefix.MatchString(text)
	for line := range strings.SplitSeq(text, "\n") {
		line = strings.TrimSpace(line)
		if marker := shell.FindString(line); marker != "" {
			public = false
			o.actions = append(o.actions, actions(command, strings.Join(output, "\n"))...)
			output = nil
			command = elapsed.ReplaceAllString(strings.TrimSpace(strings.TrimPrefix(line, marker)), "")
			o.commands = append(o.commands, command)
			o.tools = append(o.tools, "terminal")
			if strings.Contains(line, "[BLOCKED:") {
				o.blocked++
				command = ""
			} else if strings.Contains(line, "✗") {
				command = ""
			}
			continue
		}
		output = append(output, line)
		if name := toolLabel.FindStringSubmatch(line); name != nil {
			public = false
			o.tools = append(o.tools, toolNames[name[1]])
		}
		for _, m := range toolCall.FindAllStringSubmatch(line, -1) {
			public = false
			o.tools = append(o.tools, m[1])
		}
	}
	o.actions = append(o.actions, actions(command, strings.Join(output, "\n"))...)
	if !public {
		return ""
	}
	return strings.TrimSpace(strings.TrimPrefix(text, "☤ Hermes\n"))
}

func observe(text string) (observations, []string) {
	public := ansi.ReplaceAllString(strings.ReplaceAll(text, "\r\n", "\n"), "")
	public = stripCredentials(thinking.ReplaceAllString(public, ""))
	var o observations
	var replies, blocks []string
	for _, block := range separator.Split(public, -1) {
		block = strings.TrimSpace(block)
		if block == "" || private.MatchString(block) {
			continue
		}
		narrative := o.block(block)
		blocks = append(blocks, narrative)
		if strings.HasPrefix(block, "☤ Hermes\n") {
			replies = append(replies, narrative)
		}
	}
	if len(replies) > 0 {
		blocks = replies
	}
	return o, blocks
}

// TranscriptStats contains only counts and timing, never worker text.
type TranscriptStats struct {
	Duration         float64 `json:"duration_s,omitempty"`
	ToolCalls        int     `json:"tool_calls,omitempty"`
	RepeatedCommands int     `json:"repeated_commands,omitempty"`
	BlockedCommands  int     `json:"blocked_commands,omitempty"`
	Incomplete       bool    `json:"incomplete,omitempty"`
}

// InspectTranscript uses the same final footer and public blocks as collection.
func InspectTranscript(raw []byte) TranscriptStats {
	text := strings.ToValidUTF8(string(raw), "�")
	cut, calls, seconds, ok := footer(text)
	if !ok {
		cut = len(text)
	}
	o, _ := observe(text[:cut])
	stats := TranscriptStats{Duration: seconds, ToolCalls: calls, BlockedCommands: o.blocked, Incomplete: !ok}
	seen := map[string]bool{}
	for _, cmd := range o.commands {
		if cmd == "" || strings.Contains(cmd, redacted) {
			continue
		}
		if seen[cmd] {
			stats.RepeatedCommands++
		}
		seen[cmd] = true
	}
	return stats
}

func extract(path string) map[string]any {
	text := transcript(path, false)
	cut, calls, seconds, ok := footer(text)
	if !ok {
		return nil
	}
	o, blocks := observe(text[:cut])
	summary, answer := "", ""
	if len(blocks) > 1 {
		summary = blocks[0]
	}
	if len(blocks) > 0 {
		answer = blocks[len(blocks)-1]
	}
	if summary == "" && len(o.tools) > 0 {
		names := cleanList(o.tools, 60, 20)
		slices.Sort(names)
		summary = fmt.Sprintf("%d tool calls. Observed tools: %s.", calls, strings.Join(names, ", "))
	}
	return map[string]any{"duration_s": seconds, "tool_calls": calls, "thought": summary, "answers": answer, "commands": o.commands, "tools": o.tools, "actions": o.actions}
}
