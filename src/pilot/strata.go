package pilot

import (
	"bufio"
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strings"
)

const model = "gyro-gyro-s"
const endpoint = "http://127.0.0.1:47831/v1/"

type request struct {
	Model    string
	Messages []map[string]string
	Tools    []json.RawMessage
	Stream   bool
}

type event struct {
	Model, ID string
	Created   int64
	Error     any
	Usage     any
	Choices   []struct {
		Finish string `json:"finish_reason"`
		Delta  struct {
			Role, Content string
			ToolCalls     []json.RawMessage `json:"tool_calls"`
			FunctionCall  any               `json:"function_call"`
			Refusal       any
		}
	}
}

func validText(text string) bool {
	return strings.TrimSpace(text) != "" && !strings.Contains(strings.ToLower(text), "<think>")
}

var errStream = errors.New("incomplete or non-text Strata response")

func (e event) text() (string, error) {
	if e.Model != model || e.Error != nil {
		return "", errStream
	}
	if len(e.Choices) == 0 && e.Usage != nil {
		return "", nil
	}
	if len(e.Choices) != 1 {
		return "", errStream
	}
	c := e.Choices[0]
	if c.Finish != "" && c.Finish != "stop" {
		return "", errStream
	}
	d := c.Delta
	if (d.Role != "" && d.Role != "assistant") || len(d.ToolCalls) > 0 || d.FunctionCall != nil || d.Refusal != nil {
		return "", errStream
	}
	return d.Content, nil
}

// Hermes expects a single completion, while local Strata sends SSE chunks.
func streamedReply(r io.Reader) (map[string]any, error) {
	s := bufio.NewScanner(io.LimitReader(r, 2<<20))
	var content strings.Builder
	var final *event
	for s.Scan() {
		rest, ok := strings.CutPrefix(s.Text(), "data:")
		if !ok {
			continue
		}
		data := strings.TrimSpace(rest)
		if data == "[DONE]" {
			return answer(final, content.String())
		}
		var e event
		if json.Unmarshal([]byte(data), &e) != nil {
			return nil, errStream
		}
		text, err := e.text()
		if err != nil {
			return nil, err
		}
		if len(e.Choices) == 0 {
			continue
		}
		if final != nil {
			return nil, errStream
		}
		content.WriteString(text)
		if e.Choices[0].Finish == "stop" {
			final = &e
		}
	}
	return nil, errStream
}

func answer(final *event, text string) (map[string]any, error) {
	if final == nil || final.ID == "" || !validText(text) {
		return nil, errStream
	}
	msg := map[string]string{"role": "assistant", "content": text}
	return map[string]any{
		"model": model, "object": "chat.completion", "id": final.ID, "created": final.Created,
		"choices": []map[string]any{{"index": 0, "finish_reason": "stop", "message": msg}},
	}, nil
}

func localClient() *http.Client {
	return &http.Client{Transport: &http.Transport{Proxy: nil}, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
}

func (p pilot) send(req *http.Request) (io.ReadCloser, error) {
	resp, err := p.client.Do(req)
	if err != nil {
		return nil, err
	}
	if resp.StatusCode != http.StatusOK {
		_ = resp.Body.Close()
		return nil, fmt.Errorf("local Strata returned HTTP %d", resp.StatusCode)
	}
	return resp.Body, nil
}

func (p pilot) checkModel() error {
	req, err := http.NewRequestWithContext(p.ctx, http.MethodGet, endpoint+"models", nil)
	if err != nil {
		return err
	}
	body, err := p.send(req)
	if err != nil {
		return err
	}
	defer body.Close()
	var available struct{ Data []struct{ ID string } }
	if err = json.NewDecoder(io.LimitReader(body, 1<<20)).Decode(&available); err != nil {
		return errors.New("invalid Strata model list")
	}
	for _, row := range available.Data {
		if row.ID == model {
			return nil
		}
	}
	return errors.New("local Strata model unavailable")
}

func (p pilot) complete(r request) (map[string]any, error) {
	invalid := errors.New("expected text-only local review")
	if r.Model != model || r.Stream || len(r.Tools) != 0 || len(r.Messages) == 0 {
		return nil, invalid
	}
	for _, m := range r.Messages {
		_, hasText := m["content"]
		if len(m) != 2 || !hasText || (m["role"] != "system" && m["role"] != "user") {
			return nil, invalid
		}
	}
	payload, err := json.Marshal(map[string]any{"model": model, "messages": r.Messages, "max_tokens": 512, "stream": true, "reasoning_effort": "none"})
	if err != nil || len(payload) > 96000 {
		return nil, invalid
	}
	req, err := http.NewRequestWithContext(p.ctx, http.MethodPost, endpoint+"chat/completions", bytes.NewReader(payload))
	if err != nil {
		return nil, err
	}
	req.Header.Set("Accept", "text/event-stream")
	req.Header.Set("Content-Type", "application/json")
	body, err := p.send(req)
	if err != nil {
		return nil, err
	}
	defer body.Close()
	return streamedReply(body)
}
