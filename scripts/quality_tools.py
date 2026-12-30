"""Local scanner adapters. A tool error is not an empty finding set."""
import json
import os
import re
import tomllib
from collections import Counter
from pathlib import Path

from quality_exceptions import finding
from quality_targets import (PLANS, check_pins, inspected, manifest_language, osv_evidence,
                             requirements_file, sca_languages)

HERE = Path(__file__).resolve().parent
DB_ERROR = re.compile(r'(?i)unreachable|connection (?:refused|reset)|timed? out|timeout|'
                      r'failed to (?:download|fetch|load|update|query)|could not (?:fetch|resolve)|'
                      r'database (?:unavailable|error)|network error|error querying|no such host')
# Repository-supplied suppression files are never trusted: waivers belong to the exception
# registry (tool, rule, path, hash, reason, expiry), not to a config the PR can edit.
SUPPRESSION = {'.semgrepignore', 'osv-scanner.toml', '.trivyignore', '.checkov.baseline',
               'checkov.baseline', 'semgrep_baseline.json', '.bandit', '.checkov.yml', '.checkov.yaml',
               'trivy.yaml', 'trivy.yml', '.trivyignore.yaml', '.trivyignore.yml'}
SKIP = re.compile(r'(?i)(?:#|//|/\*|<!--)\s*(?:trivy:ignore|tfsec:ignore|checkov:skip|'
                  r'bridgecrew:skip|tflint-ignore|nolint\b|#nosec\b)')
# Trusted, suppression-free policy files shipped with the factory (scripts/ is installed).
POLICY_FILES = {'osv': 'quality.osv.toml', 'trivy': 'quality.trivyignore'}
LINT_CONFIGS = {'golangci': 'quality.golangci.yml', 'tflint': 'quality.tflint.hcl'}
# Trusted OPA policies for defects the AWS plugin cannot prove (inline CIDR values and
# explicit bucket encryption). An analyzed tree never supplies its own policy.
OPA_POLICIES = HERE / 'policies'
STATIC = ('semgrep', 'bandit')
# Trivy 0.77.0's misconfig default excludes generic YAML (pkg/flag/misconf_flags.go),
# so the languages we gate must be named explicitly rather than left to defaults.
TRIVY_MISCONFIG_SCANNERS = ('azure-arm', 'cloudformation', 'dockerfile', 'helm', 'kubernetes',
                            'terraform', 'terraformplan-json', 'terraformplan-snapshot', 'ansible', 'yaml')


def policy_directory(path, names):
    """Never load extensions from an unexpected file or linked policy directory."""
    if (path.is_symlink() or {p.name for p in path.iterdir() if p.name != '__pycache__'} != names
            or any(not (path / n).is_file() or (path / n).is_symlink() for n in names)):
        raise RuntimeError(f'unexpected or missing policies in {path.name}')
    return str(path)


def lint_config(tool):
    """The factory's own lint config, never the analyzed tree's, in repo or runtime copies."""
    name = LINT_CONFIGS[tool]
    for base in (HERE, HERE.parent / 'runtime' / 'software-factory'):
        candidate = base / name
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(f'trusted {name} not provisioned')


def policy_file(tool):
    path = HERE / POLICY_FILES[tool]
    if not path.is_file():
        raise FileNotFoundError(f'trusted {POLICY_FILES[tool]} not provisioned')
    return path


def _rows(data, key, *, nullable=False):
    value = data[key]
    if nullable and value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(r, dict) for r in value):
        raise ValueError(f'invalid {key}')
    return value


def _static(tool, data):
    if data['errors']:
        raise ValueError('incomplete scan')
    for row in _rows(data, 'results'):
        if tool == 'bandit':
            span = row['line_range']
            if not isinstance(span, list) or not span or span[0] != row['line_number']:
                raise ValueError('invalid Bandit line range')
            yield row['test_id'], row['filename'], (span[0], span[-1], row['issue_text'])
        else:
            yield row['check_id'], row['path'], (row['start']['line'], row['end']['line'], row['extra']['message'])


def _static_anchor(path, span, sources):
    """Use the affected lines, not coordinates or Bandit's numbered context."""
    first, last, message = span
    if path not in sources:
        # Universal newlines keep identical checkouts stable across Windows and CI.
        sources[path] = path.read_text(encoding='utf-8-sig').removesuffix('\n').split('\n')
    lines = sources[path]
    if (type(first) is not int or type(last) is not int or not 1 <= first <= last <= len(lines)
            or not isinstance(message, str) or not message.strip()):
        raise ValueError('invalid static finding span or message')
    source = '\n'.join(lines[first - 1:last])
    if not source.strip():
        raise ValueError('empty static finding span')
    return message, source


def _audit(data, path):
    for dep in _rows(data, 'dependencies'):
        if dep.get('skip_reason'):
            raise ValueError('dependency not audited')
        for vuln in _rows(dep, 'vulns'):
            yield vuln['id'], path, (dep['name'], dep['version'])


def _osv(data):
    for source in _rows(data, 'results', nullable=True):
        for package in _rows(source, 'packages'):
            for vuln in _rows(package, 'vulnerabilities') if 'vulnerabilities' in package else []:
                yield vuln['id'], source['source']['path'], package['package']


def _govuln(text, manifest):
    decoder = json.JSONDecoder()
    text = text.strip()
    configured = False
    while text:
        event, end = decoder.raw_decode(text)
        text = text[end:].lstrip()
        if not isinstance(event, dict) or 'error' in event:
            raise RuntimeError('invalid govulncheck stream')
        if 'config' in event:
            configured = bool(event['config'].get('scanner_name'))
        if 'finding' in event:
            row = event['finding']
            yield row['osv'], manifest, row['trace']
    if not configured:
        raise RuntimeError('missing govulncheck run')


def _lint(tool, data):
    if tool == 'tflint':
        if data['errors']:
            raise ValueError('TFLint errors')
        for row in _rows(data, 'issues'):
            yield row['rule']['name'], row['range']['filename'], (row['range']['start'], row['message'])
    else:
        if data.get('Report', {}).get('Error'):
            raise ValueError('golangci-lint error')
        for row in _rows(data, 'Issues', nullable=True):
            rule = row['FromLinter']
            if rule == 'gosec' and (match := re.match(r'(G\d{3})\b', row['Text'])):
                rule += '/' + match[1]
            yield rule, row['Pos']['Filename'], (row['Pos']['Line'], row['Text'])


def _checkov(data):
    reports = data if isinstance(data, list) else [data]
    if not reports:
        raise ValueError('empty Checkov response')
    for report in reports:
        results = report['results']
        failed = _rows(results, 'failed_checks')
        if (results['parsing_errors'] or results['skipped_checks'] or report['summary']['failed'] != len(failed)
                or report['summary']['passed'] != len(_rows(results, 'passed_checks'))):
            raise ValueError('Checkov skipped or failed parsing resources')
        for row in failed:
            yield row['check_id'], row['file_path'], (row['resource'], row.get('file_line_range'))


def _trivy(data, filesystem=False):
    if not data.get('SchemaVersion') or not data.get('ArtifactName') or (not filesystem and not data.get('Results')):
        raise ValueError('incomplete Trivy response')
    for result in _rows(data, 'Results') if 'Results' in data else []:
        if result.get('ExperimentalModifiedFindings'):
            raise ValueError('Trivy suppressed findings')
        for key, code in [('Misconfigurations', 'ID'), ('Vulnerabilities', 'VulnerabilityID'), ('Secrets', 'RuleID')]:
            for row in _rows(result, key) if key in result else []:
                if key == 'Misconfigurations':
                    if not row.get('ID'):
                        raise ValueError('missing Trivy check identity')
                    if row['Status'] == 'PASS':
                        continue
                    if row['Status'] != 'FAIL':
                        raise ValueError('Trivy skipped a check')
                yield row[code], result['Target'], (row.get('CauseMetadata'), row.get('PkgName'),
                                                    row.get('InstalledVersion'), row.get('Message'))


def parse(tool, data, path, filesystem=False):
    if tool in STATIC:
        return _static(tool, data)
    if tool in ('golangci', 'tflint'):
        return _lint(tool, data)
    if tool == 'pip-audit':
        return _audit(data, path)
    if tool == 'trivy':
        return _trivy(data, filesystem)
    return {'osv': _osv, 'checkov': _checkov}[tool](data)


def semgrep_rules(run, pin):
    # Runtime scripts have no sibling repo state. Set FACTORY_SEMGREP_RULES to the
    # pinned clone produced by scripts/tool_setup.py --install (or CI's runner copy).
    env = os.environ.get('FACTORY_SEMGREP_RULES')
    rules = Path(env) if env else None
    if rules is None or not rules.is_dir():
        raise FileNotFoundError('pinned semgrep-rules not provisioned')
    rules = rules.resolve()
    if (run(['git', 'rev-parse', 'HEAD'], rules).stdout.strip() != pin
            or run(['git', 'status', '--porcelain'], rules).stdout.strip()):
        raise RuntimeError('missing or modified pinned semgrep-rules')
    configs = []
    for language in ('python', 'go', 'javascript', 'typescript', 'kotlin', 'bash', 'dockerfile', 'yaml'):
        folders = sorted((rules / language).rglob('security'))
        if not folders:
            raise RuntimeError('incomplete semgrep-rules')
        for folder in folders:
            configs.extend(['--config', str(folder)])
    return configs


def commands(tool, root, files, run, pins):
    """Yield argv, cwd, manifest for the entire tracked snapshot, including nested modules."""
    if any(Path(p).name.casefold() in SUPPRESSION or '.tflint.d' in Path(p.casefold()).parts for p in files):
        raise RuntimeError('untrusted suppression or policy file in the analyzed tree')
    plans = [p for p in files if Path(p).name.lower() in PLANS]
    yaml = any(Path(p).suffix.lower() in ('.yaml', '.yml') for p in files)
    if tool == 'semgrep':
        # Semgrep's built-in ignores include test directories even with --no-git-ignore.
        # The control plane's Go module lives there. Name such targets explicitly.
        fixtures = [p for p in files if {'test', 'tests'}.intersection(Path(p).parts)
                    and (p.endswith(('.go', '.sh', '.yml', '.yaml')) or Path(p).name == 'Dockerfile')]
        yield ['semgrep', 'scan', *semgrep_rules(run, pins['semgrep-rules']), '--metrics=off', '--json',
               '--config', str(HERE / 'quality.semgrep.yaml'), '--no-rewrite-rule-ids',
               '--disable-nosem', '--no-git-ignore', '--strict', '--timeout=30', '--', '.', *fixtures], root, ''
    elif tool == 'bandit':
        yield ['bandit', '-q', '--ignore-nosec', '-r', '-f', 'json',
               'scripts' if (root / 'scripts').is_dir() else '.'], root, ''
    elif tool == 'pip-audit':
        audit = ['pip-audit', '--strict', '-f', 'json']
        for path in files:
            if requirements_file(path):
                yield [*audit, '-r', path], root, path
            elif Path(path).name == 'pyproject.toml':
                # Tool-only TOML is not a project. A requirements file elsewhere
                # must not suppress the audit of a project in this directory.
                with (root / path).open('rb') as stream:
                    if 'project' not in tomllib.load(stream):
                        continue
                yield [*audit, '--', str(Path(path).parent)], root, path
    elif tool == 'osv':
        for path in files:
            if manifest_language(Path(path).name):
                inventory = ['--all-packages'] if requirements_file(path) else []
                yield ['osv-scanner', 'scan', 'source', '--format=json', '--no-ignore', '--all-vulns',
                       *inventory, '--config=' + str(policy_file('osv')), '-L', path], root, path
    elif tool in ('govulncheck', 'golangci'):
        for path in files:
            if Path(path).name == 'go.mod':
                argv = (['govulncheck', '-json', '-scan=module'] if tool == 'govulncheck' else
                        ['golangci-lint', 'run', '--config', str(lint_config('golangci')),
                         '--show-stats=false', '--output.json.path=stdout', '--output.text.path=' + os.devnull, './...'])
                yield argv, (root / path).parent, path
    elif tool == 'tflint':
        config = str(lint_config('tflint'))
        policy_directory(OPA_POLICIES, {'quality.rego'})
        for folder in sorted({(root / p).parent for p in files if p.endswith('.tf')}):
            yield ['tflint', '--format=json', '--config', config], folder, ''
    elif tool == 'checkov':
        extra = []
        if yaml:
            path = policy_directory(HERE / 'quality_checkov', {'__init__.py', 'privileged.py'})
            extra = ['--external-checks-dir', path]
        yield ['checkov', '-d', '.', '--output', 'json', '--skip-download', *extra], root, ''
        for path in plans:
            yield ['checkov', '-f', path, '--framework', 'terraform_plan', '-o', 'json'], root, path
    elif tool == 'trivy':
        ignore = str(policy_file('trivy'))
        config = ['trivy', 'config', '--format', 'json', '--include-non-failures', '--ignorefile', ignore]
        # A plan at the same module path can mask Trivy's source evidence.
        extra = [arg for path in plans for arg in ('--skip-files', path)]
        if yaml:
            extra.extend(['--misconfig-scanners', ','.join(TRIVY_MISCONFIG_SCANNERS),
                          '--config-check', str(HERE / 'quality.trivy.rego'), '--check-namespaces', 'factory'])
        yield [*config, *extra, '.'], root, ''
        # Fetch directly from the publisher. A stale mirror can emit a download
        # error even if Trivy later succeeds; never ignore real database errors.
        yield ['trivy', 'fs', '--scanners', 'vuln', '--db-repository', 'ghcr.io/aquasecurity/trivy-db:2',
               '--format', 'json', '--no-progress', '--show-suppressed',
               '--ignorefile', ignore, '.'], root, ''
        for path in plans:
            yield [*config, path], root, path


def scan(tool, root, files, run, pins, entries):
    results = []
    sources = {}
    codes = []
    langs = set()
    manifests = []
    tracked = set(files)
    if tool in ('checkov', 'trivy', 'tflint', 'golangci'):
        for name in files:
            path = root / name
            if (path.suffix.lower() in ('.tf', '.go', '.yaml', '.yml', '.sh') or path.name == 'Dockerfile'):
                if path.is_file() and SKIP.search(path.read_text(encoding='utf-8')):
                    raise RuntimeError('untrusted inline suppression')
    for argv, cwd, manifest in commands(tool, root, files, run, pins):
        proc = run(argv, cwd, check=False)
        code = proc.returncode
        codes.append(code)
        if DB_ERROR.search(proc.stderr) or (tool == 'govulncheck'
                                            and 'creating client: unrecognized vulndb format' in proc.stderr):
            raise RuntimeError('scanner database or network unavailable')
        valid = {'tflint': (0, 2), 'govulncheck': (0, 3), 'trivy': (0, 1),
                 'checkov': (0, 1, 2)}.get(tool, (0, 1))
        if code not in valid:
            raise RuntimeError(f'scanner exited {code}')
        filesystem = tool == 'trivy' and argv[1] == 'fs'
        if tool == 'govulncheck':
            data = {}
            rows = list(_govuln(proc.stdout, manifest))
        else:
            data = json.loads(proc.stdout)
            rows = list(parse(tool, data, manifest, filesystem))
        if code and not rows:
            raise RuntimeError(f'no verified findings for exit {code}')
        if tool in ('osv', 'pip-audit') and requirements_file(manifest):
            check_pins(tool, root, manifest, data)
        if tool == 'osv':
            osv_evidence(root, manifest, proc.stderr)
            manifests.append(manifest)
        elif not filesystem:
            langs.update(inspected(tool, root, tracked, data, manifest))
        for rule, name, detail in rows:
            path = Path(name.replace('\\', '/'))
            base = root if tool == 'govulncheck' else cwd
            if tool == 'checkov' and not path.is_relative_to(root):
                path = Path(path.as_posix().lstrip('/'))
            if tool == 'trivy' and manifest and path == Path('.'):
                path = Path(manifest)
            if tool in ('checkov', 'trivy') and manifest and path.as_posix() == Path(manifest).name:
                path = Path(manifest)
            relative = (base / path).resolve().relative_to(root).as_posix()
            if tool in STATIC:
                if relative not in tracked:
                    raise ValueError('untracked static finding')
                anchor = _static_anchor(root / relative, detail, sources)
                item = finding(tool, rule, relative, anchor, entries)
                item['line'] = detail[0]
            else:
                item = finding(tool, rule, relative, detail, entries)
            if tool == 'checkov':
                item['resource'] = detail[0]
            elif tool == 'tflint' and rule in ('opa_deny_public_ingress', 'opa_deny_unencrypted_bucket'):
                item['resource'] = detail[1].partition(':')[0]
            elif tool == 'trivy' and isinstance(detail[0], dict):
                item['resource'] = detail[0].get('Resource')
            results.append(item)
    if not codes:
        raise RuntimeError('no scanner target')
    if tool in STATIC:
        # Identical statements in the same file are ambiguous. A single waiver
        # must never hide a second call or choose one based on scanner order.
        counts = Counter(item['hash'] for item in results)
        for item in results:
            if counts[item['hash']] > 1:
                item['exception'] = None
    if tool == 'osv':
        langs = sca_languages(manifests, files)
    return max(codes), results, langs
