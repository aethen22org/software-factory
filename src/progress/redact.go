// Package progress records sanitized local job history for the scanner and daily report.
package progress

import (
	"regexp"
	"slices"
	"strings"
)

// Redact before splitting CLI values or capping fields. An incomplete secret
// block or quoted value consumes the rest of the text.
const (
	redacted   = "<redacted>"
	quoted     = `(?:"(?:[^"\\]|\\.)*(?:"|\\?\z)|'(?:[^'\\]|\\.)*(?:'|\\?\z))`
	assignment = `(?:^[ \t]*(?:(?:export|set)\s+)?\w+[ \t]*=|\b[A-Z_][A-Z_0-9]*\s*=|(?i:\b[\w-]*(?:gh_token|gh_projects_token|anthropic\w*|openai\w*|api[_-]?key|token|secret|password|passwd|auth)\b["']?\s*[:=]))`
)

var (
	secrets = []*regexp.Regexp{
		regexp.MustCompile(`(?is)-----BEGIN [^-\r\n]+-----.*?(?:-----END [^-\r\n]+-----|\z)`),
		regexp.MustCompile(`(?is)\b(?:authorization\b["']?[ \t]*[:=]|bearer\s+)\s*(?:(?:basic|bearer)[ \t]+)?` + quoted + `?(?:[^\r\n]*(?:\\[ \t]*(?:\r?\n)+|(?:\r?\n)+[ \t]+))*[^\r\n]*`),
		regexp.MustCompile(`(?ms)` + assignment + `[ \t]*` + quoted),
		regexp.MustCompile(`(?m)` + assignment + `[ \t]*[|>][^\r\n]*(?:\r?\n[ \t]+[^\r\n]*)*`),
		regexp.MustCompile(`(?m)` + assignment + `(?:[^\r\n]*\\[ \t]*\r?\n)*[^\r\n]*`),
		regexp.MustCompile(`\b(?:gh[pousr]_|github_pat_|oauth_|xox[baprs]-|sk-[a-z]*-?|AKIA|glpat-|AIza)[A-Za-z0-9_-]{6,}`),
	}
	token      = regexp.MustCompile(`[A-Za-z0-9_+/-]{20,}`)
	commitSHA  = regexp.MustCompile(`^[0-9a-f]{40}$`)
	gitMarker  = regexp.MustCompile(`(?i)(?:head:|commit:|@)\s*$`)
	branchPush = regexp.MustCompile(`^push:factory-[\w.-]+-\d+(?:@[0-9a-f]{7,40})?$`)
)

func stripCredentials(text string) string {
	for _, pattern := range secrets {
		text = pattern.ReplaceAllString(text, redacted)
	}
	return text
}

func redact(text string) string {
	text = stripCredentials(text)
	var result strings.Builder
	start := 0
	for _, span := range token.FindAllStringIndex(text, -1) {
		before := text[:span[0]]
		if (commitSHA.MatchString(text[span[0]:span[1]]) && gitMarker.MatchString(before)) || (before == "push:" && branchPush.MatchString(text)) {
			continue
		}
		result.WriteString(text[start:span[0]])
		result.WriteString(redacted)
		start = span[1]
	}
	if start == 0 {
		return text
	}
	result.WriteString(text[start:])
	return result.String()
}

// Sanitize removes credentials and collapses whitespace before a Unicode-safe cap.
func Sanitize(text string, limit int) string {
	text = strings.Join(strings.Fields(redact(text)), " ")
	if len(text) > limit {
		chars := []rune(text)
		return string(chars[:min(max(limit, 0), len(chars))])
	}
	return text
}

func cliValues(raw string) []string {
	text := redact(raw)
	parts := []string{}
	start := 0
	for i, r := range text {
		if r == '\n' || (r == ',' && (i == 0 || text[i-1] != '\\')) {
			parts = append(parts, strings.ReplaceAll(text[start:i], `\,`, ","))
			start = i + 1
		}
	}
	return append(parts, strings.ReplaceAll(text[start:], `\,`, ","))
}

func values(raw any) []string {
	switch v := raw.(type) {
	case string:
		return cliValues(v)
	case []string:
		return v
	case []any:
		var result []string
		for _, item := range v {
			if str, ok := item.(string); ok {
				result = append(result, str)
			}
		}
		return result
	}
	return nil
}

func cleanList(items []string, limit, count int) []string {
	var result []string
	for _, item := range items {
		text := Sanitize(item, limit)
		if text != "" && !slices.Contains(result, text) {
			result = append(result, text)
			if len(result) == count {
				break
			}
		}
	}
	return result
}
