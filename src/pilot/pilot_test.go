package pilot

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"os"
	"os/exec"
	"slices"
	"strings"
	"testing"

	"software-factory/config"
)

const promptJSON = `{"model":"gyro-gyro-s","messages":[{"role":"user","content":"Review"}]}`
const stop = `data: {"model":"gyro-gyro-s","id":"test","created":123,"choices":[{"finish_reason":"stop","delta":{"content":"Good."}}]}` + "\n"
const done = "data: [DONE]\n"
const image = "sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"

type transport func(*http.Request) (*http.Response, error)

func (f transport) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

func TestProtocolPeer(t *testing.T) {
	switch os.Getenv("PILOT_TEST_PEER") {
	case "build":
		fmt.Println(image)
	case "review":
		var prompt string
		reader := json.NewDecoder(os.Stdin)
		if reader.Decode(&prompt) != nil || !strings.Contains(prompt, "$(false)") {
			os.Exit(1)
		}
		fmt.Println(promptJSON)
		var answer map[string]any
		if reader.Decode(&answer) != nil || answer["model"] != model {
			os.Exit(2)
		}
		fmt.Println(` "Good." `)
	default:
		return
	}
	os.Exit(0)
}

func TestPilot(t *testing.T) {
	counts := map[string]int{}
	p := pilot{ctx: t.Context(), client: localClient()}
	if p.client.Transport.(*http.Transport).Proxy != nil || p.client.CheckRedirect(nil, nil) != http.ErrUseLastResponse {
		t.Fatal("proxy or redirect enabled")
	}
	p.client.Transport = transport(func(req *http.Request) (*http.Response, error) {
		counts[req.Method]++
		body := `{"data":[{"id":"gyro-gyro-s"}]}`
		if req.Method == "POST" {
			if req.URL.String() != endpoint+"chat/completions" || req.Header.Get("Accept") != "text/event-stream" {
				t.Fatal(req.URL)
			}
			data, err := io.ReadAll(req.Body)
			if err != nil || !bytes.Contains(data, []byte(`"max_tokens":512`)) || !bytes.Contains(data, []byte(`"stream":true`)) {
				t.Fatal(string(data))
			}
			body = stop + done
		} else if req.URL.String() != endpoint+"models" {
			t.Fatal(req.URL)
		}
		return &http.Response{StatusCode: 200, Body: io.NopCloser(strings.NewReader(body))}, nil
	})
	p.cmd = func(ctx context.Context, args ...string) (*exec.Cmd, error) {
		mode := "build"
		if args[1] == "run" {
			mode = "review"
			for _, flag := range []string{"--rm", "--network=none", "--log-driver=none", "--read-only", "--cap-drop=ALL", image} {
				if !slices.Contains(args, flag) {
					t.Fatal(flag)
				}
			}
			for _, flag := range []string{"--env", "--mount", "--privileged", "$(false)"} {
				if strings.Contains(strings.Join(args, " "), flag) {
					t.Fatal(flag)
				}
			}
		}
		exe, err := os.Executable()
		if err != nil {
			return nil, err
		}
		cmd := &exec.Cmd{Path: exe, Args: []string{exe, "-test.run=^TestProtocolPeer$"}}
		cmd.Env = append(os.Environ(), "PILOT_TEST_PEER="+mode)
		return cmd, nil
	}
	if err := p.run(config.Config{}, []string{"--check"}, nil, io.Discard); err != nil || counts["POST"] != 0 {
		t.Fatal(err)
	}
	var out bytes.Buffer
	if err := p.run(config.Config{}, nil, strings.NewReader("+ $(false)"), &out); err != nil {
		t.Fatal(err)
	}
	var advice map[string]any
	if err := json.Unmarshal(out.Bytes(), &advice); err != nil || advice["advisory"] != true || advice["recommendations"] != "Good." || counts["POST"] != 1 {
		t.Fatal(err, out.String())
	}
}

func TestSSE(t *testing.T) {
	for _, bad := range []string{
		"", done, stop, stop + stop + done, strings.Replace(stop, "stop", "length", 1) + done,
		strings.Replace(stop, model, "other", 1) + done, strings.Replace(stop, "Good.", "<think>", 1) + done,
		strings.Replace(stop, "Good.", "", 1) + done, strings.Replace(stop, "content", `tool_calls":[{}],"content`, 1) + done,
		"data: {bad json}\n" + done, "data: {\"error\":true}\n" + stop + done,
	} {
		if _, err := streamedReply(strings.NewReader(bad)); err == nil {
			t.Fatalf("accepted %q", bad)
		}
	}
	stream := ": keepalive\n" + strings.Replace(stop, `"stop"`, "null", 1) + stop + `data: {"model":"gyro-gyro-s","usage":{"total":3},"choices":[]}` + "\n" + done
	result, err := streamedReply(strings.NewReader(stream))
	if err != nil || result["choices"].([]map[string]any)[0]["message"].(map[string]string)["content"] != "Good.Good." {
		t.Fatal(err, result)
	}
}

func TestRejectInvalid(t *testing.T) {
	p := pilot{ctx: t.Context()}
	for _, diff := range [][]byte{nil, []byte(" "), {0}, {255}, bytes.Repeat([]byte("x"), maxDiff+1)} {
		if _, err := p.review(image, diff); err == nil {
			t.Fatal("accepted invalid diff")
		}
	}
	for _, raw := range []string{
		strings.Replace(promptJSON, model, "cloud", 1), strings.Replace(promptJSON, "user", "tool", 1),
		strings.Replace(promptJSON, "Review", strings.Repeat("x", 96001), 1),
		`{"stream":true,` + promptJSON[1:], `{"tools":[{}],` + promptJSON[1:],
	} {
		var r request
		if err := json.Unmarshal([]byte(raw), &r); err != nil {
			t.Fatal(err)
		}
		if _, err := p.complete(r); err == nil {
			t.Fatal("accepted invalid request")
		}
	}
	p.client = &http.Client{Transport: transport(func(*http.Request) (*http.Response, error) {
		return &http.Response{StatusCode: 307, Body: http.NoBody}, nil
	})}
	if p.checkModel() == nil {
		t.Fatal("redirect accepted")
	}
	if Run(config.Config{}, []string{"--wrong"}) == nil {
		t.Fatal("accepted unrecognized option")
	}
}
