"""Local scanner adapters. A tool error is not an empty finding set."""
import json
import os
import re
from pathlib import Path

from quality_exceptions import finding
from quality_policy import EXTENSIONS, LANGUAGES

HERE = Path(__file__).resolve().parent
DB_ERROR = re.compile(r'(?i)unreachable|connection (?:refused|reset)|timed? out|timeout|'
                      r'failed to (?:download|fetch|load|update|query)|could not (?:fetch|resolve)|'
                      r'database (?:unavailable|error)|network error|error querying|no such host')
# Repository-supplied suppression files are never trusted: waivers belong to the exception
# registry (tool, rule, path, hash, reason, expiry), not to a config the PR can edit.
SUPPRESSION = {'.semgrepignore', 'osv-scanner.toml', '.trivyignore', '.checkov.baseline',
               'checkov.baseline', 'semgrep_baseline.json'}
# Trusted, suppression-free policy files shipped with the factory (scripts/ is installed).
POLICY_FILES = {'osv': 'quality.osv.toml', 'trivy': 'quality.trivyignore'}
LINT_CONFIGS = {'golangci': 'quality.golangci.yml', 'tflint': 'quality.tflint.hcl'}
# SCA evidence needs a real manifest for the language; an empty scan is not a clean result.
SCA_TOOLS = {'osv', 'pip-audit', 'govulncheck'}
IAC_FILES = {'terraform': ('.tf',), 'dockerfile': ('Dockerfile',), 'yaml': ('.yml', '.yaml'),
             'shell': ('.sh',)}
FRAMEWORKS = {'terraform': 'terraform', 'terraform_plan': 'terraform', 'dockerfile': 'dockerfile',
              'kubernetes': 'yaml', 'openshift': 'yaml', 'github_actions': 'yaml',
              'serverless': 'yaml', 'cloudformation': 'yaml', 'azurearm': 'yaml',
              'azure_resource_manager': 'yaml', 'ansible': 'yaml'}


def manifest_language(name):
    """Which ecosystem a scanned manifest belongs to."""
    lowered = name.lower()
    if lowered.startswith('requirements') and lowered.endswith('.txt'):
        return 'python'
    if lowered in ('pyproject.toml', 'pipfile.lock', 'poetry.lock', 'pdm.lock', 'uv.lock',
                   'pylock.toml'):
        return 'python'
    if lowered in ('package-lock.json', 'yarn.lock', 'pnpm-lock.yaml', 'bun.lock'):
        return 'javascript'
    if lowered in ('go.mod', 'go.sum'):
        return 'go'
    if lowered in ('gradle.lockfile', 'buildscript-gradle.lockfile', 'pom.xml',
                   'verification-metadata.xml'):
        return 'kotlin'
    if lowered in ('plan.json', 'tfplan.json', 'terraform-plan.json'):
        return 'terraform'
    return None


def file_languages(files):
    """Languages the tracked tree actually contains, by suffix and Dockerfile name."""
    found = set()
    for path in files:
        p = Path(path)
        lang = 'dockerfile' if p.name == 'Dockerfile' else EXTENSIONS.get(p.suffix.lower())
        if lang in LANGUAGES:
            found.add(lang)
    return found


def file_iac(files):
    return {lang for lang, suffixes in IAC_FILES.items()
            if any(Path(p).name == suffixes[0] or p.endswith(suffixes) for p in files)}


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
            yield row['test_id'], row['filename'], (row['line_number'], row['issue_text'], row['code'])
        else:
            yield row['check_id'], row['path'], (row['start']['line'], row['extra']['message'])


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
            yield row['FromLinter'], row['Pos']['Filename'], (row['Pos']['Line'], row['Text'])


def _checkov(data):
    reports = data if isinstance(data, list) else [data]
    if not reports:
        raise ValueError('empty Checkov response')
    for report in reports:
        results = report['results']
        failed = _rows(results, 'failed_checks')
        if (results.get('parsing_errors') or results.get('skipped_checks') or report['summary']['failed'] != len(failed)):
            raise ValueError('Checkov skipped or failed parsing resources')
        for row in failed:
            yield row['check_id'], row['file_path'].lstrip('/'), (row['resource'], row.get('file_line_range'))


def _trivy(data):
    if not data.get('SchemaVersion') or not data.get('ArtifactName'):
        raise ValueError('incomplete Trivy response')
    for result in _rows(data, 'Results', nullable=True) if 'Results' in data else []:
        for key, code in [('Misconfigurations', 'ID'), ('Vulnerabilities', 'VulnerabilityID'), ('Secrets', 'RuleID')]:
            for row in _rows(result, key) if key in result else []:
                yield row[code], result['Target'], (row.get('CauseMetadata'), row.get('PkgName'),
                                                    row.get('InstalledVersion'), row.get('Message'))


def parse(tool, text, path):
    if tool == 'govulncheck':
        return _govuln(text, path)
    data = json.loads(text)
    if tool in ('semgrep', 'bandit'):
        return _static(tool, data)
    if tool in ('golangci', 'tflint'):
        return _lint(tool, data)
    if tool == 'pip-audit':
        return _audit(data, path)
    return {'osv': _osv, 'checkov': _checkov, 'trivy': _trivy}[tool](data)


def covered(tool, payloads, manifests, files):
    """Languages this tool demonstrably inspected, from its own report plus its targets."""
    langs = set()
    if tool == 'osv':
        for payload in payloads:
            for source in _rows(payload, 'results', nullable=True):
                src = source.get('source')
                if isinstance(src, dict) and isinstance(src.get('path'), str):
                    lang = manifest_language(Path(src['path']).name)
                    if lang:
                        langs.add(lang)
    elif tool in ('pip-audit', 'govulncheck'):
        langs |= {lang for lang in (manifest_language(Path(m).name) for m in manifests) if lang}
    elif tool == 'golangci':
        if any(Path(m).name == 'go.mod' for m in manifests):
            langs.add('go')
    elif tool == 'tflint':
        if any(p.endswith('.tf') for p in files):
            langs.add('terraform')
    elif tool == 'bandit':
        if any(p.endswith('.py') for p in files):
            langs.add('python')
    elif tool == 'semgrep':
        langs |= file_languages(files)
    elif tool == 'checkov':
        for payload in payloads:
            for report in (payload if isinstance(payload, list) else [payload]):
                framework = str(report.get('framework') or '').lower()
                if framework in FRAMEWORKS:
                    langs.add(FRAMEWORKS[framework])
        langs |= file_iac(files)
    elif tool == 'trivy':
        langs |= file_iac(files)
        langs |= {lang for lang in (manifest_language(Path(m).name) for m in manifests) if lang}
    return langs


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
    if any(Path(p).name in SUPPRESSION for p in files):
        raise RuntimeError('untrusted suppression policy in the analyzed tree')
    plans = [p for p in files if manifest_language(Path(p).name) == 'terraform']
    if tool == 'semgrep':
        yield ['semgrep', 'scan', *semgrep_rules(run, pins['semgrep-rules']), '--metrics=off', '--json',
               '--disable-nosem', '--no-git-ignore', '--strict', '.'], root, ''
    elif tool == 'bandit':
        yield ['bandit', '-q', '--ignore-nosec', '-r', '-f', 'json',
               'scripts' if (root / 'scripts').is_dir() else '.'], root, ''
    elif tool == 'pip-audit':
        manifests = [p for p in files if re.fullmatch(r'requirements.*\.txt', Path(p).name)]
        for path in manifests:
            yield ['pip-audit', '--strict', '-f', 'json', '--no-deps', '--disable-pip', '-r', path], root, path
        if not manifests:
            if 'pyproject.toml' in files:
                yield ['pip-audit', '--strict', '-f', 'json', '.'], root, 'pyproject.toml'
            else:
                # Nothing to audit is not a clean dependency scan: no manifest means no coverage.
                yield ['pip-audit', '--strict', '-f', 'json', '-r', os.devnull], root, ''
    elif tool == 'osv':
        yield ['osv-scanner', 'scan', 'source', '--format=json', '--no-ignore',
               '--config=' + str(policy_file('osv')), '-r', '.'], root, ''
    elif tool in ('govulncheck', 'golangci'):
        for path in files:
            if Path(path).name == 'go.mod':
                argv = (['govulncheck', '-json', '-scan=module'] if tool == 'govulncheck' else
                        ['golangci-lint', 'run', '--config', str(lint_config('golangci')),
                         '--output.json.path=stdout', '--output.text.path=' + os.devnull, './...'])
                yield argv, (root / path).parent, path
    elif tool == 'tflint':
        config = str(lint_config('tflint'))
        for folder in sorted({(root / p).parent for p in files if p.endswith('.tf')}):
            yield ['tflint', '--format=json', '--config', config], folder, ''
    elif tool == 'checkov':
        yield ['checkov', '-d', '.', '--output', 'json', '--skip-download'], root, ''
        for path in plans:
            yield ['checkov', '-f', path, '--framework', 'terraform_plan', '-o', 'json'], root, path
    elif tool == 'trivy':
        ignore = str(policy_file('trivy'))
        yield ['trivy', 'config', '--format', 'json', '--ignorefile', ignore, '.'], root, ''
        yield ['trivy', 'fs', '--scanners', 'vuln', '--format', 'json', '--no-progress',
               '--ignorefile', ignore, '.'], root, ''
        for path in plans:
            yield ['trivy', 'config', '--format', 'json', '--ignorefile', ignore, path], root, path


def scan(tool, root, files, run, pins, entries):
    results = []
    codes = []
    payloads = []
    manifests = []
    for argv, cwd, manifest in commands(tool, root, files, run, pins):
        proc = run(argv, cwd, check=False)
        code = proc.returncode
        codes.append(code)
        if DB_ERROR.search(proc.stderr):
            raise RuntimeError('scanner database or network unavailable')
        valid = {'tflint': (0, 2), 'govulncheck': (0, 3), 'trivy': (0, 1),
                 'checkov': (0, 1, 2)}.get(tool, (0, 1))
        if code not in valid:
            raise RuntimeError(f'scanner exited {code}')
        rows = list(parse(tool, proc.stdout, manifest))
        if code and not rows:
            raise RuntimeError(f'no verified findings for exit {code}')
        payloads.append(json.loads(proc.stdout) if tool != 'govulncheck' else {})
        manifests.append(manifest)
        for rule, name, detail in rows:
            path = Path(name.replace('\\', '/'))
            base = root if tool == 'govulncheck' else cwd
            relative = (base / path).resolve().relative_to(root).as_posix()
            results.append(finding(tool, rule, relative, detail, entries))
    if not codes:
        raise RuntimeError('no scanner target')
    return max(codes), results, covered(tool, payloads, manifests, files)
