package scan

import (
	"os"
	"path/filepath"
	"testing"
)

func TestRefreshOnlyAfterApprovedFactoryMerge(t *testing.T) {
	t.Setenv("GITHUB_ACTIONS", "")
	t.Setenv("FACTORY_STAGE_WORKER", "")
	const factory = "aethen22org/software-factory"
	for _, tc := range []struct {
		source, target          string
		approved, merged, queue bool
	}{
		{factory, factory, true, true, true},
		{factory, repo, true, true, false},
		{repo, factory, true, true, false},
		{factory, factory, false, true, false},
		{factory, factory, true, false, false},
	} {
		f := setup(t, ready, reviewLabel)
		f.cfg.Installed = true
		i := f.makeIssue()
		i.repo, i.target = tc.source, tc.target
		i.pr = &pull{num: prNum, head: head}
		landing := row{"checks": "pass"}
		if tc.approved {
			landing["approval_meta"] = row{"merge": row{"actor": author, "ts": at(13)}}
		}
		i.entry["landing"] = landing
		f.pr["headRefName"] = i.branch()
		if tc.merged {
			f.pr["state"], f.pr["mergeCommit"] = "MERGED", row{"oid": old}
		}
		err := i.confirm()
		if (err == nil) != (tc.approved && tc.merged) {
			t.Fatalf("%+v: %v", tc, err)
		}
		body, err := os.ReadFile(filepath.Join(f.cfg.State, "runtime-refresh.sha"))
		if tc.queue && (err != nil || string(body) != old) || !tc.queue && !os.IsNotExist(err) {
			t.Fatalf("%+v: unexpected release request %q (%v)", tc, body, err)
		}
	}
}
