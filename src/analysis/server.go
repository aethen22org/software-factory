package analysis

import (
	"context"
	"crypto/rand"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"maps"
	"net/http"
	"net/url"
	"os"
	"slices"
	"strconv"
	"strings"
	"time"
)

const localURL = "http://127.0.0.1:9000"
const maxPages = 10

type server struct {
	base, auth, token string
	request           *http.Request
	transport         http.RoundTripper
}
type params map[string]string

func connect(base, token string) (*server, error) {
	u, err := url.Parse(base)
	if err != nil || u.Hostname() == "" || u.User != nil || u.Fragment != "" || u.RawQuery != "" {
		return nil, errors.New("invalid Sonar URL")
	}
	local := slices.Contains([]string{"127.0.0.1", "localhost", "::1"}, u.Hostname())
	if u.Scheme != "https" && (u.Scheme != "http" || !local) {
		return nil, errors.New("expected HTTPS or loopback Sonar URL")
	}
	base = strings.TrimRight(base, "/")
	request, err := http.NewRequestWithContext(context.Background(), http.MethodGet, base+"/api/", nil)
	if err != nil {
		return nil, err
	}
	s := &server{base: base, request: request, token: token, transport: &http.Transport{Proxy: nil}}
	if token != "" {
		s.auth = "Bearer " + token
	}
	return s, nil
}

func (s *server) api(route string, post bool, args params, out any) error {
	values := url.Values{}
	for k, v := range args {
		values.Set(k, v)
	}
	// All requests share the validated origin. Data from a previous response
	// may be a query value but can never change the request authority.
	if strings.ContainsAny(route, ".?#%\\") || strings.Count(route, "/") != 1 {
		return errors.New("invalid Sonar route")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	req := s.request.Clone(ctx)
	req.URL.Path += route
	req.URL.RawPath = ""
	if post {
		req.Method = http.MethodPost
		body := values.Encode()
		req.ContentLength = int64(len(body))
		req.Body = io.NopCloser(strings.NewReader(body))
	} else {
		req.URL.RawQuery = values.Encode()
	}
	req.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	if s.auth != "" {
		req.Header.Set("Authorization", s.auth)
	}
	// One exchange only. Never follow redirects with a Sonar credential.
	response, err := s.transport.RoundTrip(req)
	if err != nil {
		return fmt.Errorf("unavailable Sonar API %s", route)
	}
	defer response.Body.Close()
	switch response.StatusCode {
	case 200, 201, 204:
	default:
		return fmt.Errorf("Sonar API %s returned HTTP %d", route, response.StatusCode)
	}
	if out != nil && json.NewDecoder(io.LimitReader(response.Body, 16<<20)).Decode(out) != nil {
		return fmt.Errorf("invalid Sonar response from %s", route)
	}
	return nil
}

func (s *server) close() {
	if t, ok := s.transport.(*http.Transport); ok {
		t.CloseIdleConnections()
	}
}

func (s *server) post(route string, args params) error         { return s.api(route, true, args, nil) }
func (s *server) get(route string, args params, out any) error { return s.api(route, false, args, out) }

func (s *server) ready() error {
	for range 90 {
		var health struct{ Status string }
		if s.get("system/status", nil, &health) == nil && health.Status == "UP" {
			return nil
		}
		time.Sleep(2 * time.Second)
	}
	return errors.New("SonarQube unavailable")
}

// Only the disposable loopback instance is bootstrapped. Credentials go to
// the scanner via its process environment, never its arguments or logs.
func (s *server) bootstrap() error {
	password := os.Getenv("SONAR_BOOTSTRAP_PASSWORD")
	if password == "" || os.Getenv("GITHUB_ACTIONS") != "true" || s.base != localURL {
		return errors.New("missing disposable Sonar credentials")
	}
	if err := os.Unsetenv("SONAR_BOOTSTRAP_PASSWORD"); err != nil {
		return err
	}
	basic := func(p string) string { return "Basic " + base64.StdEncoding.EncodeToString([]byte("admin:"+p)) }
	s.auth = basic(password)
	next := rand.Text() + "aA1!"
	if err := s.post("users/change_password", params{"login": "admin", "previousPassword": password, "password": next}); err != nil {
		return err
	}
	s.auth = basic(next)
	var reply struct{ Token string }
	if err := s.api("user_tokens/generate", true, params{"name": "factory-ci"}, &reply); err != nil {
		return err
	}
	if reply.Token == "" {
		return errors.New("empty Sonar token")
	}
	s.token, s.auth = reply.Token, "Bearer "+reply.Token
	return nil
}

var profilesByLanguage = map[string][]string{
	"python": {"py"}, "javascript": {"js", "ts"}, "go": {"go"}, "kotlin": {"kotlin"}, "terraform": {"terraform"}, "dockerfile": {"docker"}, "yaml": {"yaml"},
}

func (s *server) project(name string, languages []string) error {
	var projects struct{ Components []struct{ Key string } }
	if err := s.get("projects/search", params{"projects": name}, &projects); err != nil {
		return err
	}
	if !slices.ContainsFunc(projects.Components, func(c struct{ Key string }) bool { return c.Key == name }) {
		if err := s.post("projects/create", params{"project": name, "name": name}); err != nil {
			return err
		}
	}
	for _, lang := range languages {
		for _, profile := range profilesByLanguage[lang] {
			if err := s.post("qualityprofiles/add_project", params{"project": name, "language": profile, "qualityProfile": "Sonar way"}); err != nil {
				return err
			}
		}
	}
	return nil
}

func (s *server) configure(project string, rules conditions, languages []string) error {
	if err := s.project(project, languages); err != nil {
		return err
	}
	gate := "Factory strict IaC"
	if _, ok := rules["coverage"]; ok {
		gate = "Factory strict coverage"
	}
	type named struct{ Name string }
	var gates struct{ Qualitygates []named }
	if err := s.get("qualitygates/list", nil, &gates); err != nil {
		return err
	}
	if !slices.Contains(gates.Qualitygates, named{gate}) {
		if err := s.post("qualitygates/create", params{"name": gate}); err != nil {
			return err
		}
	}
	if err := s.reconcile(gate, rules); err != nil {
		return err
	}
	if err := s.post("qualitygates/select", params{"projectKey": project, "gateName": gate}); err != nil {
		return err
	}
	var selected struct{ QualityGate named }
	if err := s.get("qualitygates/get_by_project", params{"project": project}, &selected); err != nil {
		return err
	}
	if selected.QualityGate.Name != gate {
		return errors.New("Sonar project gate mismatch")
	}
	return nil
}

type rule struct {
	Op    string
	Limit int
}
type conditions map[string]rule

func gateRules(q map[string]any, coverage bool) conditions {
	rules := conditions{"violations": {"GT", q["max_issues"].(int)}, "duplicated_lines_density": {"GT", q["duplication_max"].(int)}}
	for _, name := range []string{"security", "reliability", "maintainability"} {
		rules["software_quality_"+name+"_rating"] = rule{"GT", 1}
	}
	if coverage {
		rules["coverage"] = rule{"LT", q["coverage_min"].(int)}
	}
	return rules
}

func (s *server) rules(gate string) (conditions, params, error) {
	var response struct {
		Conditions []struct {
			ID, Metric, Op string
			Error          json.Number
		}
	}
	if err := s.get("qualitygates/show", params{"name": gate}, &response); err != nil {
		return nil, nil, err
	}
	state, ids := conditions{}, params{}
	for _, c := range response.Conditions {
		value, err := c.Error.Float64()
		if c.ID == "" || c.Metric == "" || ids[c.Metric] != "" || err != nil || value != float64(int(value)) {
			return nil, nil, errors.New("invalid gate condition")
		}
		state[c.Metric], ids[c.Metric] = rule{c.Op, int(value)}, c.ID
	}
	return state, ids, nil
}

// New Community Build gates include default new-code conditions. Replace
// them with the complete overall policy and verify the resulting gate.
func (s *server) reconcile(gate string, want conditions) error {
	current, ids, err := s.rules(gate)
	if err != nil {
		return err
	}
	for _, key := range slices.Sorted(maps.Keys(want)) {
		match := want[key]
		if current[key] == match {
			continue
		}
		args := params{"metric": key, "op": match.Op, "error": strconv.Itoa(match.Limit)}
		action := "create_condition"
		if id := ids[key]; id != "" {
			action = "update_condition"
			args["id"] = id
		} else {
			args["gateName"] = gate
		}
		if err = s.post("qualitygates/"+action, args); err != nil {
			return err
		}
	}
	for key, id := range ids {
		if _, ok := want[key]; !ok {
			if err = s.post("qualitygates/delete_condition", params{"id": id}); err != nil {
				return err
			}
		}
	}
	actual, _, err := s.rules(gate)
	if err != nil {
		return err
	}
	if !maps.Equal(actual, want) {
		return errors.New("Sonar gate condition mismatch")
	}
	return nil
}
