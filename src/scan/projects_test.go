package scan

import (
	"errors"
	"testing"
)

func boardFixture(t *testing.T) *fixture {
	f := setup(t)
	f.watched = []string{repo}
	f.cfg.Raw["owners"] = row{"org": "org"}
	f.cfg.Raw["projects"] = row{"board": 3, "status_field": "Stage"}
	return f
}

func boardPage(next string, nodes ...any) row {
	return row{"nodes": nodes, "pageInfo": row{"hasNextPage": next != "", "endCursor": next}}
}

func boardIssue(label string) row {
	return row{"__typename": "Issue", "number": 1, "state": "OPEN", "repository": row{"nameWithOwner": "Org/Demo"},
		"labels": boardPage("", row{"name": label})}
}

func boardItems(page row) row {
	field := row{"id": "status", "options": []any{row{"id": "review", "name": "Review"}}}
	return row{"node": row{"id": "p", "viewerCanUpdate": true, "field": field, "items": page}}
}

func TestCardStatus(t *testing.T) {
	f := boardFixture(t)
	for label, want := range map[string]string{
		queued: "Backlog", waiting: "Backlog", "factory:triage": "Triage", awaiting: "Triage",
		working + "triage": "Triage", "factory:spec": "Approved", working + "spec": "Approved", specApproval: "Approved",
		"factory:coding": "Building", working + "coding": "Building", reviewLabel: "Review", ready: "Review",
		working + "review": "Review", working + "adversary": "Review", working + "review-recheck": "Review",
		"factory:blocked": "", escalated: "", "enhancement": "", done: "",
	} {
		if got := f.cardStatus(boardIssue(label)); got != want {
			t.Errorf("%s: got %q, want %q", label, got, want)
		}
	}
	issue := boardIssue(done)
	issue["state"] = "CLOSED"
	for reason, want := range map[string]string{"COMPLETED": "Done", "NOT_PLANNED": "Cancelled", "": ""} {
		issue["stateReason"] = reason
		if got := f.cardStatus(issue); got != want {
			t.Errorf("%s: got %q, want %q", reason, got, want)
		}
	}
}

func TestCardStatusGuards(t *testing.T) {
	f := boardFixture(t)
	for key, bad := range map[string]any{
		"repository": row{"nameWithOwner": "other/demo"},
		"number":     0, "state": nil, "__typename": "PullRequest",
		"labels": boardPage("more", row{"name": reviewLabel}),
	} {
		issue := boardIssue(reviewLabel)
		issue[key] = bad
		if got := f.cardStatus(issue); got != "" {
			t.Errorf("unsafe %s generated %q", key, got)
		}
	}
}

func TestProjectsPaginateAndMirror(t *testing.T) {
	f := boardFixture(t)
	card := row{"id": "i", "type": "ISSUE", "isArchived": false, "status": row{"name": "Triage"}, "content": boardIssue(reviewLabel)}
	writes := 0
	f.graphql = func(query string, vars row) (row, error) {
		switch query {
		case listProjects:
			page := boardPage("boards", row{"id": "closed", "number": 1, "closed": true}, row{"id": "other", "number": 2, "closed": false})
			if vars["after"] == "boards" {
				page = boardPage("", row{"id": "p", "number": 3, "closed": false})
			}
			return row{"organization": row{"projectsV2": page}}, nil
		case projectItems:
			if vars["project"] == "other" {
				return row{"node": row{"id": "other", "items": boardPage("", card)}}, nil
			}
			if vars["project"] != "p" || vars["field"] != "Stage" {
				t.Fatal(vars)
			}
			if vars["after"] == "cards" {
				return boardItems(boardPage("", card)), nil
			}
			archived := row{"id": "a", "type": "ISSUE", "isArchived": true, "content": boardIssue(reviewLabel)}
			return boardItems(boardPage("cards", archived)), nil
		case statusMutation:
			if vars["project"] != "p" || vars["item"] != "i" || vars["field"] != "status" || vars["option"] != "review" {
				t.Fatal(vars)
			}
			writes++
			return row{"updateProjectV2ItemFieldValue": row{"projectV2Item": row{"id": "i"}}}, nil
		}
		t.Fatal(query)
		return nil, nil
	}
	for range 2 {
		if err := f.projects(true); err != nil || f.errs != 0 || len(f.work) != 0 || writes != 1 {
			t.Fatal("only the stale linked issue should move, once", err, f.lines, writes)
		}
	}
}

func TestProjectsRetryUnconfirmedWrites(t *testing.T) {
	f := boardFixture(t)
	card := row{"id": "i", "type": "ISSUE", "isArchived": false, "content": boardIssue(reviewLabel)}
	board := boardItems(boardPage("", card))
	writes := 0
	f.graphql = func(query string, vars row) (row, error) {
		switch query {
		case listProjects:
			return row{"organization": row{"projectsV2": boardPage("", row{"id": "p", "number": 3, "closed": false})}}, nil
		case projectItems:
			return board, nil
		case statusMutation:
			writes++
			if writes == 1 {
				return nil, errors.New("unavailable")
			}
			id := "wrong"
			if writes == 3 {
				id = "i"
			}
			return row{"updateProjectV2ItemFieldValue": row{"projectV2Item": row{"id": id}}}, nil
		}
		t.Fatal(query)
		return nil, nil
	}
	for n := 0; n <= 3; n++ {
		obj(board["node"])["viewerCanUpdate"] = n > 0
		before := f.errs
		err := f.projects(true)
		failed := err != nil || f.errs != before
		if writes != n || failed != (n < 3) {
			t.Fatalf("pass %d: %d writes, error %v, digest %v", n, writes, err, f.lines)
		}
	}
}
