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
YAML = ('.yaml', '.yml')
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
        raise ValueError('untracked static finding')
    if sources[path] is None:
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


def _trivy_failed(row):
    if not row.get('ID'):
        raise ValueError('missing Trivy check identity')
    if row['Status'] not in ('PASS', 'FAIL'):
        raise ValueError('Trivy skipped a check')
    return row['Status'] == 'FAIL'


def _trivy_rows(result):
    for key, code in [('Misconfigurations', 'ID'), ('Vulnerabilities', 'VulnerabilityID'), ('Secrets', 'RuleID')]:
        if key not in result:
            continue
        for row in _rows(result, key):
            if key == 'Misconfigurations' and not _trivy_failed(row):
                continue
            yield row[code], result['Target'], (row.get('CauseMetadata'), row.get('PkgName'),
                                                row.get('InstalledVersion'), row.get('Message'))


def _trivy(data, filesystem=False):
    if not data.get('SchemaVersion') or not data.get('ArtifactName') or (not filesystem and not data.get('Results')):
        raise ValueError('incomplete Trivy response')
    for result in _rows(data, 'Results') if 'Results' in data else []:
        if result.get('ExperimentalModifiedFindings'):
            raise ValueError('Trivy suppressed findings')
        yield from _trivy_rows(result)


def parse(tool, data, path, filesystem=False):
    if tool in STATIC:
        return _static(tool, data)
    if tool in ('golangci', 'tflint'):
        return _lint(tool, data)
    if tool == 'pip-audit':
        return _audit(data, path)
    if tool == 'trivy':
        return _trivy(data, filesystem)
    if tool == 'osv':
        return _osv(data)
    raise ValueError('unknown scanner')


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


def _dependency_commands(tool, root, files):
    audit = ['pip-audit', '--strict', '-f', 'json']
    for path in files:
        if tool == 'osv':
            if manifest_language(Path(path).name):
                inventory = ['--all-packages'] if requirements_file(path) else []
                yield ['osv-scanner', 'scan', 'source', '--format=json', '--no-ignore', '--all-vulns',
                       *inventory, '--config=' + str(policy_file('osv')), '-L', path], root, path
        elif requirements_file(path):
            yield [*audit, '-r', path], root, path
        elif Path(path).name == 'pyproject.toml':
            # Only projects have dependencies. Other TOML files can hold tool settings.
            with (root / path).open('rb') as stream:
                project = 'project' in tomllib.load(stream)
            if project:
                yield [*audit, '--', str(Path(path).parent)], root, path


def _go_commands(tool, root, files):
    for path in files:
        if Path(path).name == 'go.mod':
            argv = (['govulncheck', '-json', '-scan=module'] if tool == 'govulncheck' else
                    ['golangci-lint', 'run', '--config', str(lint_config('golangci')),
                     '--show-stats=false', '--output.json.path=stdout', '--output.text.path=' + os.devnull, './...'])
            yield argv, (root / path).parent, path


def _trivy_commands(root, files):
    plans = [p for p in files if Path(p).name.lower() in PLANS]
    yaml = any(Path(p).suffix.lower() in YAML for p in files)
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


def commands(tool, root, files, run, pins):
    """Yield argv, cwd, manifest for the entire tracked snapshot, including nested modules."""
    if any(Path(p).name.casefold() in SUPPRESSION or '.tflint.d' in Path(p.casefold()).parts for p in files):
        raise RuntimeError('untrusted suppression or policy file in the analyzed tree')
    if tool == 'semgrep':
        # Semgrep's built-in ignores include test directories even with --no-git-ignore.
        # The control plane's Go module lives there. Name such targets explicitly.
        fixtures = [p for p in files if {'test', 'tests'}.intersection(Path(p).parts)
                    and (p.endswith(('.go', '.sh', *YAML)) or Path(p).name == 'Dockerfile')]
        # Native Semgrep falls back to the Python CLI unless --experimental is set.
        yield ['osemgrep', 'scan', '--experimental', *semgrep_rules(run, pins['semgrep-rules']),
               '--metrics=off', '--json',
               '--config', str(HERE / 'quality.semgrep.yaml'), '--no-rewrite-rule-ids',
               '--disable-nosem', '--no-git-ignore', '--strict', '--timeout=30', '--', '.', *fixtures], root, ''
    elif tool == 'bandit':
        yield ['bandit', '-q', '--ignore-nosec', '-r', '-f', 'json',
               'scripts' if (root / 'scripts').is_dir() else '.'], root, ''
    elif tool in ('pip-audit', 'osv'):
        yield from _dependency_commands(tool, root, files)
    elif tool in ('govulncheck', 'golangci'):
        yield from _go_commands(tool, root, files)
    elif tool == 'tflint':
        config = str(lint_config('tflint'))
        policy_directory(OPA_POLICIES, {'quality.rego'})
        for folder in sorted({(root / p).parent for p in files if p.endswith('.tf')}):
            yield ['tflint', '--format=json', '--config', config], folder, ''
    elif tool == 'trivy':
        yield from _trivy_commands(root, files)


def _reject_inline_suppressions(tool, root, files):
    if tool not in ('trivy', 'tflint', 'golangci'):
        return
    for name in files:
        path = root / name
        if path.suffix.lower() not in ('.tf', '.go', '.sh', *YAML) and path.name != 'Dockerfile':
            continue
        if path.is_file() and SKIP.search(path.read_text(encoding='utf-8')):
            raise RuntimeError('untrusted inline suppression')


def _scan_result(tool, proc, filesystem, root, manifest):
    code = proc.returncode
    if tool == 'semgrep' and 'timeout' in proc.stderr.lower():
        raise RuntimeError('Semgrep analysis timed out')
    if DB_ERROR.search(proc.stderr) or (tool == 'govulncheck'
                                        and 'creating client: unrecognized vulndb format' in proc.stderr):
        raise RuntimeError('scanner database or network unavailable')
    valid = {'tflint': (0, 2), 'govulncheck': (0, 3)}.get(tool, (0, 1))
    if code not in valid:
        raise RuntimeError(f'scanner exited {code}')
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
    return data, rows


def _annotate(item, tool, rule, detail):
    if tool == 'tflint' and rule in ('opa_deny_public_ingress', 'opa_deny_unencrypted_bucket'):
        item['resource'] = detail[1].partition(':')[0]
    elif tool == 'trivy' and isinstance(detail[0], dict):
        item['resource'] = detail[0].get('Resource')
    elif tool == 'pip-audit':
        item['package'], item['version'] = detail
    elif tool == 'osv':
        item.update(package=detail['name'], version=detail.get('version'))


def _findings(tool, rows, cwd, root, manifest, entries, sources):
    base = root if tool == 'govulncheck' else cwd
    for rule, name, detail in rows:
        path = Path(name.replace('\\', '/'))
        if tool == 'trivy' and manifest and path.as_posix() in ('.', Path(manifest).name):
            path = Path(manifest)
        relative = (base / path).resolve().relative_to(root).as_posix()
        if tool in STATIC:
            anchor = _static_anchor(root / relative, detail, sources)
            item = finding(tool, rule, relative, anchor, entries)
            item['line'] = detail[0]
        else:
            item = finding(tool, rule, relative, detail, entries)
        _annotate(item, tool, rule, detail)
        yield item


def scan(tool, root, files, run, pins, entries):
    results = []
    sources = dict.fromkeys(root / path for path in files) if tool in STATIC else {}
    codes = []
    langs = set()
    manifests = []
    tracked = set(files)
    _reject_inline_suppressions(tool, root, files)
    for argv, cwd, manifest in commands(tool, root, files, run, pins):
        proc = run(argv, cwd, check=False)
        codes.append(proc.returncode)
        filesystem = tool == 'trivy' and argv[1] == 'fs'
        data, rows = _scan_result(tool, proc, filesystem, root, manifest)
        if tool == 'osv':
            osv_evidence(root, manifest, proc.stderr)
            manifests.append(manifest)
        elif not filesystem:
            langs.update(inspected(tool, root, tracked, data, manifest))
        results.extend(_findings(tool, rows, cwd, root, manifest, entries, sources))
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
