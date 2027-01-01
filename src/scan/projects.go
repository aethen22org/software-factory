package scan

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"time"

	"software-factory/config"
)

func projectToken(cfg config.Config) string {
	if v := os.Getenv("GH_PROJECTS_TOKEN"); v != "" {
		return v
	}
	file := filepath.Join(cfg.Home, ".env")
	if config.Redirected(file) {
		return ""
	}
	data, err := os.ReadFile(filepath.Clean(file))
	if err != nil {
		return ""
	}
	fallback := ""
	for line := range strings.SplitSeq(string(data), "\n") {
		k, v, ok := strings.Cut(line, "=")
		if ok && k == "GH_PROJECTS_TOKEN" && strings.TrimSpace(v) != "" {
			return strings.TrimSpace(v)
		}
		if ok && k == "GH_TOKEN" {
			fallback = strings.TrimSpace(v)
		}
	}
	return fallback
}

func (e *engine) graph(query string, variables row) (row, error) {
	if e.graphql != nil {
		return e.graphql(query, variables)
	}
	return Project(e.cfg, query, variables)
}

// Project confines the optional projects token to GraphQL requests.
func Project(cfg config.Config, query string, variables row) (row, error) {
	token := projectToken(cfg)
	if token == "" {
		return nil, errors.New("no projects token")
	}
	raw, err := json.Marshal(row{"query": query, "variables": variables})
	if err != nil {
		return nil, err
	}
	req, err := http.NewRequest(http.MethodPost, "https://api.github.com/graphql", bytes.NewReader(raw))
	if err != nil {
		return nil, err
	}
	req.Header.Set("Authorization", "Bearer "+token)
	req.Header.Set("Content-Type", "application/json")
	client := http.Client{Timeout: 90 * time.Second, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	res, err := client.Do(req)
	if err != nil {
		return nil, errors.New("project API unavailable")
	}
	defer res.Body.Close()
	var reply row
	if res.StatusCode != http.StatusOK || json.NewDecoder(res.Body).Decode(&reply) != nil || reply["errors"] != nil || obj(reply["data"]) == nil {
		return nil, errors.New("project query failed")
	}
	return obj(reply["data"]), nil
}
func rows(value any) []row {
	list, _ := value.([]any)
	var out []row
	for _, v := range list {
		if obj(v) != nil {
			out = append(out, obj(v))
		}
	}
	return out
}
func nodes(parent row, name string) []row { return rows(obj(parent[name])["nodes"]) }

const listProjects = `query($org:String!, $after:String) {
 organization(login:$org) { projectsV2(first:100, after:$after) {
  pageInfo { hasNextPage endCursor }
  nodes { id number closed }
 } }
}`

const projectItems = `query($project:ID!, $field:String!, $after:String) {
 node(id:$project) { ... on ProjectV2 {
  id viewerCanUpdate
  field(name:$field) { ... on ProjectV2SingleSelectField { id options { id name } } }
  items(first:100, after:$after) {
   pageInfo { hasNextPage endCursor }
   nodes { id type isArchived createdAt creator { login }
    content { __typename ... on DraftIssue { title }
     ... on Issue { number state stateReason repository { nameWithOwner }
      labels(first:100) { nodes { name } pageInfo { hasNextPage } }
     }
    }
    status: fieldValueByName(name:$field) { ... on ProjectV2ItemFieldSingleSelectValue { name } }
   }
  }
 } }
}`

const statusMutation = `mutation($project:ID!, $item:ID!, $field:ID!, $option:String!){
 updateProjectV2ItemFieldValue(input:{projectId:$project,itemId:$item,fieldId:$field,value:{singleSelectOptionId:$option}}) { projectV2Item { id } }
}`

func nextPage(page row, vars row) (bool, error) {
	info := obj(page["pageInfo"])
	if info["hasNextPage"] == false {
		return false, nil
	}
	cursor := str(info["endCursor"])
	if info["hasNextPage"] != true || cursor == "" || cursor == vars["after"] {
		return false, errors.New("incomplete project page")
	}
	vars["after"] = cursor
	return true, nil
}

func (e *engine) projects(sync bool) error {
	org := field(e.cfg.Raw["owners"], "org")
	if org == "" {
		return nil
	}
	vars := row{"org": org}
	for {
		data, err := e.graph(listProjects, vars)
		if err != nil {
			return err
		}
		page := obj(obj(data["organization"])["projectsV2"])
		projects := rows(page["nodes"])
		if len(projects) == 0 && vars["after"] == nil {
			e.lines = append(e.lines, "PROJECTS none")
		}
		for _, p := range projects {
			if p["closed"] != false {
				continue
			}
			if err := e.project(org, p, sync); err != nil {
				return err
			}
		}
		if more, err := nextPage(page, vars); !more {
			return err
		}
	}
}

// A linked card mirrors the issue. Reading a draft for handoff validation
// must never write a status, and a board column never grants approval.
func (e *engine) project(org string, p row, sync bool) error {
	cfg := obj(e.cfg.Raw["projects"])
	n := number(p["number"])
	name := fmt.Sprintf("%s/%d", org, n)
	vars := row{"project": p["id"], "field": cfg["status_field"]}
	for {
		data, err := e.graph(projectItems, vars)
		board := obj(data["node"])
		if err != nil || str(board["id"]) == "" || board["id"] != p["id"] {
			return errors.New("cannot read project " + name)
		}
		for _, card := range nodes(board, "items") {
			if sync && n == number(cfg["board"]) {
				e.syncCard(board, card)
			}
			e.card(name, card)
		}
		if more, err := nextPage(obj(board["items"]), vars); !more {
			return err
		}
	}
}

func (e *engine) cardStatus(content row) string {
	repo := field(content["repository"], "nameWithOwner")
	if content["__typename"] != "Issue" || number(content["number"]) < 1 ||
		!slices.ContainsFunc(e.watched, func(r string) bool { return strings.EqualFold(r, repo) }) {
		return ""
	}
	if content["state"] == "CLOSED" {
		return map[string]string{"COMPLETED": "Done", "NOT_PLANNED": "Cancelled"}[str(content["stateReason"])]
	}
	page := obj(content["labels"])
	if content["state"] != "OPEN" || obj(page["pageInfo"])["hasNextPage"] != false {
		return ""
	}
	labels, err := labelsOf(row{"labels": page["nodes"]})
	if err != nil {
		return ""
	}
	switch strings.TrimSuffix(phase(labels), inFlight) {
	case "queued", "await-owner-acceptance":
		return "Backlog"
	case "triage", awaitTriage:
		return "Triage"
	case "spec", awaitSpec:
		return "Approved"
	case "coding":
		return "Building"
	case "review", "adversary", "review-recheck", "await-merge":
		return "Review"
	}
	return ""
}

func (e *engine) syncCard(board, card row) {
	if card["type"] != "ISSUE" || card["isArchived"] != false || str(card["id"]) == "" {
		return
	}
	status := e.cardStatus(obj(card["content"]))
	if status == "" || status == field(card["status"], "name") {
		return
	}
	f := obj(board["field"])
	for _, opt := range rows(f["options"]) {
		if opt["name"] != status || str(opt["id"]) == "" || str(f["id"]) == "" || board["viewerCanUpdate"] != true {
			continue
		}
		reply, err := e.graph(statusMutation, row{"project": board["id"], "item": card["id"], "field": f["id"], "option": opt["id"]})
		item := obj(reply["updateProjectV2ItemFieldValue"])["projectV2Item"]
		if err == nil && field(item, "id") == card["id"] {
			card["status"] = row{"name": status}
			return
		}
		break
	}
	e.problem("project item " + str(card["id"]) + " status pending " + status)
}

func (e *engine) card(project string, card row) {
	key := "project:" + project + "/card/" + str(card["id"])
	if !projectKey.MatchString(key) {
		e.problem("invalid project card")
		return
	}
	if card["isArchived"] != false {
		e.lines = append(e.lines, key+" archived none")
		return
	}
	status := strings.ToLower(field(card["status"], "name"))
	if status == "" {
		status = "backlog"
	}
	stage := map[string]string{"backlog": "queued", "building": "coding", "done": "terminal"}[status]
	if stage == "" {
		stage = status
	}
	e.lines = append(e.lines, key+" "+stage+" "+str(card["type"]))
	entry := e.ledger[key]
	if entry == nil {
		entry = row{}
	}
	entry["card_status"] = status
	creator := field(card["creator"], "login")
	if card["type"] != "DRAFT_ISSUE" || status != "backlog" || !e.operator(creator) {
		return
	}
	operator := row{"actor": creator, "ts": card["createdAt"]}
	e.queue(row{"key": key, "project": project, "card": card["id"], "operator": operator,
		"title": strings.TrimSpace(field(card["content"], "title")), "action": newRepo, "stage": "triage"}, entry)
}
