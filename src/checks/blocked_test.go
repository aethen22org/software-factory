package checks

import (
	"encoding/json"
	"strings"
	"testing"
)

func TestBlockedToolsAuthenticateAttempt(t *testing.T) {
	c := conf()
	text := "Factory quality: blocked N=" + head + "\nFactory head: " + head + "\nLanguages: terraform\nCoverage: terraform=exempt\nTools: trivy=blocked,tflint=local(0)\nExceptions: 0"
	r := Request{repo, 1, 4, head, "coding", entry(), []record{post(text)}}
	if len(BlockedTools(c, r)) != 1 || BlockedTools(c, r)["trivy"] == "" {
		t.Fatal("missing tool")
	}
	for _, change := range []func(record){
		func(p record) { p["updated_at"] = one },
		func(p record) { p["user"] = record{"login": "outside"} },
		func(p record) { p["created_at"], p["updated_at"] = one, one },
		func(p record) {
			p["body"] = strings.ReplaceAll(text, head, strings.Repeat("b", 40)) + "\nproof\n<!-- factory-bot -->"
		},
		func(p record) { p["body"] = post(strings.Replace(text, "blocked", "ok", 1))["body"] },
	} {
		p := post(text)
		change(p)
		r.Comments = []record{p}
		if len(BlockedTools(c, r)) > 0 {
			t.Fatal(p)
		}
	}
	r.PR = 5
	r.Comments = []record{post(text)}
	if len(BlockedTools(c, r)) > 0 {
		t.Fatal("wrong pr")
	}
	r.PR = 4
	r.Comments = []record{post("Factory coding: N=" + head + "\nAttempt 2: PR #4\nFactory blocker: ID operator required")}
	if Verify(c, r, nil) == nil {
		t.Fatal("coding block authorized delivery")
	}
}
func TestReusableSonarName(t *testing.T) {
	success := func(name string) job { return job{Name: name, Head: head, Conclusion: "success", Status: "completed"} }
	for _, tc := range []struct {
		good bool
		jobs []job
	}{
		{true, []job{success("quality / security"), success("quality / sonar")}},
		{false, []job{success("fork / sonar")}},
		{false, []job{success("sonar"), success("quality / sonar")}},
		{false, []job{{Name: "quality / sonar", Head: head, Status: "completed", Conclusion: "failure"}}},
	} {
		err := SonarJob(func(args ...string) ([]byte, error) {
			return json.Marshal(record{"total_count": len(tc.jobs), "check_runs": tc.jobs})
		}, repo, head)
		if (err == nil) != tc.good {
			t.Fatal(tc, err)
		}
	}
}
