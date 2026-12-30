// Package install audits and installs an approved Software Factory release.
package install

import (
	"bufio"
	"bytes"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"

	"software-factory/config"
	"software-factory/spawn"
	"software-factory/version"
)

const (
	mainBranch = "main"
	defaultRef = "origin/main"
	configFile = "config.yaml"
	marker     = "factory-config.yaml"
	legacyTip  = "ec4ffff00da69fe4ce066b827aefdec290ed7257"
)

var objectID = regexp.MustCompile(`^[0-9a-f]{40}$`)

type repository string

func (repo repository) command(args ...string) *exec.Cmd {
	cmd := spawn.NoConsole(exec.Command("git", "--no-replace-objects", "--literal-pathspecs"))
	cmd.Dir = string(repo)
	cmd.Env = append(os.Environ(), "GIT_TERMINAL_PROMPT=0", "GCM_INTERACTIVE=never")
	cmd.Args = append(cmd.Args, args...)
	return cmd
}
func (repo repository) git(args ...string) (string, error) {
	data, err := repo.command(args...).Output()
	if err != nil {
		return "", fmt.Errorf("git %s failed: %w", args[0], err)
	}
	return strings.TrimSpace(string(data)), nil
}

// Only the origin symref can select the default branch. The local tracking
// ref, currently checked-out branch and candidate config cannot grant it.
func (repo repository) remote() (string, error) {
	lines, err := repo.git("ls-remote", "--symref", "origin", "HEAD", "refs/heads/main")
	if err != nil {
		return "", err
	}
	refs := map[string]string{}
	sym := ""
	for line := range strings.SplitSeq(lines, "\n") {
		value, key, _ := strings.Cut(strings.TrimSpace(line), "\t")
		if strings.HasPrefix(value, "ref: ") && key == "HEAD" {
			sym = value
			continue
		}
		refs[key] = value
	}
	sha := refs["HEAD"]
	if sym != "ref: refs/heads/main" || !objectID.MatchString(sha) || refs["refs/heads/main"] != sha {
		return "", errors.New("origin HEAD is not a verified main branch")
	}
	return sha, nil
}

func (repo repository) source(cfg config.Config, check bool) (string, []string, error) {
	sha, err := repo.remote()
	if err != nil {
		return "", nil, err
	}
	branch, _ := repo.git("symbolic-ref", "--short", "HEAD")
	head, err := repo.git("rev-parse", "HEAD")
	if err != nil {
		return "", nil, err
	}
	var diagnostics []string
	if branch != mainBranch {
		diagnostics = append(diagnostics, "HEAD "+branch+" != "+defaultRef)
	}
	if head != sha {
		diagnostics = append(diagnostics, "HEAD-STALE "+head+" != "+defaultRef+" "+sha)
	}
	declared, _ := cfg.Raw["default_branch"].(string)
	if declared != "" && declared != mainBranch && declared != defaultRef {
		diagnostics = append(diagnostics, "DEFAULT-CONFLICT config default_branch differs from origin main")
	}
	if !check && len(diagnostics) > 0 {
		return "", nil, errors.New(strings.Join(diagnostics, "\n"))
	}
	if _, err = repo.git("cat-file", "-e", sha+"^{commit}"); err != nil {
		return "", nil, fmt.Errorf("REMOTE-COMMIT-MISSING %s, fetch origin before checking", sha)
	}
	return sha, diagnostics, nil
}

func (repo repository) tree(sha string, prefixes ...string) (map[string]string, error) {
	args := append([]string{"ls-tree", "-rz", sha, "--"}, prefixes...)
	raw, err := repo.command(args...).Output()
	if err != nil {
		return nil, fmt.Errorf("cannot list merged tree: %w", err)
	}
	objects := map[string]string{}
	for entry := range strings.SplitSeq(string(raw), "\x00") {
		if entry == "" {
			continue
		}
		header, name, _ := strings.Cut(entry, "\t")
		fields := strings.Fields(header)
		if junk(name) {
			continue
		}
		if len(fields) != 3 || (fields[0] != "100644" && fields[0] != "100755") || fields[1] != "blob" || !objectID.MatchString(fields[2]) || !validName(name) {
			return nil, errors.New("non-file or unsafe source on the install surface")
		}
		objects[name] = fields[2]
	}
	return objects, nil
}

func (repo repository) tracked(prefixes []string) ([]string, error) {
	args := append([]string{"ls-files", "-z", "--"}, prefixes...)
	raw, err := repo.command(args...).Output()
	if err != nil {
		return nil, fmt.Errorf("cannot list tracked inventory: %w", err)
	}
	var tracked []string
	for path := range strings.SplitSeq(string(raw), "\x00") {
		if path != "" && !junk(path) {
			tracked = append(tracked, path)
		}
	}
	return tracked, nil
}

// One batch keeps sync cost independent of the number of Git processes
// Windows would otherwise have to launch. Object IDs are from the pinned tree.
func (repo repository) blobs(objects map[string]string) (map[string][]byte, error) {
	names := keys(objects)
	var queries strings.Builder
	for _, name := range names {
		queries.WriteString(objects[name] + "\n")
	}
	cmd := repo.command("cat-file", "--batch")
	cmd.Stdin = strings.NewReader(queries.String())
	raw, err := cmd.Output()
	if err != nil {
		return nil, fmt.Errorf("cannot read merged blobs: %w", err)
	}
	r := bufio.NewReader(bytes.NewReader(raw))
	result := map[string][]byte{}
	for _, name := range names {
		line, err := r.ReadString('\n')
		fields := strings.Fields(line)
		if err != nil || len(fields) != 3 || fields[0] != objects[name] || fields[1] != "blob" {
			return nil, errors.New("unexpected Git object")
		}
		size, err := strconv.Atoi(fields[2])
		if err != nil || size < 0 || size > len(raw) {
			return nil, errors.New("invalid Git object length")
		}
		data := make([]byte, size)
		if _, err = io.ReadFull(r, data); err != nil {
			return nil, err
		}
		end, err := r.ReadByte()
		if err != nil || end != '\n' {
			return nil, errors.New("incomplete Git object")
		}
		result[name] = data
	}
	return result, nil
}

func releaseBinary(cfg config.Config) ([]byte, error) {
	dir := filepath.Join(cfg.Root, "bin")
	path := filepath.Join(dir, version.Binary())
	if config.Redirected(dir) || config.Redirected(path) {
		return nil, errors.New("redirected build output")
	}
	return os.ReadFile(filepath.Clean(path))
}

func verifyRelease(cfg config.Config) error {
	exe, err := os.Executable()
	if err != nil {
		return err
	}
	path := filepath.Join(cfg.Root, "bin", version.Binary())
	if cfg.Installed || config.Canonical(exe) != config.Canonical(path) {
		return errors.New("install from the checkout's bin directory")
	}
	repo := repository(cfg.Root)
	// A rebuilt binary from a dirty main must never reach the live profile.
	status, err := repo.git("status", "--porcelain", "--untracked-files=all", "--ignored", "--", "src")
	if err != nil || status != "" {
		return errors.New("unmerged or unreadable Go source tree")
	}
	return version.Check(cfg.Root)
}
