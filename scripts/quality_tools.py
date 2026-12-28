"""Local scanner adapters. A tool error is not an empty finding set."""
import json
import os
import re
from pathlib import Path

from quality_exceptions import finding

HERE = Path(__file__).resolve().parent
DB_ERROR = re.compile(r'(?i)unreachable|connection (?:refused|reset)|timed? out|timeout|'
                      r'failed to (?:download|fetch|load|update|query)|could not (?:fetch|resolve)|'
                      r'database (?:unavailable|error)|network error|error querying|no such host')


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
    plans = [p for p in files if Path(p).name in ('tfplan.json', 'plan.json', 'terraform-plan.json')]
    if tool == 'semgrep':
        yield ['semgrep', 'scan', *semgrep_rules(run, pins['semgrep-rules']), '--metrics=off', '--json',
               '--disable-nosem', '--no-git-ignore', '--strict', '.'], root, ''
    elif tool == 'bandit':
        yield ['bandit', '-q', '-r', '-f', 'json', 'scripts' if (root / 'scripts').is_dir() else '.'], root, ''
    elif tool == 'pip-audit':
        manifests = [p for p in files if re.fullmatch(r'requirements.*\.txt', Path(p).name)]
        for path in manifests:
            yield ['pip-audit', '--strict', '-f', 'json', '--no-deps', '--disable-pip', '-r', path], root, path
        if not manifests:
            if 'pyproject.toml' in files:
                yield ['pip-audit', '--strict', '-f', 'json', '.'], root, 'pyproject.toml'
            else:
                yield ['pip-audit', '--strict', '-f', 'json', '-r', os.devnull], root, 'requirements.txt'
    elif tool == 'osv':
        yield ['osv-scanner', 'scan', 'source', '--format=json', '--no-ignore', '-r', '.'], root, ''
    elif tool in ('govulncheck', 'golangci'):
        for path in files:
            if Path(path).name == 'go.mod':
                argv = (['govulncheck', '-json', '-scan=module'] if tool == 'govulncheck' else
                        ['golangci-lint', 'run', '--config', str(root / '.golangci.yml'),
                         '--output.json.path=stdout', '--output.text.path=' + os.devnull, './...'])
                yield argv, (root / path).parent, path
    elif tool == 'tflint':
        for folder in sorted({(root / p).parent for p in files if p.endswith('.tf')}):
            yield ['tflint', '--format=json', '--config', str(root / '.tflint.hcl')], folder, ''
    elif tool == 'checkov':
        yield ['checkov', '-d', '.', '--output', 'json', '--skip-download'], root, ''
        for path in plans:
            yield ['checkov', '-f', path, '--framework', 'terraform_plan', '-o', 'json'], root, path
    elif tool == 'trivy':
        yield ['trivy', 'config', '--format', 'json', '--no-progress', '.'], root, ''
        yield ['trivy', 'fs', '--scanners', 'vuln', '--format', 'json', '--no-progress', '.'], root, ''
        for path in plans:
            yield ['trivy', 'config', '--format', 'json', '--no-progress', path], root, path


def scan(tool, root, files, run, pins, entries):
    results = []
    codes = []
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
        for rule, name, detail in rows:
            path = Path(name.replace('\\', '/'))
            base = root if tool == 'govulncheck' else cwd
            relative = (base / path).resolve().relative_to(root).as_posix()
            results.append(finding(tool, rule, relative, detail, entries))
    if not codes:
        raise RuntimeError('no scanner target')
    return max(codes), results
