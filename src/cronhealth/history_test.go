package cronhealth

import (
	"database/sql"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"software-factory/config"
)

func execSQL(t *testing.T, db *sql.DB, query string, args ...any) {
	t.Helper()
	if _, err := db.Exec(query, args...); err != nil {
		t.Fatal(err)
	}
}

func database(t *testing.T, path string) *sql.DB {
	t.Helper()
	db, err := sql.Open("sqlite3", path)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if err := db.Close(); err != nil {
			t.Error(err)
		}
	})
	return db
}

func profile(t *testing.T) (config.Config, *sql.DB) {
	t.Helper()
	t.Setenv("FACTORY_STAGE_WORKER", "")
	t.Setenv("GITHUB_ACTIONS", "")
	root := t.TempDir()
	t.Chdir(root)
	cfg := config.Config{Root: root, Home: filepath.Join(root, "profile with spaces"), Progress: filepath.Join(root, "logs", "progress.jsonl"), Installed: true, Runs: filepath.Join(root, "runs")}
	dir := filepath.Join(cfg.Home, "cron")
	if err := config.WriteFile(filepath.Join(dir, "jobs.json"), []byte(`{"jobs":[
 {"name":"software-factory-tick","id":"tick","script":"factory-scan.sh","no_agent":true,"enabled":true},
 {"name":"software-factory-daily-review","id":"daily","script":"daily-review-job.sh","enabled":true},
 {"name":"private","id":"other","enabled":true}]}`)); err != nil {
		t.Fatal(err)
	}
	db := database(t, filepath.Join(dir, "executions.db"))
	execSQL(t, db, `CREATE TABLE executions(id TEXT PRIMARY KEY,job_id TEXT,status TEXT,delivery_outcome TEXT,scheduled_instant TEXT,started_at TEXT,finished_at TEXT,error TEXT);
 CREATE TABLE cron_incidents(job_id TEXT,state TEXT,closed_at TEXT);`)
	sessions := database(t, filepath.Join(cfg.Home, "state.db"))
	execSQL(t, sessions, `CREATE TABLE sessions (id TEXT,source TEXT);
 CREATE TABLE session_admissions (seq INTEGER PRIMARY KEY,principal_id TEXT,request_id TEXT,target_session_id TEXT,transcript_mark INTEGER);
 CREATE TABLE messages (id INTEGER PRIMARY KEY,session_id TEXT,role TEXT,tool_name TEXT,tool_call_id TEXT,content TEXT,tool_calls TEXT);
 INSERT INTO sessions VALUES('s','cron');
 INSERT INTO session_admissions VALUES(1,'cron-owner','cron:tick:live','s',0);
 INSERT INTO messages VALUES(1,'s','tool','terminal','a','{"status":"blocked","error":"private text"}',NULL);`)
	return cfg, db
}

func insert(t *testing.T, db *sql.DB, id, job, status, delivery string, start time.Time) {
	t.Helper()
	execSQL(t, db, "INSERT INTO executions VALUES (?,?,?,?,?,?,?,?)", id, job, status, delivery,
		start.Add(-2*time.Second).UTC().Format(time.RFC3339Nano), start.Format(time.RFC3339Nano), start.Add(time.Second).Format(time.RFC3339Nano), "script failed private text")
}

func historyFrom(t *testing.T, cfg config.Config) history {
	t.Helper()
	h, err := load(cachePath(cfg), time.Time{})
	if err != nil {
		t.Fatal(err)
	}
	return h
}

func TestReadOnlySnapshot(t *testing.T) {
	cfg, db := profile(t)
	at := time.Now().In(time.FixedZone("local", 3600)).Add(-time.Hour)
	insert(t, db, "old", "tick", completed, "delivered", at.Add(-48*time.Hour))
	insert(t, db, "bad", "tick", failed, "delivered", at)
	insert(t, db, "live", "tick", completed, "failed", at.Add(time.Minute))
	insert(t, db, "quiet", "tick", completed, suppressed, at.Add(2*time.Minute))
	insert(t, db, "previous", "daily", completed, "queued", at)
	insert(t, db, "other", "other", failed, failed, at)
	insert(t, db, "cancel", "daily", "cancelled", "", at)
	execSQL(t, db, "INSERT INTO executions(id,job_id,status) VALUES('current','daily','running')")
	execSQL(t, db, "INSERT INTO executions(id,job_id,status,finished_at) VALUES('gap','tick','missed',?)", at.Format(time.RFC3339Nano))
	execSQL(t, db, "INSERT INTO cron_incidents VALUES ('tick','resolved',?),('daily','alerted',?),('other','alerted',?)", at, at, at)
	report := Snapshot(cfg, at.Add(-time.Hour), time.Now())
	j := report.Tick
	if report.Status != "ok" || !j.Enabled || j.Completed != 2 || j.Failed != 1 || j.Recovered != 1 || j.Causes["script"] != 1 ||
		j.DeliveryFailures != 1 || j.Suppressed != 1 || j.CatchUps != 1 || j.Resolved != 1 || j.Open != 0 || j.AgentRuns != 1 || j.Denied != 1 ||
		j.MaxDelayMS != 2000 || j.MeanMS != 1000 || j.MaxMS != 1000 || report.Daily.Queued != 1 || report.Daily.Completed != 1 || report.Daily.Other != 1 || report.Daily.Open != 1 {
		t.Fatalf("report=%+v tick=%+v daily=%+v", report, j, report.Daily)
	}
	if _, err := os.Stat(cachePath(cfg)); !os.IsNotExist(err) {
		t.Fatal("preview changed history")
	}
	data, _ := json.Marshal(report)
	if strings.Contains(string(data), "private") {
		t.Fatal("raw data copied")
	}
	src, err := open(cfg.Home)
	if err != nil {
		t.Fatal(err)
	}
	defer src.close()
	if _, err = src.executions.Exec("UPDATE executions SET status='failed'"); err == nil {
		t.Fatal("database was writable")
	}
}

func TestCaptureSurvivesRotationUntilSuccessfulDailyRun(t *testing.T) {
	cfg, db := profile(t)
	at := time.Now().Add(-time.Hour).UTC()
	insert(t, db, "live", "tick", completed, "queued", at)
	capture := func(want int) history {
		t.Helper()
		if err := Capture(cfg); err != nil {
			t.Fatal(err)
		}
		h := historyFrom(t, cfg)
		if len(h.Runs) != want {
			t.Fatalf("expected %d runs, got %+v", want, h)
		}
		return h
	}
	capture(1)
	execSQL(t, db, "UPDATE executions SET delivery_outcome='delivered'")
	h := capture(1)
	if h.Runs["live"].Activity.Denied != 1 || h.Runs["live"].Delivery != "delivered" {
		t.Fatal(h)
	}
	contents, err := os.ReadFile(filepath.Clean(cachePath(cfg)))
	if err != nil || strings.Contains(string(contents), "private text") {
		t.Fatal("unsafe history", err)
	}
	execSQL(t, db, "DELETE FROM executions")
	insert(t, db, "late", "tick", completed, suppressed, at.Add(20*time.Minute))
	if Snapshot(cfg, at, time.Now()).Tick.Completed != 2 {
		t.Fatal("lost cached run after rotation")
	}
	insert(t, db, "review", "daily", failed, "delivered", at.Add(10*time.Minute))
	publish := func(through time.Time) {
		if err := config.WriteJSON(filepath.Join(filepath.Dir(cfg.Progress), "daily-report.json"), map[string]Report{"cron_health": {Status: "ok", Through: through}}); err != nil {
			t.Fatal(err)
		}
	}
	publish(at.Add(10*time.Minute + time.Millisecond))
	capture(3)
	insert(t, db, "next", "daily", completed, "delivered", at.Add(15*time.Minute))
	capture(4) // A later success without a matching report cannot consume evidence.
	through := at.Add(15*time.Minute + time.Millisecond)
	publish(through)
	h = capture(2)
	if !h.Since.Equal(through) || h.Runs["late"].Job != "tick" || h.Runs["next"].Job != "daily" {
		t.Fatal(h)
	}
	capture(2)
}

func TestUnavailableHistoryAndWorkerGuards(t *testing.T) {
	cfg, db := profile(t)
	at := time.Now().Add(-time.Hour)
	insert(t, db, "live", "tick", completed, "delivered", at)
	snapshot := func() Report { return Snapshot(cfg, at.Add(-time.Minute), time.Now()) }
	t.Setenv("FACTORY_STAGE_WORKER", "1")
	if Capture(cfg) == nil || snapshot().Status != "unavailable" {
		t.Fatal("worker read profile")
	}
	t.Setenv("FACTORY_STAGE_WORKER", "")
	cfg.Installed = false
	if Capture(cfg) == nil {
		t.Fatal("checkout wrote history")
	}
	cfg.Installed = true
	execSQL(t, db, "DROP TABLE cron_incidents")
	if snapshot().Status != "partial" {
		t.Fatal("missing incidents looked healthy")
	}
	path := cachePath(cfg)
	if err := config.WriteFile(path, []byte("malformed")); err != nil {
		t.Fatal(err)
	}
	if Capture(cfg) == nil || snapshot().Status != "unavailable" {
		t.Fatal("replaced unreadable state")
	}
	if b, _ := os.ReadFile(filepath.Clean(path)); string(b) != "malformed" {
		t.Fatal("history changed")
	}
	if err := config.WriteFile(filepath.Join(cfg.Home, "cron", "jobs.json"), []byte(`{"jobs":[]}`)); err != nil {
		t.Fatal(err)
	}
	if _, err := open(cfg.Home); err == nil {
		t.Fatal("missing jobs accepted")
	}
	if _, err := readOnly(filepath.Join(cfg.Home, "absent")); err == nil {
		t.Fatal("missing database accepted")
	}
}

func TestClassifications(t *testing.T) {
	for message, want := range map[string]string{"permission denied": "permission", "script error": "script", "model failed": "model_or_provider", "agent failed": "agent", "private": "other"} {
		if cause(message) != want {
			t.Fatal(message)
		}
	}
	j := summarize(config.CronJob{ID: "tick", Enabled: true, State: "paused"}, history{Runs: map[string]run{"a": {Status: completed, Job: "tick", MissingActivity: true, Activity: activity{Agent: true}}}})
	if j.Enabled || j.NoTools != 1 || j.Missing != 1 || j.Failed != 0 {
		t.Fatal(j)
	}
}

func TestLateDeliveryAndPartialReview(t *testing.T) {
	cfg, db := profile(t)
	start := time.Now().UTC().Add(-time.Hour)
	insert(t, db, "queued", "tick", completed, "queued", start)
	insert(t, db, "unavailable", "tick", failed, "delivered", start)
	if err := Capture(cfg); err != nil {
		t.Fatal(err)
	}
	h := historyFrom(t, cfg)
	r := h.Runs["unavailable"]
	r.MissingActivity = true
	h.Runs["unavailable"] = r
	if err := config.WriteJSON(cachePath(cfg), h); err != nil {
		t.Fatal(err)
	}
	execSQL(t, db, "DELETE FROM executions WHERE id='unavailable'")
	insert(t, db, "review", "daily", completed, "delivered", start.Add(time.Minute))
	report := Report{Status: "partial", Through: start.Add(time.Minute + time.Millisecond)}
	if err := config.WriteJSON(filepath.Join(filepath.Dir(cfg.Progress), "daily-report.json"), map[string]Report{"cron_health": report}); err != nil {
		t.Fatal(err)
	}
	if err := Capture(cfg); err != nil {
		t.Fatal(err)
	}
	h = historyFrom(t, cfg)
	if len(h.Runs) != 2 || h.Runs["queued"].Delivery != "queued" {
		t.Fatal(h)
	}
	insert(t, db, "rotated", "tick", completed, "queued", start.Add(2*time.Minute))
	if err := Capture(cfg); err != nil {
		t.Fatal(err)
	}
	execSQL(t, db, "DELETE FROM executions WHERE id='rotated'")
	execSQL(t, db, "UPDATE executions SET delivery_outcome='failed' WHERE id='queued'")
	if err := Capture(cfg); err != nil {
		t.Fatal(err)
	}
	check := Snapshot(cfg, start, time.Now())
	if check.Status != "ok" || check.Tick.DeliveryFailures != 1 || check.Tick.Completed != 1 || check.Tick.Failed != 0 || check.Tick.Unconfirmed != 1 || check.Tick.Queued != 0 {
		t.Fatal(check.Tick)
	}
}
