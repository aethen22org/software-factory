package scan

import (
	"bytes"
	"os"
	"testing"

	"software-factory/config"
)

func TestStatusSnapshot(t *testing.T) {
	f := setup(t)
	var out bytes.Buffer
	if err := f.status(&out); err != nil || out.Len() != 0 {
		t.Fatal(err, out.String())
	}
	f.ledger[key] = row{"phase": awaitTriage}
	f.ledger[repo+"#2"] = row{"phase": "terminal"}
	f.ledger[repo+"#3"] = row{"phase": "triage-in-flight"}
	if err := f.save(); err != nil {
		t.Fatal(err)
	}
	work := []row{
		{"key": key, "action": toSpec, "wait": waitWorkerExit, "signal": "private"},
		{"key": repo + "#2", "action": toSpec, "wait": "untrusted"},
		{"key": repo + "#3", "action": "start-triage", "wait": waitLocalCapacity},
		{"key": repo + "#4", "action": "start-triage", "wait": waitLocalCapacity},
		{"key": "untrusted", "action": toSpec, "wait": waitWorkerExit},
		{"key": repo + "#5", "action": "invalid", "wait": waitWorkerExit},
	}
	state := row{"work": work, "spawned": []row{{"key": repo + "#3"}}}
	if err := config.WriteJSON(f.pendingPath(), state); err != nil {
		t.Fatal(err)
	}
	want := key + " spec waiting for worker-exit\n" + repo + "#3 triage-in-flight\n" + repo + "#4 triage waiting for local-capacity\n"
	if err := f.status(&out); err != nil || out.String() != want || len(f.calls) != 0 {
		t.Fatal(err, out.String(), f.calls)
	}
	if Status(f.cfg, nil) != nil || Status(f.cfg, []string{"extra"}) == nil {
		t.Fatal("invalid status command")
	}
	for _, path := range []string{f.pendingPath(), f.cfg.Ledger} {
		if err := os.WriteFile(path, []byte("{"), 0600); err != nil || f.status(&out) == nil {
			t.Fatal("malformed state", err)
		}
	}
}
