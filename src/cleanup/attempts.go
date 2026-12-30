package cleanup

import (
	"cmp"
	"encoding/json"
	"io"
	"maps"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"
	"strings"

	"software-factory/progress"
)

// Attempt joins one worker's prompt and transcript without retaining their text.
type Attempt struct {
	Stage         string `json:"stage"`
	Attempt       int    `json:"attempt"`
	Mode          string `json:"mode,omitempty"`
	PromptBytes   int64  `json:"prompt_bytes,omitempty"`
	MissingPrompt bool   `json:"missing_prompt,omitempty"`
	MissingOutput bool   `json:"missing_output,omitempty"`
	progress.TranscriptStats
}

// Reject oversized or changing files instead of publishing a partial read
// and then retiring the only copy.
const maxAttemptBytes = 16 << 20

func readAttempt(path string, expected stamp) ([]byte, error) {
	before, err := file(path)
	if err != nil || before != expected || before.size > maxAttemptBytes {
		return nil, errInvalidFile
	}
	f, err := os.OpenInRoot(filepath.Dir(path), filepath.Base(path))
	if err != nil {
		return nil, errInvalidFile
	}
	defer f.Close()
	data, err := io.ReadAll(io.LimitReader(f, before.size+1))
	if err != nil || int64(len(data)) != before.size {
		return nil, errInvalidFile
	}
	if after, err := file(path); err != nil || before != after {
		return nil, errInvalidFile
	}
	return data, nil
}

func assignmentMode(prompt []byte) string {
	for line := range strings.SplitSeq(string(prompt), "\n") {
		raw, ok := strings.CutPrefix(line, "Run data: ")
		if !ok {
			continue
		}
		var data row
		if json.Unmarshal([]byte(raw), &data) != nil || data == nil {
			return "unknown"
		}
		switch {
		case oid.MatchString(str(data["verify_head"])):
			return "verify-head"
		case oid.MatchString(str(data["ci_failed_head"])):
			return "ci-repair"
		case obj(data["repair"]) != nil:
			return "repair"
		default:
			return "standard"
		}
	}
	return "unknown"
}

// Only inspect the exact files already attributed to this item by scratch.
func inspectAttempts(key string, files map[string]stamp) ([]Attempt, error) {
	pattern := regexp.MustCompile("^" + regexp.QuoteMeta(safe(key)) + `-((triage|spec|coding|review|review-recheck|adversary)-([1-9]\d*))\.(prompt|out)$`)
	attempts := map[string]Attempt{}
	for path, expected := range files {
		m := pattern.FindStringSubmatch(filepath.Base(path))
		if m == nil {
			continue
		}
		a, found := attempts[m[1]]
		if !found {
			n, err := strconv.Atoi(m[3])
			if err != nil {
				return nil, errInvalidFile
			}
			a = Attempt{Stage: m[2], Attempt: n, MissingPrompt: true, MissingOutput: true}
		}
		data, err := readAttempt(path, expected)
		if err != nil {
			return nil, err
		}
		if m[4] == "prompt" {
			a.MissingPrompt, a.PromptBytes, a.Mode = false, expected.size, assignmentMode(data)
		} else {
			a.MissingOutput, a.TranscriptStats = false, progress.InspectTranscript(data)
		}
		attempts[m[1]] = a
	}
	return slices.SortedFunc(maps.Values(attempts), func(a, b Attempt) int {
		return cmp.Or(cmp.Compare(a.Stage, b.Stage), cmp.Compare(a.Attempt, b.Attempt))
	}), nil
}
