package install

import (
	"bytes"
	"encoding/base64"
	"encoding/json"
	"errors"
	"io"
	"strings"
	"testing"

	"software-factory/workflow"
)

const sampleRepo = "group/new"
const setupFlag = "--setup-repo"
const qualityFlag = "--quality-ref"
const repoPath = "repos/" + sampleRepo
const protectionPath = repoPath + "/actions/permissions/fork-pr-contributor-approval"
const rulesPath = repoPath + "/rules/branches/main"
const newRepoResponse = `{"full_name":"group/new","permissions":{"admin":true},"default_branch":"main",
 "visibility":"public","fork":false,"archived":false,"pull_request_creation_policy":"all",
 "security_and_analysis":{"secret_scanning":{"status":"disabled"},"secret_scanning_push_protection":{"status":"disabled"}}}`
const protectedRepo = `{"full_name":"group/new","permissions":{"admin":true},"default_branch":"main",
 "visibility":"public","fork":false,"archived":false,"pull_request_creation_policy":"collaborators_only",
 "security_and_analysis":{"secret_scanning":{"status":"enabled"},"secret_scanning_push_protection":{"status":"enabled"}}}`

func TestSetupOptions(t *testing.T) {
	sha := strings.Repeat("b", 40)
	for _, args := range [][]string{
		{setupFlag, "group/../repo"}, {setupFlag, ""}, {qualityFlag, sha}, {setupFlag, sampleRepo, qualityFlag, "main"},
		{setupFlag, sampleRepo, "--ping", pingItem}, {setupFlag, sampleRepo, "--preserve-untracked"},
	} {
		if _, err := parse(args); err == nil {
			t.Fatal(args)
		}
	}
	o, err := parse([]string{setupFlag, sampleRepo, qualityFlag, sha, "--dry-run"})
	if err != nil || !o.check || o.setupRepo != sampleRepo || o.qualityRef != sha {
		t.Fatal(o, err)
	}
	cfg := lockConfig(t)
	o.check = false
	o.setupRepo = "me/repo"
	if setupPublic(cfg, o, io.Discard, nil, nil) == nil {
		t.Fatal("personal repository accepted")
	}
	o.setupRepo = sampleRepo
	t.Setenv("FACTORY_STAGE_WORKER", "1")
	if setupPublic(cfg, o, io.Discard, nil, nil) == nil {
		t.Fatal("worker accepted")
	}
}

func TestPublicSetup(t *testing.T) {
	cfg := lockConfig(t)
	cfg.Raw["repository_labels"] = []any{"factory:abort", "factory:queued"}
	sha := strings.Repeat("c", 40)
	cfg.Raw["new_repo_ci_release"] = sha
	caller, err := workflow.Render(sha, "main", false)
	if err != nil {
		t.Fatal(err)
	}
	file, err := json.Marshal(workflow.Content{Path: workflow.Path, Type: "file", Encoding: "base64", Content: base64.StdEncoding.EncodeToString(caller)})
	if err != nil {
		t.Fatal(err)
	}
	path := repoPath + "/contents/" + workflow.Path + "?ref=" + sha
	reads := map[string]string{
		repoPath:       newRepoResponse,
		path:           string(file),
		protectionPath: `{"approval_policy":"first_time_contributors"}`,
		rulesPath:      "[]",
	}
	labels := []object{{"name": "Factory:Abort"}}
	gh := func(args ...string) ([]byte, error) {
		if args[0] != "api" {
			t.Fatal(args)
		}
		switch args[1] {
		case "--paginate":
			if args[3] != repoPath+"/labels?per_page=100" {
				t.Fatal(args)
			}
			return json.Marshal([][]object{labels})
		case "--method":
			if args[2] != "POST" || args[3] != repoPath+"/labels" || args[5] == "name=factory:abort" {
				t.Fatal(args)
			}
			label := object{"name": strings.TrimPrefix(args[5], "name=")}
			labels = append(labels, label)
			return json.Marshal(label)
		}
		return []byte(reads[args[1]]), nil
	}
	var out bytes.Buffer
	o := options{setupRepo: sampleRepo, check: true}
	if err := setupPublic(cfg, o, &out, gh, nil); err != nil || !strings.Contains(out.String(), "settings=3 labels=7") || len(labels) != 1 {
		t.Fatal(err, out.String(), labels)
	}
	var written []change
	write := func(c change) error {
		written = append(written, c)
		switch c.path {
		case repoPath:
			if c.method != "PATCH" || len(c.body) != 2 || c.body["pull_request_creation_policy"] != "collaborators_only" || len(c.body["security_and_analysis"].(object)) != 2 {
				t.Fatal(c)
			}
			reads[c.path] = protectedRepo
		case protectionPath:
			if c.method != "PUT" || c.body["approval_policy"] != "all_external_contributors" {
				t.Fatal(c)
			}
			reads[c.path] = `{"approval_policy":"all_external_contributors"}`
		case repoPath + "/rulesets":
			if c.method != "POST" || c.body["enforcement"] != "active" {
				t.Fatal(c)
			}
			var existing []object
			if err := json.Unmarshal([]byte(reads[rulesPath]), &existing); err != nil {
				t.Fatal(err)
			}
			b, err := json.Marshal(append(existing, c.body["rules"].([]object)...))
			if err != nil {
				t.Fatal(err)
			}
			reads[rulesPath] = string(b)
		default:
			t.Fatal(c)
		}
		return nil
	}
	o.check = false
	for range 2 {
		if err := setupPublic(cfg, o, &out, gh, write); err != nil {
			t.Fatal(err)
		}
	}
	if len(labels) != 8 || len(written) != 3 || strings.Contains(reads[rulesPath], "required_status_checks") {
		t.Fatal(labels, written)
	}
	o.qualityRef = sha
	for range 2 {
		if err := setupPublic(cfg, o, &out, gh, write); err != nil {
			t.Fatal(err)
		}
	}
	if len(written) != 4 || len(written[3].body["rules"].([]object)) != 1 || !strings.Contains(reads[rulesPath], qualityCheck) {
		t.Fatal(written)
	}
	cfg.CIRepositories = map[string]string{"GROUP/NEW": strings.Repeat("a", 64)}
	if err := setupPublic(cfg, o, &out, gh, nil); err == nil {
		t.Fatal("ignored explicit caller pin")
	}
	cfg.CIRepositories[sampleRepo] = workflow.GeneratedPin(sha)
	if err := setupPublic(cfg, o, &out, gh, nil); err == nil {
		t.Fatal("case collision not rejected")
	}
}

func TestPublicSetupRefusesIncompleteReads(t *testing.T) {
	cfg := lockConfig(t)
	o := options{setupRepo: sampleRepo}
	reads := map[string]string{
		repoPath:       newRepoResponse,
		protectionPath: `{"approval_policy":"first_time_contributors_new_to_github"}`,
		rulesPath:      `[{"type":"pull_request","parameters":{"required_approving_review_count":2}},{"type":"deletion"}]`,
	}
	gh := func(args ...string) ([]byte, error) {
		if args[1] == "--paginate" {
			return []byte("[[]]"), nil
		}
		if args[1] == "--method" {
			t.Fatal("label write before settings validated")
		}
		return []byte(reads[args[1]]), nil
	}
	for find, replace := range map[string]string{
		"public": "private", `"fork":false`: `"fork":true`, `"admin":true`: `"admin":false`, sampleRepo: "group/other",
		"disabled": "missing", "all": "unknown", "main": "other",
	} {
		reads[repoPath] = strings.Replace(newRepoResponse, find, replace, 1)
		if setupPublic(cfg, o, io.Discard, gh, nil) == nil {
			t.Fatal(find)
		}
	}
	reads[repoPath] = newRepoResponse
	for _, key := range []string{rulesPath, protectionPath, repoPath} {
		v := reads[key]
		delete(reads, key)
		if setupPublic(cfg, o, io.Discard, gh, nil) == nil {
			t.Fatal(key)
		}
		reads[key] = v
	}
	o.qualityRef = strings.Repeat("f", 40)
	if setupPublic(cfg, o, io.Discard, gh, nil) == nil {
		t.Fatal("missing caller")
	}
	o.qualityRef = ""
	plan, err := protections(cfg, o, gh)
	if err != nil || len(plan) != 3 || len(plan[2].body["rules"].([]object)) != 1 {
		t.Fatal(plan, err)
	}
	for _, write := range []func(change) error{func(change) error { return errors.New("refused") }, func(change) error { return nil }} {
		if setupPublic(cfg, o, io.Discard, gh, write) == nil {
			t.Fatal("accepted failed or ignored write")
		}
	}
	for _, bad := range []any{"invalid", []any{"bad/name"}, []any{"factory:working-review"}, []any{1}} {
		cfg.Raw["repository_labels"] = bad
		if setupPublic(cfg, o, io.Discard, nil, nil) == nil {
			t.Fatal("unsafe label", bad)
		}
	}
}
