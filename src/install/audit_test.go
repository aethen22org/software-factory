package install

import (
	"fmt"
	"io"
	"net/http"
	"path/filepath"
	"strings"
	"testing"

	"software-factory/config"
)

func TestDriftDetail(t *testing.T) {
	for _, tc := range []struct{ name, merged, installed, want string }{
		{control, "keep\nold\nend\n", "keep\nnew = 1\nend\nextra\n", "+2/-1 new"},
		{control, "# removed rule\nkeep\n", "keep\n", "+0/-1 removed"},
		{control, "empty\n", "", "+0/-1 empty"},
		{control, "", "key:private\n", "+1/-0 key"},
		{control, "", "# approved section\n", "+1/-0 approved"},
		{control, "", "'quoted value'", "+1/-0 unnamed"},
		{control, "", "ghp_" + strings.Repeat("x", 40), "+1/-0 unnamed"},
		{control, "API_KEY=\"start\n", "API_KEY=\"start\ntail-value\"", "+1/-0 unnamed"},
		{control, "key = \"\"\"start\n", "key = \"\"\"start\ntail-value\"\"\"", "+1/-0 unnamed"},
		{tick, "token: |\n", "token: |\n  tail-value", "+1/-0 unnamed"},
		{tick, "payload: >-\n  first\n\n", "payload: >-\n  first\n\n  tail-value: private", "+1/-0 unnamed"},
		{tick, "agent:\n", "agent:\n  model: private\n", "+1/-0 model:"},
		{tick, "options: \"first\n", "options: \"first\n  private: tail\"", "+1/-0 unnamed"},
		{template, "profile.id=\"first\n", "profile.id=\"first\nprivate=tail\"", "+1/-0 unnamed"},
		{template, "profile.id=\"first\n", "profile.id=\"first\n# private tail\"", "+1/-0 unnamed"},
		{template, "", "OPTION=secret", "+1/-0 OPTION"},
		{template, "", "private-tail", "+1/-0 unnamed"},
	} {
		got := driftDetail(tc.name, []byte(tc.merged), []byte(tc.installed))
		if !strings.HasSuffix(got, tc.want) {
			t.Errorf("want %s, got %s", tc.want, got)
		}
	}
	if got := driftDetail(control, []byte("\xff 123\nnext\n"), nil); !strings.HasSuffix(got, "+2/-0 unnamed") {
		t.Error(got)
	}
}

func TestScriptTickDrift(t *testing.T) {
	want := object{"no_agent": true, "monitor_script": "", "script": "factory-scan.sh", "deliver": "local"}
	live := object{"no_agent": true, "script": "factory-scan.sh", "deliver": "local"}
	if diff := jobDifferences("tick", "", want, live); len(diff) != 0 {
		t.Fatal(diff)
	}
	live["no_agent"] = false
	if diff := jobDifferences("tick", "", want, live); len(diff) != 1 || !strings.Contains(diff[0], "no_agent") {
		t.Fatal(diff)
	}
}

func TestReadOnlyProfile(t *testing.T) {
	root := t.TempDir()
	cfg := config.Config{Root: filepath.Join(root, "factory"), Home: filepath.Join(root, "hermes"), Paths: map[string]string{}}
	const fragment = "runtime/fragment.yaml"
	defs := map[string]string{tick: jobs, fragment: profile, "runtime/absent": profile}
	cfgSpec := `providers:
  strata-local:
    model: gyro-gyro-s
    base_url: http://127.0.0.1:47831/v1
skills:
  auto_load: [strata-first]
fallback_providers:
  - model: gyro-gyro-s
    provider: strata-local
agent:
  reasoning_effort: max
`
	jobSpec := `job:
  name: tick
  enabled: true
  skills: [software-factory]
  schedule_kind: interval
  schedule_minutes: 1
  workdir: "{repo_root}"
  script: ""
  monitor_script: entry.py
  prompt: |
    Run from {repo_root} and keep x//2 unchanged
`
	blobs := map[string][]byte{tick: []byte(jobSpec), fragment: []byte(cfgSpec)}
	if lines := assertions(cfg, defs, blobs, false); len(lines) != 3 || !strings.HasPrefix(lines[0], "AUDIT-SKIPPED ") {
		t.Fatal(lines)
	}
	if lines := assertions(cfg, defs, blobs, true); len(lines) != 3 || !strings.Contains(strings.Join(lines, "\n"), "ASSERT-TARGET-MISSING") {
		t.Fatal(lines)
	}
	delete(defs, "runtime/absent")
	live := fmt.Sprintf(`{"jobs":[{"name":"tick","enabled":true,"skills":["software-factory"],"schedule":{"kind":"interval","minutes":1},"workdir":"%s","monitor_script":"entry.py","prompt":"Run from %s and keep x//2 unchanged  \r\n"}]}`, filepath.ToSlash(cfg.Root), filepath.ToSlash(cfg.Root))
	write(t, cfg.Home, configFile, cfgSpec+"owner_choice: private\n")
	write(t, cfg.Home, "cron/jobs.json", live)
	if lines := assertions(cfg, defs, blobs, true); len(lines) != 0 {
		t.Fatal(lines)
	}
	write(t, cfg.Home, "cron/jobs.json", strings.Replace(live, "x//2", "private", 1))
	if lines := assertions(cfg, defs, blobs, true); len(lines) != 1 || !strings.Contains(lines[0], "prompt expected=") || strings.Contains(lines[0], "private") {
		t.Fatal(lines)
	}
	write(t, cfg.Home, configFile, "fallback_model:\n  model: private\n  provider: example\nagent:\n  reasoning_effort: private!?\n")
	lines := assertions(cfg, defs, blobs, true)
	if len(lines) < 6 || !strings.Contains(strings.Join(lines, "\n"), "unsafe fallback") || strings.Contains(strings.Join(lines, "\n"), "private") {
		t.Fatal(lines)
	}
	if CheckStrata(cfg) == nil {
		t.Fatal("unapproved route")
	}
	cfg.Paths[jobs] = filepath.Join(cfg.Home, "other.json")
	if readStore(cfg, jobs) != nil || readStore(cfg, "other") != nil {
		t.Fatal("redirected store")
	}
	cfg.Paths = nil
	write(t, cfg.Home, "cron/jobs.json", `{"jobs":null}`)
	if readStore(cfg, jobs) != nil {
		t.Fatal("bad job data")
	}
	write(t, cfg.Home, configFile, "broken: [")
	if readStore(cfg, profile) != nil {
		t.Fatal("bad yaml")
	}
	if normalize(`Use C:\work\\factory/x https://example.invalid/a//b x//2  `, "") != "Use C:/work/factory/x https://example.invalid/a//b x//2" {
		t.Error("normalization")
	}
}

func TestRuntimeSelections(t *testing.T) {
	local := object{"model": localModel, "provider": localProvider}
	for _, v := range []any{nil, "", "[]", "null", local, []any{local}, object{}} {
		if !allowedFallbacks(v) {
			t.Fatal(v)
		}
	}
	for _, v := range []any{true, 123, "bad", []any{"bad"}, []any{object{"provider": localProvider, "model": localModel, "base_url": "https://other.invalid"}}} {
		if allowedFallbacks(v) {
			t.Fatal("unsafe fallback")
		}
	}
	if safe(nil) != "absent" || safe(object{}) != "redacted" || safe("") != `""` || safe(localURL) != localURL || safe("https://x.invalid/?private") != "redacted" {
		t.Fatal("unsafe fields")
	}
	want := object{"name": "tick", "schedule_kind": "interval", "skills": []any{"factory"}}
	row := object{"name": "tick", "schedule_kind": "interval", "schedule": object{"kind": "cron"}, "skills": []any{"private"}}
	for _, tc := range []struct {
		list   []any
		phrase string
	}{{nil, "job=absent"}, {[]any{row, row}, "job=ambiguous"}, {[]any{row}, "skills mismatch"}} {
		lines := strings.Join(compareJob(tick, "", want, object{"jobs": tc.list}), "\n")
		if !strings.Contains(lines, tc.phrase) || strings.Contains(lines, "private") {
			t.Fatal(lines)
		}
	}
}

type models string

func (m models) RoundTrip(req *http.Request) (*http.Response, error) {
	if req.URL.String() != localURL+"/models" {
		return nil, fmt.Errorf("unexpected URL")
	}
	return &http.Response{StatusCode: 200, Body: io.NopCloser(strings.NewReader(string(m)))}, nil
}

func TestModelAvailability(t *testing.T) {
	for _, value := range []string{"", `{"data":[{"id":"other"}]}`, `{"data":[{"id":"gyro-gyro-s"}]}`} {
		if ok := checkModel(http.Client{Transport: models(value)}) == nil; ok != strings.Contains(value, localModel) {
			t.Fatal(value)
		}
	}
}
