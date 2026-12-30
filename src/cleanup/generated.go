package cleanup

import (
	"bufio"
	"debug/buildinfo"
	"os"
	"path/filepath"
	"regexp"
	"strings"

	"software-factory/version"
)

const coverageFile = "src/coverage.out"
const uncommitted keep = "uncommitted files"

var binaryFile = "bin/" + version.Binary()

// Only a factory issue worktree gets an output inventory. A clone or any
// other worktree still permits just its own untracked spec.
func checkStatus(root, status, spec string, outputs *checkout) error {
	for status != "" {
		line, rest, ok := strings.Cut(status, "\x00")
		if !ok {
			return errInvalidGit
		}
		status = rest
		if spec != "" && (line == "?? "+spec || line == "!! "+spec) {
			spec = ""
			continue
		}
		rel, ignored := strings.CutPrefix(line, "!! ")
		if !ignored || outputs == nil {
			return uncommitted
		}
		if err := outputs.generated(root, rel); err != nil {
			return err
		}
	}
	if spec != "" {
		return uncommitted
	}
	return nil
}

func (c *checkout) generated(root, rel string) error {
	var dest *stamp
	var valid func(*os.File) bool
	switch rel {
	case binaryFile:
		dest, valid = &c.binary, factoryBinary
	case coverageFile:
		dest, valid = &c.coverage, factoryCoverage
	default:
		return uncommitted
	}
	path := filepath.Join(root, rel)
	before, err := file(path)
	if err != nil || dest.id != "" {
		return errInvalidFile
	}
	f, err := os.OpenInRoot(root, rel)
	if err != nil {
		return err
	}
	defer f.Close()
	if !valid(f) {
		return keep("unverified factory output")
	}
	if after, err := file(path); err != nil || before != after {
		return errInvalidFile
	}
	*dest = before
	return nil
}

func factoryBinary(f *os.File) bool {
	info, err := buildinfo.Read(f)
	return err == nil && info.Path == "software-factory" && info.Main.Path == info.Path
}

var coverageBlock = regexp.MustCompile(`^software-factory/([a-zA-Z0-9_-]+/)*[a-zA-Z0-9_-]+\.go:[1-9]\d*\.[1-9]\d*,[1-9]\d*\.[1-9]\d* \d+ \d+$`)

func factoryCoverage(f *os.File) bool {
	s := bufio.NewScanner(f)
	if !s.Scan() || (s.Text() != "mode: set" && s.Text() != "mode: count" && s.Text() != "mode: atomic") {
		return false
	}
	seen := false
	for s.Scan() {
		if !coverageBlock.Match(s.Bytes()) {
			return false
		}
		seen = true
	}
	return seen && s.Err() == nil
}
