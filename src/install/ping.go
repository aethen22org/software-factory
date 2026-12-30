package install

import (
	"context"
	"fmt"
	"io"
	"regexp"
	"strings"

	"software-factory/config"
	"software-factory/progress"
	"software-factory/runner/host"
)

var issue = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_][A-Za-z0-9_.-]*#[1-9]\d*$`)

func post(item, body string) error {
	repo, n, _ := strings.Cut(item, "#")
	cmd, err := host.Command(context.Background(), "gh", "api", "--method", "POST", "repos/"+repo+"/issues/"+n+"/comments", "--field", "body=@-")
	if err != nil {
		return err
	}
	cmd.Stdin = strings.NewReader(body)
	return cmd.Run()
}

func userLabel(group string, paths []string) string {
	if len(paths) == 1 {
		return paths[0]
	}
	return fmt.Sprintf("%s files=%d example=%s", group, len(paths), paths[0])
}

// Report names and counts only. No live values or contents leave the host.
func (r *result) decisions(item string) (string, []object) {
	var body strings.Builder
	fmt.Fprintf(&body, "Runtime drift for %s. No files were copied.\n\n", item)
	var rows []object
	for _, group := range keys(r.users) {
		files := r.users[group]
		fmt.Fprintf(&body, "USER-CONFIG %s is present locally and absent from origin/main.\n", userLabel(group, files))
		rows = append(rows, object{"kind": "drift", "item": item, "file": group, "user_paths": files, "decision": "pending", "repo_state": "absent from origin/main", "runtime_state": fmt.Sprintf("present (%d files)", len(files))})
	}
	if len(r.users) > 0 {
		body.WriteString("Choose keep-runtime to leave a group in place or adopt-repo to review a change that tracks it.\n")
	}
	states := map[string]string{}
	for _, line := range r.live {
		fields := strings.Fields(line)
		if len(fields) >= 2 && strings.HasPrefix(fields[0], "ASSERT-") {
			states[fields[1]] = fields[0]
		}
	}
	if len(states) > 0 {
		body.WriteString("\nASSERTION DRIFT\n")
	}
	for _, path := range keys(states) {
		status := "declared in origin/main"
		if states[path] == "ASSERT-MISSING" {
			status = "absent from origin/main"
		}
		fmt.Fprintf(&body, "%s %s (%s)\n", path, states[path], status)
		rows = append(rows, object{"kind": "drift", "item": item, "file": path, "decision": "pending", "repo_state": status, "runtime_state": states[path]})
	}
	if len(states) > 0 {
		body.WriteString("Choose adopt-live to review a sanitized repository change or change-runtime to update the live setting yourself.\n")
	}
	body.WriteString("<!-- factory-bot -->")
	return body.String(), rows
}

func (r *result) ping(cfg config.Config, o options, w io.Writer, send func(string, string) error) error {
	body, rows := r.decisions(o.ping)
	switch {
	case len(rows) == 0:
		fmt.Fprintf(w, "drift-pinged item=%s user_config=0 comment=none\n", o.ping)
	case o.dry:
		fmt.Fprintln(w, body)
		fmt.Fprintf(w, "drift-pinged item=%s user_config=%d dry-run=yes drift_rows=0\n", o.ping, len(r.users))
	default:
		if err := validateProgress(cfg); err != nil {
			return err
		}
		if err := send(o.ping, body); err != nil {
			return err
		}
		for _, row := range rows {
			if err := progress.Append(cfg, row); err != nil {
				return err
			}
		}
		fmt.Fprintf(w, "drift-pinged item=%s user_config=%d\n", o.ping, len(r.users))
	}
	return nil
}
