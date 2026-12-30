package install

import (
	"fmt"
	"regexp"
	"strings"

	"software-factory/progress"
)

var (
	identifier = regexp.MustCompile(`^[ \t#*-]*([A-Za-z_][A-Za-z0-9_.:#-]{0,31})`)
	heading    = regexp.MustCompile(`^(?:-\s+)?(?:[\w.-]+|"[^"]*"|'[^']*'):(?:\s|$)`)
	assignment = regexp.MustCompile(`(?m)^[ \t]*(?:export[ \t]+)?[\w.-]+[ \t]*=`)
	scalar     = regexp.MustCompile(`(?:^|:)\s*[|>][+0-9-]*\s*(?:#.*)?$`)
)

func level(line string) int {
	return len(line) - len(strings.TrimPrefix(strings.TrimLeft(line, " \t"), "- "))
}

func insideValue(lines []string, index int) bool {
	depth := level(lines[index])
	key := heading.MatchString(strings.TrimSpace(lines[index]))
	for i := index - 1; i >= 0 && depth > 0; i-- {
		parent := strings.TrimSpace(lines[i])
		if parent == "" || strings.HasPrefix(parent, "#") || level(lines[i]) >= depth {
			continue
		}
		if scalar.MatchString(strings.TrimPrefix(parent, "-")) {
			return true
		}
		if label := heading.FindString(parent); label != "" {
			rest, _, _ := strings.Cut(strings.TrimPrefix(parent, label), "#")
			if !key || strings.TrimSpace(rest) != "" {
				return true
			}
		}
		depth = level(lines[i])
	}
	return false
}

// Only the first identifier of the first changed line may be reported.
// Never include scalar values, prompts, shell assignments or their tails.
func token(name string, lines []string, index int) string {
	const unnamed = "unnamed"
	if !eligibleHeading(name, strings.TrimSpace(lines[index])) {
		return unnamed
	}
	span := identifier.FindStringSubmatchIndex(lines[index])
	if span == nil || insideValue(lines, index) {
		return unnamed
	}
	word := lines[index][span[2]:span[3]]
	if left, right, ok := strings.Cut(word, ":"); ok && right != "" {
		word = left
	}
	prefix := strings.Join(lines[:index], "") + lines[index][:span[2]]
	if strings.Count(prefix, `"""`)%2 != 0 || strings.Count(prefix, `'''`)%2 != 0 {
		return unnamed
	}
	if name == template {
		prefix = assignment.ReplaceAllString(prefix, "KEY=")
	}
	if progress.Sanitize(word, 32) != word || !strings.HasSuffix(progress.Sanitize(prefix+word, len(prefix)+len(word)), word) {
		return unnamed
	}
	return word
}

func eligibleHeading(name, line string) bool {
	if !strings.HasPrefix(line, "#") {
		if (strings.HasSuffix(name, ".yml") || strings.HasSuffix(name, ".yaml")) && !heading.MatchString(line) {
			return false
		}
		if name == template && !assignment.MatchString(line) {
			return false
		}
	}
	return true
}

func lines(data []byte) []string {
	raw := strings.SplitAfter(string(data), "\n")
	if raw[len(raw)-1] == "" {
		raw = raw[:len(raw)-1]
	}
	return raw
}

func common(a, b []string) int {
	// Strip unchanged spans first. Bound memory and work on unrelated large files.
	if len(a) > 0 && len(b) > 10_000_000/len(a) {
		return 0
	}
	row := make([]int, len(b)+1)
	for _, x := range a {
		prev := 0
		for j, y := range b {
			old := row[j+1]
			if x == y {
				row[j+1] = prev + 1
			} else {
				row[j+1] = max(old, row[j])
			}
			prev = old
		}
	}
	return row[len(b)]
}

func driftDetail(name string, merged, current []byte) string {
	before, after := lines(merged), lines(current)
	if current == nil {
		before, after = nil, before
	}
	start := 0
	for start < len(before) && start < len(after) && before[start] == after[start] {
		start++
	}
	for len(before) > start && len(after) > start && before[len(before)-1] == after[len(after)-1] {
		before = before[:len(before)-1]
		after = after[:len(after)-1]
	}
	word := "unnamed"
	if start < len(after) {
		word = token(name, after, start)
	} else if start < len(before) {
		word = token(name, before, start)
	}
	matches := common(before[start:], after[start:])
	return fmt.Sprintf("DRIFT-DETAIL %s +%d/-%d %s", name, len(after)-start-matches, len(before)-start-matches, word)
}
