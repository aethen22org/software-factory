package scan

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"os"
	"path/filepath"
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

const listProjects = `query($org:String!) { organization(login:$org) { projectsV2(first:100) {
 nodes { number items(first:100) { nodes { id type isArchived createdAt creator { login }
 content { ... on DraftIssue { title } } status: fieldValueByName(name:"Status") {
 ... on ProjectV2ItemFieldSingleSelectValue { name } } } } } } } }`

func (e *engine) projects() error {
	org := field(e.cfg.Raw["owners"], "org")
	if org == "" {
		return nil
	}
	data, err := e.graph(listProjects, row{"org": org})
	if err != nil {
		return err
	}
	projects := nodes(obj(data["organization"]), "projectsV2")
	if len(projects) == 0 {
		e.lines = append(e.lines, "PROJECTS none")
	}
	for _, p := range projects {
		for _, card := range nodes(p, "items") {
			e.card(fmt.Sprintf("%s/%d", org, number(p["number"])), card)
		}
	}
	return nil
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

const linkedQuery = `query($org:String!, $board:Int!){ organization(login:$org) { projectV2(number:$board) {
 id items(first:100) { nodes { id content { __typename ... on Issue { number repository { nameWithOwner } } } } }
 fields(first:100){ nodes { ... on ProjectV2SingleSelectField { id name options { id name } } } }
} } }`
const doneMutation = `mutation($project:ID!, $item:ID!, $field:ID!, $option:String!){
 updateProjectV2ItemFieldValue(input:{projectId:$project,itemId:$item,fieldId:$field,value:{singleSelectOptionId:$option}}) { projectV2Item { id } }
}`

func (i *issue) cardDone() error {
	org := field(i.cfg.Raw["owners"], "org")
	if org == "" {
		return nil
	}
	board := obj(i.cfg.Raw["projects"])
	data, err := i.graph(linkedQuery, row{"org": org, "board": max(1, number(board["board"]))})
	if err != nil {
		return nil
	} // Cards mirror issues, a missing project credential is not a gate.
	project := obj(obj(data["organization"])["projectV2"])
	card := i.linkedCard(project)
	if card == "" {
		return nil
	}
	for _, f := range nodes(project, "fields") {
		if f["name"] != board["status_field"] {
			continue
		}
		for _, opt := range rows(f["options"]) {
			if opt["name"] == "Done" {
				_, err = i.graph(doneMutation, row{"project": project["id"], "item": card, "field": f["id"], "option": opt["id"]})
				return err
			}
		}
	}
	return nil
}
func (i *issue) linkedCard(project row) string {
	for _, item := range nodes(project, "items") {
		c := obj(item["content"])
		if c["__typename"] == "Issue" && field(c["repository"], "nameWithOwner") == i.repo && number(c["number"]) == i.num {
			return str(item["id"])
		}
	}
	return ""
}
