package checks

import (
	"encoding/base64"
	"errors"
	"strconv"
	"strings"
	"time"

	"software-factory/config"
	"software-factory/policy"
	"software-factory/workflow"
)

const apiPrefix = "repos/"

func headPaths(gh github, repo string, pr int, head string) ([]string, error) {
	var tree struct {
		Truncated *bool
		Tree      []struct{ Path, Type string }
	}
	if get(gh, &tree, "api", apiPrefix+repo+"/git/trees/"+head+"?recursive=1") != nil || tree.Truncated == nil || *tree.Truncated || tree.Tree == nil {
		return nil, ErrUnreadable
	}
	var paths []string
	for _, item := range tree.Tree {
		if item.Path == "" {
			return nil, ErrUnreadable
		}
		switch item.Type {
		case "blob":
			paths = append(paths, item.Path)
		case "tree", "commit":
		default:
			return nil, ErrUnreadable
		}
	}
	var pull struct {
		HeadRefOid   string
		ChangedFiles *int
		Files        []struct{ Path, ChangeType string }
	}
	if get(gh, &pull, "pr", "view", strconv.Itoa(pr), "--repo", repo, "--json", "headRefOid,files,changedFiles") != nil ||
		pull.HeadRefOid != head || pull.Files == nil || pull.ChangedFiles == nil || len(pull.Files) != *pull.ChangedFiles {
		return nil, ErrUnreadable
	}
	for _, file := range pull.Files {
		if file.Path == "" {
			return nil, ErrUnreadable
		}
		if file.ChangeType != "DELETED" {
			paths = append(paths, file.Path)
		}
	}
	return paths, nil
}
func verifyLocal(c config.Config, repo string, pr int, head string, lines []string, gh github) error {
	paths, err := headPaths(gh, repo, pr, head)
	if err != nil {
		return err
	}
	n, err := policy.Evidence(c, lines, policy.Languages(paths))
	if err != nil {
		return err
	}
	if strings.Contains(lines[4], "sonar=ci") {
		if err = SonarJob(gh, repo, head); err != nil {
			return err
		}
	}
	if n == 0 {
		return nil
	}
	registry := c.Raw["quality"].(record)["exceptions_path"].(string)
	var data workflow.Content
	if get(gh, &data, "api", apiPrefix+repo+"/contents/"+registry+"?ref="+head) != nil || data.Encoding != "base64" || data.Path != registry {
		return ErrUnreadable
	}
	raw, err := base64.StdEncoding.Strict().DecodeString(data.Content)
	if err != nil {
		return ErrUnreadable
	}
	entries, err := policy.Registry(raw, time.Now())
	if err != nil || len(entries) < n {
		return errors.New("exceptions exceed the head registry")
	}
	return nil
}

func SonarJob(gh github, repo, head string) error {
	var data struct {
		Count int   `json:"total_count"`
		Runs  []job `json:"check_runs"`
	}
	if get(gh, &data, "api", apiPrefix+repo+"/commits/"+head+"/check-runs?filter=latest&per_page=100") != nil || data.Count != len(data.Runs) {
		return ErrUnreadable
	}
	found := false
	for _, row := range data.Runs {
		if row.Name != "sonar" && row.Name != "quality / sonar" {
			continue
		}
		if found || row.Head != head || row.Status != "completed" || row.Conclusion != "success" {
			return errors.New("no successful Sonar job on this head")
		}
		found = true
	}
	if !found {
		return ErrUnreadable
	}
	return nil
}
