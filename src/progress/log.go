package progress

import (
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"maps"
	"math"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"time"

	"software-factory/config"
)

// A worker can report at most one day of elapsed seconds. This does not
// limit how long a job runs or how long a transcript may measure it.
func Duration(v any) (float64, bool) {
	n, err := strconv.ParseFloat(fmt.Sprint(v), 64)
	return n, err == nil && n >= 0 && n <= 86400
}

func Terminal(status string) bool {
	return status == "ok" || status == "fail" || status == "blocked" || status == "escalated"
}

func sanitizeEvent(event map[string]any) {
	for key, limit := range map[string]int{"error": 1000, "note": 1000, "thought": 1200, "answers": 3000} {
		value, _ := event[key].(string)
		text := Sanitize(value, limit)
		if text != "" {
			event[key] = text
		} else if key == "thought" || key == "answers" {
			delete(event, key)
		}
	}
	for key, limit := range map[string]int{"tools": 60, "commands": 200, "actions": 120} {
		count := 40
		if key == "tools" {
			count = 20
		}
		list := cleanList(values(event[key]), limit, count)
		if key == "tools" {
			slices.Sort(list)
		}
		if len(list) > 0 {
			event[key] = list
		} else {
			delete(event, key)
		}
	}
	if calls, ok := event["tool_calls"].(int); !ok || calls < 1 {
		delete(event, "tool_calls")
	}
}

// Append writes one complete JSON object after acquiring the rotation lock.
func Append(cfg config.Config, event map[string]any) error {
	row := maps.Clone(event)
	if row == nil {
		return errors.New("empty progress event")
	}
	if _, ok := row["ts"]; !ok {
		row["ts"] = time.Now().UTC().Format(time.RFC3339Nano)
	}
	sanitizeEvent(row)
	data, err := json.Marshal(row)
	if err != nil {
		return err
	}
	path := filepath.Clean(cfg.Progress)
	if err = os.MkdirAll(filepath.Dir(path), 0700); err != nil {
		return err
	}
	return config.WithLock(path+".lock", -1, func() error {
		root, err := os.OpenRoot(filepath.Dir(path))
		if err != nil {
			return err
		}
		defer root.Close()
		f, err := root.OpenFile(filepath.Base(path), os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0600)
		if err != nil {
			return err
		}
		_, err = f.Write(append(data, '\n'))
		return errors.Join(err, f.Close())
	})
}

// AppendTranscript preserves scanner-confirmed actions and never consumes
// a worker summary until its complete footer has been read.
func AppendTranscript(cfg config.Config, event map[string]any, path string) error {
	detail := extract(path)
	if event["kind"] == "worker-summary" && detail == nil {
		return errors.New("incomplete worker transcript")
	}
	row := maps.Clone(event)
	if row == nil {
		return errors.New("empty progress event")
	}
	for key, value := range detail {
		if key == "actions" {
			row[key] = append(slices.Clone(values(row[key])), values(value)...)
		} else if _, ok := row[key]; !ok {
			row[key] = value
		}
	}
	return Append(cfg, row)
}

func parseArgs(args []string) (map[string]any, error) {
	fs := flag.NewFlagSet("factory-log", flag.ContinueOnError)
	fields := map[string]*string{}
	for _, name := range []string{"item", "stage", "approved-by", "approved-at", "error", "note", "thought", "answer", "tools", "transcript"} {
		fields[name] = fs.String(name, "", name)
	}
	kind := fs.String("kind", "stage", "event type")
	status := fs.String("status", "ok", "event status")
	worker := fs.String("worker", "none", "worker runtime")
	duration := fs.Float64("duration", 0, "elapsed seconds")
	attempt := fs.Int("attempt", 0, "stage attempt")
	calls := fs.Int("tool-calls", 0, "number of tool calls")
	var commands, acts []string
	fs.Func("commands", "executed commands", func(s string) error { commands = append(commands, cliValues(s)...); return nil })
	fs.Func("actions", "confirmed actions", func(s string) error { acts = append(acts, cliValues(s)...); return nil })
	if err := fs.Parse(args); err != nil {
		return nil, err
	}
	if fs.NArg() != 0 {
		return nil, errors.New("factory-log accepts flags only")
	}
	if math.IsNaN(*duration) || *duration < 0 || *duration > 86400 {
		return nil, errors.New("--duration must be elapsed seconds from 0 through 86400. For longer runs use --transcript")
	}
	event := map[string]any{
		"kind": *kind, "item": *fields["item"], "stage": *fields["stage"], "status": *status, "worker": *worker,
		"duration_s": *duration, "error": *fields["error"], "note": *fields["note"],
		"thought": *fields["thought"], "answers": *fields["answer"], "tools": *fields["tools"], "commands": commands, "actions": acts, "tool_calls": *calls,
	}
	fs.Visit(func(f *flag.Flag) {
		if f.Name == "attempt" {
			event["attempt"] = *attempt
		}
	})
	for key, flagName := range map[string]string{"approved_by": "approved-by", "approved_at": "approved-at"} {
		if value := *fields[flagName]; value != "" {
			event[key] = value
		}
	}
	sanitizeEvent(event)
	if *duration == 0 {
		delete(event, "duration_s")
	}
	for key, value := range extract(*fields["transcript"]) {
		if _, ok := event[key]; !ok {
			event[key] = value
		}
	}
	if _, ok := event["duration_s"]; !ok {
		event["duration_s"] = 0.0
	}
	return event, nil
}

// Run implements factory-log.
func Run(cfg config.Config, args []string) error {
	event, err := parseArgs(args)
	if err != nil {
		return err
	}
	if err = Append(cfg, event); err != nil {
		return err
	}
	if event["kind"] == "stage" && Terminal(event["status"].(string)) && event["duration_s"] == 0.0 {
		fmt.Println("WARNING duration-zero: the scanner will measure elapsed time from the run transcript during collection.")
	}
	fmt.Printf("logged {\"kind\": %q, \"item\": %q, \"stage\": %q, \"status\": %q}\n", event["kind"], event["item"], event["stage"], event["status"])
	return nil
}
