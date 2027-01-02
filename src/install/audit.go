package install

import (
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"os"
	"path/filepath"
	"reflect"
	"regexp"
	"slices"
	"strings"
	"time"

	"go.yaml.in/yaml/v3"
	"software-factory/config"
)

type object = map[string]any

const (
	assertDrift   = "ASSERT-DRIFT "
	profile       = "live_config"
	jobs          = "live_jobs"
	localProvider = "strata-local"
	localModel    = "gyro-gyro-s"
	localURL      = "http://127.0.0.1:47831/v1"
)

var (
	publicValue = regexp.MustCompile(`^[\w. /:*+-]{0,100}$`)
	endpoint    = regexp.MustCompile(`^https?://[A-Za-z0-9.:-]+(?:/v\d+)?/?$`)
	drive       = regexp.MustCompile(`(^|[^\w:/.-])[A-Za-z]:[\\/]\S*`)
	separators  = regexp.MustCompile(`/{2,}`)
)

func field(data object, path string) any {
	var value any = data
	for _, part := range strings.Split(path, ".") {
		current, _ := value.(object)
		value = current[part]
	}
	return value
}

func safe(value any) string {
	switch value.(type) {
	case nil:
		return "absent"
	case string, bool, int, float64:
		s := fmt.Sprint(value)
		if s == "" {
			return `""`
		}
		if (publicValue.MatchString(s) && !strings.Contains(s, "://")) || endpoint.MatchString(s) {
			return s
		}
	}
	return "redacted"
}

func difference(name, key string, want, have any) string {
	return fmt.Sprintf("ASSERT-DRIFT %s %s expected=%s live=%s", name, key, safe(want), safe(have))
}

func localOnly(route any) bool {
	row, _ := route.(object)
	url, found := row["base_url"]
	return row["provider"] == localProvider && row["model"] == localModel && (!found || url == localURL)
}
func allowedFallbacks(raw any) bool {
	switch v := raw.(type) {
	case nil:
		return true
	case string:
		return v == "" || v == "[]" || v == "null"
	case object:
		return len(v) == 0 || localOnly(v)
	case []any:
		for _, item := range v {
			if !localOnly(item) {
				return false
			}
		}
		return true
	}
	return false
}
func fallbacks(live object) bool {
	return allowedFallbacks(live["fallback_providers"]) && allowedFallbacks(live["fallback_model"])
}

// CheckStrata fails before a local-only stage can reach a remote fallback.
func CheckStrata(cfg config.Config) error {
	live := readStore(cfg, profile)
	if field(live, "providers.strata-local.model") != localModel ||
		field(live, "providers.strata-local.base_url") != localURL || !fallbacks(live) {
		return errors.New("unverified strata-local route or fallback")
	}
	client := http.Client{Timeout: 5 * time.Second, Transport: &http.Transport{DisableKeepAlives: true},
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	return checkModel(client)
}

func checkModel(client http.Client) error {
	resp, err := client.Get(localURL + "/models")
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	var reply struct{ Data []struct{ ID string } }
	if resp.StatusCode == http.StatusOK && json.NewDecoder(resp.Body).Decode(&reply) == nil {
		for _, row := range reply.Data {
			if row.ID == localModel {
				return nil
			}
		}
	}
	return errors.New("strata-local model unavailable")
}

// Dependencies are an allowlist. Extra providers, settings and skills are private.
func compareConfig(name string, declared, live object) []string {
	var lines []string
	if _, ok := declared["fallback_providers"]; ok && !fallbacks(live) {
		lines = append(lines, assertDrift+name+" unsafe fallback for local stages")
	}
	for _, key := range []string{"providers.strata-local.base_url", "providers.strata-local.model", "agent.reasoning_effort"} {
		want, have := field(declared, key), field(live, key)
		if want != nil && !reflect.DeepEqual(want, have) {
			lines = append(lines, difference(name, key, want, have))
		}
	}
	return append(lines, missingItems(name, declared, live)...)
}
func missingItems(name string, declared, live object) []string {
	var lines []string
	for _, key := range []string{"skills.auto_load", "fallback_providers"} {
		want, _ := field(declared, key).([]any)
		have, _ := field(live, key).([]any)
		for _, item := range want {
			if !slices.ContainsFunc(have, func(v any) bool { return matchingItem(item, v) }) {
				if m, ok := item.(object); ok {
					item = fmt.Sprint(m["provider"], "/", m["model"])
				}
				lines = append(lines, difference(name, key, item, nil))
			}
		}
	}
	return lines
}

func matchingItem(want, have any) bool {
	if w, ok := want.(object); ok {
		h, ok := have.(object)
		return ok && reflect.DeepEqual(w["provider"], h["provider"]) && reflect.DeepEqual(w["model"], h["model"])
	}
	return reflect.DeepEqual(want, have)
}

func normalize(value, root string) string {
	root = filepath.ToSlash(root)
	value = strings.ReplaceAll(value, "{repo_root}", root)
	clean := func(s string) string { return separators.ReplaceAllString(strings.ReplaceAll(s, `\`, "/"), "/") }
	value = drive.ReplaceAllStringFunc(value, clean)
	if root != "" {
		re := regexp.MustCompile(regexp.QuoteMeta(root) + `\S*`)
		value = re.ReplaceAllStringFunc(value, clean)
	}
	parts := strings.Split(value, "\n")
	for i, line := range parts {
		parts[i] = strings.TrimRight(line, " \r\t")
	}
	return strings.TrimRight(strings.Join(parts, "\n"), "\n")
}

func jobValue(key string, v any, root string) any {
	switch key {
	case "monitor_script", "script":
		if v == nil {
			return ""
		}
	case "enabled", "no_agent":
		if v != nil {
			return strings.ToLower(fmt.Sprint(v))
		}
	case "workdir":
		if s, ok := v.(string); ok {
			return filepath.Clean(normalize(s, root))
		}
	case "prompt":
		if s, ok := v.(string); ok {
			return fmt.Sprintf("%x", sha256.Sum256([]byte(normalize(s, root))))[:12]
		}
	}
	return v
}

func actualField(live object, key string, want any) any {
	v := live[key]
	if sub, ok := strings.CutPrefix(key, "schedule_"); ok {
		nested := field(live, "schedule."+sub)
		if v == nil || (nested != nil && fmt.Sprint(nested) != fmt.Sprint(want)) {
			return nested
		}
	}
	return v
}

func compareJob(name, root string, want, live object) []string {
	entries, _ := live["jobs"].([]any)
	var row object
	for _, item := range entries {
		job, _ := item.(object)
		jobName, ok := job["name"].(string)
		if !ok || jobName == "" || jobName != want["name"] {
			continue
		}
		if row != nil {
			return []string{assertDrift + name + " job=ambiguous"}
		}
		row = job
	}
	if row == nil {
		return []string{assertDrift + name + " job=absent"}
	}
	return jobDifferences(name, root, want, row)
}
func jobDifferences(name, root string, want, row object) []string {
	var lines []string
	for _, key := range []string{"schedule_kind", "schedule_minutes", "schedule_expr", "schedule_display", "skills", "model", "provider", "script", "monitor_script", "no_agent", "workdir", "deliver", "enabled", "prompt"} {
		expected, ok := want[key]
		if !ok {
			continue
		}
		actual := jobValue(key, actualField(row, key, expected), root)
		expected = jobValue(key, expected, root)
		if reflect.DeepEqual(expected, actual) || (key == "schedule_minutes" && fmt.Sprint(expected) == fmt.Sprint(actual)) {
			continue
		}
		switch key {
		case "skills", "script", "monitor_script", "workdir", "deliver":
			lines = append(lines, fmt.Sprintf("ASSERT-DRIFT %s %s mismatch", name, key))
		default:
			lines = append(lines, difference(name, key, expected, actual))
		}
	}
	return lines
}

// Read only the two fixed stores. Paths in the candidate checkout cannot
// authorize reads of unrelated profile files.
func readStore(cfg config.Config, key string) object {
	file := configFile
	if key == jobs {
		file = "cron/jobs.json"
	} else if key != profile {
		return nil
	}
	path := filepath.Join(cfg.Home, filepath.FromSlash(file))
	if target := cfg.Paths[key]; target != "" && config.Canonical(target) != config.Canonical(path) {
		return nil
	}
	if !safePath(cfg.Home, path, true) {
		return nil
	}
	data, err := os.ReadFile(filepath.Clean(path))
	if err != nil {
		return nil
	}
	var result object
	if key == profile {
		if yaml.Unmarshal(data, &result) != nil || len(result) == 0 {
			return nil
		}
	} else {
		if json.Unmarshal(data, &result) != nil {
			return nil
		}
		if _, ok := result["jobs"].([]any); !ok {
			return nil
		}
	}
	return result
}

func assertions(cfg config.Config, declared map[string]string, blobs map[string][]byte, authorized bool) []string {
	var lines []string
	stores := map[string]object{}
	for _, name := range keys(declared) {
		if !authorized {
			lines = append(lines, "AUDIT-SKIPPED "+name)
			continue
		}
		key := declared[name]
		var definition object
		if yaml.Unmarshal(blobs[name], &definition) != nil || len(definition) == 0 || (key == jobs && field(definition, "job.name") == nil) {
			lines = append(lines, "ASSERT-MISSING "+name)
			continue
		}
		if _, seen := stores[key]; !seen {
			stores[key] = readStore(cfg, key)
		}
		switch {
		case stores[key] == nil:
			lines = append(lines, "ASSERT-TARGET-MISSING "+name)
		case key == profile:
			lines = append(lines, compareConfig(name, definition, stores[key])...)
		case key == jobs:
			job, _ := definition["job"].(object)
			lines = append(lines, compareJob(name, cfg.Root, job, stores[key])...)
		}
	}
	slices.Sort(lines)
	return lines
}
