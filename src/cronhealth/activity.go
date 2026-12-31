package cronhealth

import (
	"database/sql"
	"encoding/json"
	"errors"
	"regexp"
	"slices"
	"strings"
)

type activity struct {
	Agent    bool     `json:"agent,omitempty"`
	Idle     bool     `json:"idle,omitempty"`
	Tools    int      `json:"tools,omitempty"`
	Commands int      `json:"commands,omitempty"`
	Repeats  int      `json:"repeats,omitempty"`
	Failed   int      `json:"failed,omitempty"`
	Denied   int      `json:"denied,omitempty"`
	Issues   []string `json:"issues,omitempty"`
}

// Hermes records the exact execution in the admission request. Select only
// calls, structured terminal outcomes and the current monitor digest, never
// command output, the preceding diff or the agent's response.
const activityQuery = `
SELECT a.seq, coalesce(m.role,''), coalesce(m.tool_name,''), coalesce(m.tool_call_id,''),
 coalesce(m.role='assistant' AND lower(trim(m.content,char(9,10,13,32)))='tick: nothing actionable.',0),
 CASE
 WHEN m.role='assistant' THEN coalesce(m.tool_calls,'')
 WHEN m.role='user' AND instr(m.content,?3)>0 THEN substr(m.content,instr(m.content,?3)+length(?3),65536)
 WHEN m.role='tool' AND m.tool_name='terminal' AND json_valid(m.content) THEN
  CASE WHEN m.content->>'status' IN ('blocked','denied','disabled') THEN 'denied'
       WHEN m.content->>'status'='pending_approval' THEN ''
       WHEN m.content->>'status'='error' OR
            (json_type(m.content,'$.exit_code')='integer' AND m.content->>'exit_code'<>0) THEN 'failed'
       ELSE '' END
 ELSE '' END
FROM session_admissions a JOIN sessions s ON s.id=a.target_session_id AND s.source='cron'
LEFT JOIN messages m ON m.session_id=s.id AND m.id>a.transcript_mark
WHERE a.principal_id='cron-owner' AND a.request_id=('cron:' || ?1 || ':' || ?2)
ORDER BY m.id`

func activityFor(db *sql.DB, jobID, executionID string) (activity, error) {
	rows, err := db.Query(activityQuery, jobID, executionID, "### Current output\n\n```\n")
	if err != nil {
		return activity{}, err
	}
	defer rows.Close()
	var a activity
	var admission int64
	calls := map[string]invocation{}
	seen := map[invocation]bool{}
	for rows.Next() {
		var seq int64
		var idle bool
		var role, tool, id, data string
		if err := rows.Scan(&seq, &role, &tool, &id, &idle, &data); err != nil {
			return activity{}, err
		}
		if a.Agent && admission != seq {
			return activity{}, errors.New("ambiguous cron admission")
		}
		a.Agent, admission = true, seq
		switch role {
		case "user":
			a.digest(data)
		case "assistant":
			a.Idle = idle // Ordered by message ID, so only the final reply counts.
			terminalCalls(data, calls)
		case "tool":
			a.Tools++
			if tool == "terminal" {
				a.command(calls[id], data, seen)
			}
		}
	}
	slices.Sort(a.Issues)
	a.Issues = slices.Compact(a.Issues)
	return a, rows.Err()
}

type invocation struct{ Command, Workdir string }

func terminalCalls(data string, calls map[string]invocation) {
	var requests []struct {
		ID       string
		Function struct{ Name, Arguments string }
	}
	if json.Unmarshal([]byte(data), &requests) != nil {
		return
	}
	for _, r := range requests {
		var cmd invocation
		if r.ID != "" && r.Function.Name == "terminal" && json.Unmarshal([]byte(r.Function.Arguments), &cmd) == nil {
			calls[r.ID] = cmd
		}
	}
}

var (
	issueID     = regexp.MustCompile(`^[a-zA-Z0-9][\w-]{0,38}/[\w][\w.-]{0,99}#[1-9]\d{0,18}$`)
	commandItem = regexp.MustCompile(`^(?:\./)?(?:bin/)?factory(?:\.exe)?\s+(?:factory-scan\s+--launch-pending|factory-log(?:\s+--kind\s+[\w-]+)?\s+--item)\s+(\S+)`)
)

func (a *activity) digest(data string) {
	current, _, ok := strings.Cut(data, "\n```")
	if !ok {
		return
	}
	for line := range strings.SplitSeq(current, "\n") {
		if key, _, ok := strings.Cut(line, " "); ok && issueID.MatchString(key) {
			a.Issues = append(a.Issues, key)
		}
	}
}

func (a *activity) command(cmd invocation, outcome string, seen map[invocation]bool) {
	a.Commands++
	switch outcome {
	case "denied":
		a.Denied++
	case "failed":
		a.Failed++
	}
	if cmd.Command == "" {
		return
	}
	if seen[cmd] {
		a.Repeats++
	}
	seen[cmd] = true
	if match := commandItem.FindStringSubmatch(cmd.Command); match != nil {
		if key := strings.Trim(match[1], "'\""); issueID.MatchString(key) {
			a.Issues = append(a.Issues, key)
		}
	}
}
