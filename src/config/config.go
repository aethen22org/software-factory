// Package config resolves the control plane once, before a command runs.
package config

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"strings"

	"go.yaml.in/yaml/v3"
)

type Config struct {
	Root, Home, State, Runs, Progress, Ledger string
	File, Bin, Scripts                        string
	Paths, CIRepositories                     map[string]string
	Raw                                       map[string]any
	Installed                                 bool
}

func first(values ...string) string {
	for _, v := range values {
		if v != "" {
			return v
		}
	}
	return ""
}

func defaultHome() string {
	if v := os.Getenv("LOCALAPPDATA"); v != "" {
		return filepath.Join(v, "hermes")
	}
	home, _ := os.UserHomeDir()
	return filepath.Join(home, ".local", "share", "hermes")
}

func mapping(raw map[string]any, key string) (map[string]string, error) {
	result := map[string]string{}
	if raw[key] == nil {
		return result, nil
	}
	obj, ok := raw[key].(map[string]any)
	if !ok {
		return nil, fmt.Errorf("expected mapping in %s", key)
	}
	for k, item := range obj {
		value, ok := item.(string)
		if !ok {
			return nil, fmt.Errorf("expected string in %s.%s", key, k)
		}
		result[k] = value
	}
	return result, nil
}

func read(path string) (map[string]any, error) {
	directory, err := os.OpenRoot(filepath.Dir(path))
	if err != nil {
		return nil, err
	}
	defer directory.Close()
	data, err := directory.ReadFile(filepath.Base(path))
	if err != nil {
		return nil, err
	}
	var raw map[string]any
	if err = yaml.Unmarshal(data, &raw); err != nil {
		return nil, err
	}
	if raw["owners"] == nil && raw["gate_owner"] == nil {
		return nil, errors.New("not a factory configuration")
	}
	return raw, nil
}

// Load locates the config from the binary, never a worker's current directory.
func Load(exe string) (Config, error) {
	var c Config
	bin := filepath.Dir(exe)
	base := filepath.Dir(bin)
	home := first(os.Getenv("HERMES_HOME"), defaultHome())
	installed := filepath.Join(home, "runtime", "software-factory", "bin")
	c.Bin = bin
	c.Installed = filepath.Clean(bin) == filepath.Clean(installed)
	c.Scripts = filepath.Join(base, "src", "cron")
	if c.Installed {
		c.Scripts = filepath.Join(home, "scripts")
	}
	c.File = os.Getenv("FACTORY_CONFIG")
	if c.File == "" {
		if root := os.Getenv("FACTORY_REPO"); root != "" {
			c.File = filepath.Join(root, "config.yaml")
		} else if c.Installed {
			c.File = filepath.Join(c.Scripts, "factory-config.yaml")
		} else {
			c.File = filepath.Join(base, "config.yaml")
		}
	}
	var err error
	if c.Raw, err = read(c.File); err != nil {
		return c, fmt.Errorf("read %s: %w", c.File, err)
	}
	if c.CIRepositories, err = mapping(c.Raw, "ci_repositories"); err != nil {
		return c, err
	}
	paths, err := mapping(c.Raw, "paths")
	if err != nil {
		return c, err
	}
	local, _ := c.Raw["local_root"].(string)
	root := strings.ReplaceAll(paths["repo_root"], "{local_root}", local)
	// CI and local development copies own their state. The installed binary uses
	// the repository declared in its marker, never the Hermes profile directory.
	if !c.Installed && os.Getenv("FACTORY_CONFIG") == "" {
		root = base
	}
	c.Root = filepath.Clean(first(os.Getenv("FACTORY_REPO"), root, base))
	c.Home = filepath.Clean(first(os.Getenv("HERMES_HOME"), paths["hermes_home"], home))
	paths["local_root"] = first(local, filepath.Dir(c.Root))
	paths["repo_root"] = c.Root
	paths["hermes_home"] = c.Home
	paths["config"] = c.File
	for k, fallback := range map[string]string{"state": "state", "runs": "runs", "progress": "logs/progress.jsonl", "ledger": "state/ledger.json"} {
		paths[k] = first(os.Getenv("FACTORY_"+strings.ToUpper(k)), paths[k], filepath.Join(c.Root, fallback))
	}
	if err = resolve(paths); err != nil {
		return c, err
	}
	c.Paths = paths
	c.State, c.Runs, c.Progress, c.Ledger = paths["state"], paths["runs"], paths["progress"], paths["ledger"]
	return c, nil
}

var placeholder = regexp.MustCompile(`\{[a-zA-Z_][a-zA-Z0-9_]*\}`)

func resolve(paths map[string]string) error {
	for range len(paths) + 1 {
		pending := false
		for k, v := range paths {
			if !placeholder.MatchString(v) {
				continue
			}
			pending = true
			v = expand(v, paths)
			paths[k] = v
		}
		if !pending {
			for k, v := range paths {
				if v != "" {
					paths[k] = filepath.Clean(v)
				}
			}
			return nil
		}
	}
	return errors.New("unknown or cyclic path placeholder")
}

func expand(v string, paths map[string]string) string {
	for name, value := range paths {
		if !placeholder.MatchString(value) {
			v = strings.ReplaceAll(v, "{"+name+"}", value)
		}
	}
	return v
}
