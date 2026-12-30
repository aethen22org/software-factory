package gate

import (
	"path"
	"slices"
	"strings"

	"software-factory/policy"
)

func (e *evidence) trivy(c command, data object) error {
	if num(data["SchemaVersion"]) < 1 || str(data["ArtifactName"]) == "" {
		return errScan
	}
	isFS := c.args[0] == "fs"
	if _, ok := data["Results"]; !ok && isFS {
		return nil
	}
	list, err := rows(data, "Results", false)
	if err != nil || len(list) == 0 && !isFS {
		return errScan
	}
	return e.trivyResults(c, list, isFS)
}
func (e *evidence) trivyResults(c command, list []object, isFS bool) error {
	planOK := c.manifest == ""
	for _, result := range list {
		if items, _ := result["ExperimentalModifiedFindings"].([]any); len(items) > 0 {
			return errScan
		}
		file := e.relative("", str(result["Target"]))
		if c.manifest != "" && (file == "." || file == path.Base(c.manifest)) {
			file = c.manifest
		}
		if err := e.trivyResult(result, file); err != nil {
			return err
		}
		if !isFS && e.trivySource(result, file, c.manifest) {
			planOK = true
		}
	}
	if !planOK {
		return errScan
	}
	return nil
}
func (e *evidence) trivySource(result object, file, plan string) bool {
	checks, _ := rows(result, "Misconfigurations", false)
	if len(checks) == 0 {
		return false
	}
	kind := strings.ToLower(str(result["Type"]))
	if plan != "" {
		return kind == "terraformplan" && file == plan
	}
	lang := policy.Language(file)
	if kind == "yaml" && !slices.ContainsFunc(checks, func(r object) bool { return r["ID"] == "FACTORY-YAML-001" }) {
		return false
	}
	if lang == "yaml" && slices.Contains([]string{"kubernetes", "helm", "cloudformation", "azure-arm", "ansible", "yaml"}, kind) || lang == kind {
		e.seen[file] = true
	} else if kind == "terraform" {
		for _, p := range e.files {
			if path.Dir(p) == file && policy.Language(p) == "terraform" {
				e.seen[p] = true
			}
		}
	}
	return false
}
func (e *evidence) trivyResult(result object, file string) error {
	for key, id := range map[string]string{"Misconfigurations": "ID", "Vulnerabilities": "VulnerabilityID", "Secrets": "RuleID"} {
		if _, ok := result[key]; !ok {
			continue
		}
		list, err := rows(result, key, false)
		if err != nil {
			return err
		}
		for _, r := range list {
			if str(r[id]) == "" {
				return errScan
			}
			if key == "Misconfigurations" {
				switch r["Status"] {
				case "PASS":
					continue
				case "FAIL":
				default:
					return errScan
				}
			}
			detail := []any{r["CauseMetadata"], r["PkgName"], r["InstalledVersion"], r["Message"]}
			extra := object{"resource": obj(r["CauseMetadata"])["Resource"], "package": r["PkgName"], "version": r["InstalledVersion"]}
			if err = e.add(str(r[id]), file, detail, extra); err != nil {
				return err
			}
		}
	}
	return nil
}
