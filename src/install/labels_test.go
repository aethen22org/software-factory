package install

import (
	"bytes"
	"encoding/json"
	"errors"
	"io"
	"path/filepath"
	"strings"
	"testing"

	"software-factory/config"
)

func lockConfig(t *testing.T) config.Config {
	t.Helper()
	root := t.TempDir()
	t.Chdir(root)
	t.Setenv("FACTORY_STAGE_WORKER", "")
	t.Setenv("GITHUB_ACTIONS", "")
	t.Setenv("FACTORY_ORCHESTRATOR", "1")
	locks := object{}
	for _, s := range []string{"coding", "spec", "triage", "review", "review-recheck", "adversary"} {
		locks[s] = "factory:working-" + s
	}
	return config.Config{Root: root, Bin: filepath.Join(root, "bin"), Runs: filepath.Join(root, "runs"), Raw: object{"owners": object{"personal": "me", "org": "group"}, "working_labels": locks}}
}

func TestBootstrapLabels(t *testing.T) {
	cfg := lockConfig(t)
	type item struct{ Name string }
	existing := []item{}
	for _, v := range cfg.Raw["working_labels"].(object) {
		existing = append(existing, item{v.(string)})
	}
	created := []item{}
	gh := func(args ...string) ([]byte, error) {
		switch strings.Join(args, " ") {
		case "repo list me --json nameWithOwner --limit 1000":
			return []byte(`[{"nameWithOwner":"ME/old"},{"nameWithOwner":"unwatched/owner"}]`), nil
		case "api --paginate --slurp orgs/group/repos?per_page=100":
			return []byte(`[[{"full_name":"group/new"}]]`), nil
		case "api --paginate --slurp repos/ME/old/labels?per_page=100":
			return json.Marshal([][]item{existing})
		case "api --paginate --slurp repos/group/new/labels?per_page=100":
			return json.Marshal([][]item{created})
		}
		if len(args) != 10 || strings.Join(args[:5], " ") != "api --method POST repos/group/new/labels -f" || args[7] != "color=0e7a6f" || !strings.HasPrefix(args[5], "name=factory:working-") {
			t.Fatal(args)
		}
		entry := item{strings.TrimPrefix(args[5], "name=")}
		created = append(created, entry)
		return json.Marshal(entry)
	}
	var out bytes.Buffer
	for range 2 {
		if err := bootstrapLabels(cfg, gh, &out); err != nil {
			t.Fatal(err)
		}
	}
	if len(created) != 6 || strings.Count(out.String(), "label-bootstrap created group/new factory:working-") != 6 {
		t.Fatal(created, out.String())
	}
}

func TestBootstrapRefusesUnknown(t *testing.T) {
	cfg := lockConfig(t)
	unknown := func(args ...string) ([]byte, error) {
		if args[0] == "repo" {
			return []byte(`[{"nameWithOwner":"me/some"}]`), nil
		}
		if args[1] != "--paginate" {
			t.Fatal("write on unreadable page", args)
		}
		return nil, errors.New("read error")
	}
	if err := bootstrapLabels(cfg, unknown, io.Discard); err == nil || !strings.Contains(err.Error(), "unknown me/some") {
		t.Fatal(err)
	}
	locks := cfg.Raw["working_labels"].(object)
	locks["spec"] = "factory:approve-spec"
	if bootstrapLabels(cfg, nil, io.Discard) == nil {
		t.Fatal("allowed approval label")
	}
	delete(locks, "spec")
	if bootstrapLabels(cfg, nil, io.Discard) == nil {
		t.Fatal("allowed incomplete set")
	}
	for _, key := range []string{"FACTORY_STAGE_WORKER", "GITHUB_ACTIONS", "FACTORY_ORCHESTRATOR"} {
		cfg := lockConfig(t)
		val := "1"
		if key == "FACTORY_ORCHESTRATOR" {
			val = ""
		}
		t.Setenv(key, val)
		if bootstrapLabels(cfg, nil, io.Discard) == nil {
			t.Fatal("bootstrap allowed", key)
		}
	}
}

func TestCreateLabelChecksRemoteAfterFailure(t *testing.T) {
	for body, wantOK := range map[string]bool{`[[{"name":"factory:working-spec"}]]`: true, "[[]]": false, "[null]": false, "[[{}]]": false, "[]": false} {
		gh := func(args ...string) ([]byte, error) {
			if args[1] == "--method" {
				return nil, errors.New("refused")
			}
			return []byte(body), nil
		}
		if err := createLabel(gh, "group/new", "factory:working-spec", io.Discard); (err == nil) != wantOK {
			t.Fatal(body, err)
		}
	}
}
