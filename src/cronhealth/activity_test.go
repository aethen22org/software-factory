package cronhealth

import (
	"database/sql"
	"encoding/json"
	"reflect"
	"strings"
	"testing"

	_ "github.com/ncruces/go-sqlite3/driver"
)

func activityDB(t *testing.T) *sql.DB {
	t.Helper()
	db, err := sql.Open("sqlite3", ":memory:")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if err := db.Close(); err != nil {
			t.Error(err)
		}
	})
	db.SetMaxOpenConns(1)
	_, err = db.Exec(`
CREATE TABLE sessions (id TEXT,source TEXT);
CREATE TABLE session_admissions (seq INTEGER PRIMARY KEY,principal_id TEXT,request_id TEXT,target_session_id TEXT,transcript_mark INTEGER);
CREATE TABLE messages (id INTEGER PRIMARY KEY,session_id TEXT,role TEXT,tool_name TEXT,tool_call_id TEXT,content TEXT,tool_calls TEXT);
INSERT INTO sessions VALUES ('private','cron'),('other','cron'),('chat','cli');
INSERT INTO session_admissions VALUES (1,'cron-owner','cron:job:run','private',2),
 (2,'cron-owner','cron:job:other','other',0),(3,'cron-owner','cron:job:interactive','chat',0),
 (4,'outside','cron:job:run','other',0);
INSERT INTO messages (session_id,role,tool_name) VALUES ('private','tool','terminal'),('private','tool','terminal'),
 ('other','tool','terminal'),('private','tool','read_file');`)
	if err != nil {
		t.Fatal(err)
	}
	return db
}

func TestActivityIsScopedAndRedacted(t *testing.T) {
	db := activityDB(t)
	user := "private prompt\n-old/repo#1 review none\n### Current output\n\n```\nREPOS 1\n" +
		"org/api#2 review none\norg/api#2 handoff coding-delivered->review ready\n" +
		"../private#3 review none\norg/api#0 review none\n```\nother/issue#4 review none"
	if _, err := db.Exec("INSERT INTO messages (session_id,role,content) VALUES ('private','user',?)", user); err != nil {
		t.Fatal(err)
	}
	const launch = "bin/factory factory-scan --launch-pending 'org/api#1' 'revise-spec'"
	for _, call := range []struct{ id, command, result string }{
		{"a", launch, `{"exit_code":-1,"status":"blocked","error":"private"}`},
		{"b", launch, `{"exit_code":0,"output":"private error: blocked org/secret#5"}`},
		{"c", "echo private bin/factory factory-log --item org/secret#5", `{"exit_code":1}`},
		{"d", "bin/factory.exe factory-log --kind proposal --item org/api#3", `{"exit_code":null}`},
		{"e", "private", `{"status":"error"}`},
		{"f", "private", "invalid private output"},
	} {
		_, err := db.Exec(`INSERT INTO messages (session_id,role,tool_name,tool_call_id,content,tool_calls)
VALUES ('private','assistant',NULL,NULL,'private',json_array(json_object('id',?1,'function',
 json_object('name','terminal','arguments',printf('{"command":%s}',json_quote(?2)))))),
 ('private','tool','terminal',?1,?3,NULL)`, call.id, call.command, call.result)
		if err != nil {
			t.Fatal(err)
		}
	}
	got, err := activityFor(db, "job", "run")
	want := activity{Agent: true, Tools: 7, Commands: 6, Repeats: 2, Failed: 2, Denied: 1,
		Issues: []string{"org/api#1", "org/api#2", "org/api#3"}}
	if err != nil || !reflect.DeepEqual(got, want) {
		t.Fatal(got, err)
	}
	data, err := json.Marshal(got)
	if err != nil || strings.Contains(string(data), "private") || strings.Contains(string(data), "factory") {
		t.Fatal("activity exposed session data")
	}
}

func TestActivityRequiresExactAdmission(t *testing.T) {
	db := activityDB(t)
	for _, run := range []string{"missing", "interactive", "run%"} {
		if got, err := activityFor(db, "job", run); err != nil || !reflect.DeepEqual(got, activity{}) {
			t.Fatal(got, err)
		}
	}
	if _, err := db.Exec("INSERT INTO session_admissions VALUES (5,'cron-owner','cron:job:run','other',0)"); err != nil {
		t.Fatal(err)
	}
	if _, err := activityFor(db, "job", "run"); err == nil {
		t.Fatal("accepted ambiguous command evidence")
	}
}

func TestUnpairedCommandsDoNotInventRepeatsOrFailures(t *testing.T) {
	db := activityDB(t)
	_, err := db.Exec(`INSERT INTO messages (session_id,role,tool_name,content,tool_calls) VALUES
 ('private','assistant',NULL,NULL,'invalid'),
 ('private','tool','terminal','{"exit_code":-1,"status":"pending_approval"}',NULL),
 ('private','tool','terminal','{"exit_code":"unknown"}',NULL),
 ('private','tool','terminal','{"exit_code":2}',NULL)`)
	if err != nil {
		t.Fatal(err)
	}
	got, err := activityFor(db, "job", "run")
	if err != nil || !reflect.DeepEqual(got, activity{Agent: true, Tools: 4, Commands: 3, Failed: 1}) {
		t.Fatal(got, err)
	}
}

func TestIdleRequiresExactFinalReply(t *testing.T) {
	db := activityDB(t)
	for _, step := range []struct {
		role, text string
		idle       bool
	}{
		{"user", "TICK: nothing actionable.", false},
		{"assistant", "\n  Tick: NOTHING actionable.\r\n", true},
		{"assistant", "TICK: nothing actionable. More work followed.", false},
	} {
		if _, err := db.Exec("INSERT INTO messages (session_id,role,content) VALUES ('private',?,?)", step.role, step.text); err != nil {
			t.Fatal(err)
		}
		if got, err := activityFor(db, "job", "run"); err != nil || got.Idle != step.idle {
			t.Fatal(got, err)
		}
	}
}
