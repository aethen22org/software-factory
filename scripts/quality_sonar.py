#!/usr/bin/env python3
"""Provision and verify the Community Build gate; never infer success from scanner exit."""
import base64
import http.client
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import urlencode, urlsplit

import factory_config
import quality_coverage
import quality_env
from quality_gate import snapshot
from quality_policy import EXTENSIONS, IAC, detect_languages, policy

PROFILES = {'python': ('py',), 'javascript': ('js', 'ts'), 'go': ('go',), 'kotlin': ('kotlin',),
            'terraform': ('terraform',), 'dockerfile': ('docker',), 'yaml': ('yaml',)}
BASE_REFS = ('origin/main', 'main', 'refs/remotes/origin/main')
MAX_TREE_PAGES = 10


def conditions(q, coverage):
    rules = {'violations': ('GT', q['max_issues']), 'new_violations': ('GT', q['new_code_max_issues']),
             'duplicated_lines_density': ('GT', q['duplication_max'])}
    for quality in ('security', 'reliability', 'maintainability'):
        for prefix in ('', 'new_'):
            rules[f'{prefix}software_quality_{quality}_rating'] = ('GT', 1)
    if coverage:
        rules['coverage'] = ('LT', q['coverage_min'])
        rules['new_coverage'] = ('LT', q['new_code_coverage_min'])
    return rules


def _breached(key, row, rule):
    # Community Build can report OK for a condition without a measured value.
    # Check the gate used by this analysis, not just the pre-scan configuration.
    op, limit = rule
    try:
        value = float(row['actualValue'])
        threshold = float(row['errorThreshold'])
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise RuntimeError('missing or invalid Sonar measurement') from exc
    if row.get('comparator') != op or threshold != limit:
        raise RuntimeError('Sonar analysis used a different condition')
    if key.endswith('_rating'):
        valid = value.is_integer() and 1 <= value <= 5
    elif key.endswith('violations'):
        valid = value.is_integer() and value >= 0
    else:
        valid = 0 <= value <= 100  # coverage and duplication percentages
    if not valid or isinstance(row['actualValue'], bool) or isinstance(row['errorThreshold'], bool):
        raise RuntimeError('invalid Sonar measurement')
    return value > limit if op == 'GT' else value < limit


def status_result(result, rules, *, expected_errors=frozenset()):
    """Require exact agreement between policy, measurements and the server's verdict."""
    if result['status'] == 'ERROR' and not expected_errors:
        return False
    period = result.get('period') or {}
    evaluated = {row['metricKey']: row for row in result['conditions']}
    if (result['status'] not in ('OK', 'ERROR') or result.get('ignoredConditions') is not False
            or len(result['conditions']) != len(rules) or evaluated.keys() != rules.keys()
            or period.get('mode') != 'PREVIOUS_VERSION' or not period.get('date')
            or any(row['status'] not in ('OK', 'ERROR') for row in evaluated.values())):
        raise RuntimeError('incomplete Sonar evidence')
    measured = {key for key, row in evaluated.items() if _breached(key, row, rules[key])}
    reported = {key for key, row in evaluated.items() if row['status'] == 'ERROR'}
    return (result['status'] == ('ERROR' if expected_errors else 'OK')
            and reported == measured == expected_errors)


class Server:
    def __init__(self, url, token):
        self.url = url.rstrip('/')
        self.auth = 'Bearer ' + token if token else ''

    def api(self, route, post=False, **params):
        url = urlsplit(self.url)
        client = http.client.HTTPSConnection if url.scheme == 'https' else http.client.HTTPConnection
        conn = client(url.hostname, url.port, timeout=30)
        try:
            query = urlencode(params)
            path = url.path + '/api/' + route
            headers = {'Content-Type': 'application/x-www-form-urlencoded'}
            if self.auth:
                headers['Authorization'] = self.auth
            conn.request('POST' if post else 'GET', path if post else path + '?' + query,
                         body=query if post else None, headers=headers)
            response = conn.getresponse()
            if response.status not in (200, 201, 204):
                raise RuntimeError(f'Sonar API {route}: HTTP {response.status}')
            return json.loads(response.read() or b'{}')
        finally:
            conn.close()

    def wait(self):
        for _ in range(90):
            try:
                if self.api('system/status')['status'] == 'UP':
                    return
            except (OSError, RuntimeError, http.client.HTTPException):
                time.sleep(2)
                continue
            time.sleep(2)
        raise RuntimeError('SonarQube unavailable')

    def bootstrap(self):
        """One disposable localhost service only. No fallback credentials for existing servers."""
        password = os.environ.pop('SONAR_BOOTSTRAP_PASSWORD', '')
        if not password or os.environ.get('GITHUB_ACTIONS') != 'true' or self.url != 'http://127.0.0.1:9000':
            raise RuntimeError('Sonar credentials unavailable')
        new = secrets.token_urlsafe(32) + 'aA1!'
        self.auth = 'Basic ' + base64.b64encode(('admin:' + password).encode()).decode()
        self.api('users/change_password', True, login='admin', previousPassword=password, password=new)
        self.auth = 'Basic ' + base64.b64encode(('admin:' + new).encode()).decode()
        token = self.api('user_tokens/generate', True, name='factory-ci')['token']
        self.auth = 'Bearer ' + token
        return token

    def configure(self, project, rules, languages):
        """A new gate arrives with AI-code-assurance defaults; reconcile by condition id."""
        gate = 'Factory strict ' + ('coverage' if 'coverage' in rules else 'IaC')
        if not any(row['key'] == project for row in self.api('projects/search', projects=project)['components']):
            self.api('projects/create', True, project=project, name=project)
        self.api('new_code_periods/set', True, project=project, type='PREVIOUS_VERSION')
        self.api('settings/set', True, component=project, key='sonar.qualitygate.ignoreSmallChanges', value='false')
        for lang in sorted(languages):
            for key in PROFILES.get(lang, ()):
                self.api('qualityprofiles/add_project', True, project=project, language=key, qualityProfile='Sonar way')
        if gate not in {g['name'] for g in self.api('qualitygates/list')['qualitygates']}:
            self.api('qualitygates/create', True, name=gate)
        current = {}
        for row in self.api('qualitygates/show', name=gate)['conditions']:
            if (not isinstance(row, dict) or not isinstance(row.get('id'), str)
                    or not isinstance(row.get('metric'), str)):
                raise RuntimeError('unreadable Sonar gate condition')
            current[row['metric']] = row
        for metric, (op, threshold) in sorted(rules.items()):
            row = current.get(metric)
            if row is None:
                self.api('qualitygates/create_condition', True, gateName=gate, metric=metric,
                         op=op, error=threshold)
            elif row.get('op') != op or float(row.get('error')) != float(threshold):
                self.api('qualitygates/update_condition', True, id=row['id'], metric=metric,
                         op=op, error=threshold)
        for metric, row in sorted(current.items()):
            if metric not in rules:
                self.api('qualitygates/delete_condition', True, id=row['id'])
        actual = {c['metric']: (c['op'], float(c['error']))
                  for c in self.api('qualitygates/show', name=gate)['conditions']}
        if actual != rules:
            raise RuntimeError('Sonar gate condition mismatch')
        self.api('qualitygates/select', True, projectKey=project, gateName=gate)
        if self.api('qualitygates/get_by_project', project=project)['qualityGate']['name'] != gate:
            raise RuntimeError('Sonar project gate mismatch')

    def measured_lines(self, project, coverage, delta='code'):
        """Only a code delta must have coverable new lines; an IaC-only change has none.

        Community Build omits the new coverage measure when there are no new lines
        to cover (NewCoverageMeasuresStep), so demanding it would block a legitimate
        Terraform/YAML change while overall checks still apply.
        """
        keys = ['new_lines'] + (['new_lines_to_cover'] if coverage else [])
        component = self.api('measures/component', component=project, metricKeys=','.join(keys))['component']
        values = {row['metric']: int(row['period']['value']) for row in component['measures']}
        if component['key'] != project or values.get('new_lines', 0) <= 0:
            raise RuntimeError('missing measured new lines')
        coverable = values.get('new_lines_to_cover', 0)
        if coverage and (coverable != 0 if delta == 'iac' else coverable <= 0):
            raise RuntimeError('new lines to cover do not match the tracked changes')
        return values

    def verify_latest(self, project, sha, analysis_id):
        """The measures API exposes the latest analysis only. Check both ends of each read."""
        rows = self.api('project_analyses/search', project=project, ps=1)['analyses']
        if (len(rows) != 1 or rows[0].get('key') != analysis_id or rows[0].get('projectVersion') != sha
                or rows[0].get('revision', sha) != sha):
            raise RuntimeError('Sonar analysis changed or revision mismatch')

    def components(self, project):
        """Read all production files and the line coverage Sonar actually imported."""
        found = {}
        total = None
        for page in range(1, MAX_TREE_PAGES + 1):
            data = self.api('measures/component_tree', component=project, strategy='leaves',
                            qualifiers='FIL', metricKeys='ncloc,lines_to_cover,uncovered_lines', ps=100, p=page)
            rows = data.get('components')
            paging = data.get('paging') or {}
            base = data.get('baseComponent') or {}
            if page == 1:
                total = paging.get('total')
            if (base.get('key') != project or not isinstance(rows, list) or paging.get('pageIndex') != page
                    or paging.get('pageSize') != 100 or type(total) is not int or paging.get('total') != total
                    or len(rows) != min(100, total - len(found))
                    or any(not isinstance(row, dict) or row.get('qualifier') != 'FIL'
                           or not isinstance(row.get('path'), str) for row in rows)):
                raise RuntimeError('unreadable Sonar component tree')
            for row in rows:
                if row['path'] in found:
                    raise RuntimeError('duplicate Sonar source')
                found[row['path']] = row
            if len(found) == total:
                return found
        raise RuntimeError('Sonar component tree exceeds the read limit')

    def wait_task(self, task_id, project):
        for _ in range(150):
            task = self.api('ce/task', id=task_id)['task']
            if task['id'] != task_id or task['componentKey'] != project:
                raise RuntimeError('Sonar task identity changed')
            if task['status'] == 'SUCCESS':
                return task['analysisId']
            if task['status'] not in ('PENDING', 'IN_PROGRESS'):
                raise RuntimeError('Sonar compute task failed')
            time.sleep(2)
        raise RuntimeError('Sonar compute timeout')

    def result(self, task_id, project):
        analysis_id = self.wait_task(task_id, project)
        return analysis_id, self.api('qualitygates/project_status', analysisId=analysis_id)['projectStatus']


def command(argv, cwd, *, token=None, check=True):
    return subprocess.run(argv, cwd=cwd, env=quality_env.build({'SONAR_TOKEN': token}), check=check,
                          stdin=subprocess.DEVNULL, capture_output=True, encoding='utf-8', timeout=1200)


def scan(server, token, root, sha, project, options):
    """Run the scanner and return the compute task the later evidence reads must match."""
    with tempfile.TemporaryDirectory() as tmp:
        report = Path(tmp, 'task.txt')
        # Without blame, Community Build carries forward unchanged line dates from
        # the previous analysis and dates changed lines at analysis time. Actual
        # commit timestamps can predate both analyses of an already-pushed branch.
        args = ['-Dsonar.host.url=' + server.url, '-Dsonar.projectKey=' + project,
                '-Dsonar.scm.disabled=true', '-Dsonar.scm.revision=' + sha,
                '-Dsonar.projectVersion=' + sha, '-Dsonar.scanner.metadataFilePath=' + str(report), *options]
        command(quality_env.sonar_command(args, root), root, token=token)
        metadata = dict(line.split('=', 1) for line in report.read_text(encoding='utf-8').splitlines())
    if metadata['projectKey'] != project or metadata['serverUrl'].rstrip('/') != server.url:
        raise RuntimeError('Sonar scanner identity changed')
    return metadata['ceTaskId']


def reference(server, token, root, sha, project):
    """A first analysis establishes the new-code comparison period the gate needs."""
    with tempfile.TemporaryDirectory(prefix='factory-quality-base-') as tmp:
        tree = Path(tmp, 'src')
        command(['git', 'clone', '--quiet', '--no-checkout', '--no-hardlinks', '--', str(root), str(tree)], root)
        command(['git', 'checkout', '--quiet', '--detach', sha], tree)
        options = [] if (tree / 'sonar-project.properties').is_file() else ['-Dsonar.sources=.']
        server.wait_task(scan(server, token, tree, sha, project, options), project)


def source_language(path):
    name = Path(path)
    if path.endswith('_test.go') or (path.startswith('tests/') and path.endswith('.py')):
        return None
    return 'dockerfile' if name.name == 'Dockerfile' else EXTENSIONS.get(name.suffix.lower())


def analyzed_sources(found, languages, tracked, minimum):
    """Prove Sonar indexed each language's files, not only that the project passed.

    A missed small Go fixture is hidden by the aggregate Python result, and a report
    that maps to no analyzed files must never count as coverage evidence.
    """
    coverage = {lang: [0, 0] for lang in set(languages) - IAC}
    for path in tracked:
        lang = source_language(path)
        if lang not in languages or lang not in PROFILES:
            continue
        row = found.get(path, {})
        if row.get('language') not in PROFILES[lang]:
            raise RuntimeError(f'Sonar did not analyze a tracked {lang} source')
        if lang in coverage:
            metrics = {m['metric']: int(m['value']) for m in row['measures']
                       if m['metric'] in ('lines_to_cover', 'uncovered_lines')}
            if metrics:
                total, missed = metrics['lines_to_cover'], metrics['uncovered_lines']
                if not 0 <= missed <= total:
                    raise RuntimeError('invalid Sonar coverage')
                coverage[lang][0] += total - missed
                coverage[lang][1] += total
    for lang, (covered, total) in coverage.items():
        if total <= 0 or covered * 100 < minimum * total:
            raise RuntimeError(f'missing or insufficient Sonar {lang} coverage')


def delta_kind(repo, base, head):
    """Classify what the new-code period is expected to measure."""
    names = command(['git', 'diff', '--name-only', '--diff-filter=ACMRT', '-z', base, head], repo).stdout.split('\0')
    languages = {source_language(name) for name in names} - {None}
    return 'iac' if languages and languages <= IAC else 'code'


def write_report(server, project, sha, status, path):
    """Keep actionable locations after the disposable server is removed."""
    issues = []
    for page in range(1, MAX_TREE_PAGES + 1):
        data = server.api('issues/search', components=project, resolved='false', ps=500, p=page)
        for row in data['issues']:
            issues.append({'rule': row['rule'], 'path': row['component'].removeprefix(project + ':'),
                           'line': row.get('line'), 'impacts': row.get('impacts', [])})
        if len(issues) == data['paging']['total']:
            break
    else:
        raise RuntimeError('incomplete Sonar issue list')
    report = {'head': sha, 'status': status['status'], 'conditions': status['conditions'], 'issues': issues}
    Path(path).write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')


def execute(server, token, root, sha, project, rules, options, languages, tracked, delta):
    task_id = scan(server, token, root, sha, project, options)
    analysis_id, status = server.result(task_id, project)
    if report := os.environ.get('FACTORY_SONAR_REPORT'):
        write_report(server, project, sha, status, report)
    if not status_result(status, rules):
        for row in status.get('conditions', []):
            metric = row.get('metricKey')
            if metric in rules and row.get('status') == 'ERROR':
                print(f'Sonar rejected {metric}: {float(row["actualValue"]):g} '
                      f'{rules[metric][0]} {rules[metric][1]}', file=sys.stderr)
        return False
    server.verify_latest(project, sha, analysis_id)
    analyzed_sources(server.components(project), languages, tracked, rules.get('coverage', ('LT', 0))[1])
    server.measured_lines(project, 'coverage' in rules, delta)
    server.verify_latest(project, sha, analysis_id)
    return True


def coverage_options(paths):
    """Sonar must import the very reports the measurement read."""
    options = []
    if paths.get('python'):
        options.append('-Dsonar.python.coverage.reportPaths=' + ','.join(paths['python']))
    if paths.get('go'):
        options.append('-Dsonar.go.coverage.reportPaths=' + ','.join(paths['go']))
    if paths.get('javascript'):
        options.append('-Dsonar.javascript.lcov.reportPaths=' + ','.join(paths['javascript']))
    if paths.get('kotlin'):
        options.append('-Dsonar.coverage.jacoco.xmlReportPaths=' + ','.join(paths['kotlin']))
    return options


def base_commit(root):
    for ref in BASE_REFS:
        result = command(['git', 'merge-base', ref, 'HEAD'], root, check=False)
        if result.returncode == 0 and re.fullmatch('[a-f0-9]{40}', result.stdout.strip()):
            return result.stdout.strip()
    raise RuntimeError('no new-code comparison period')


def coverage_canary(server, token, project, q, base, head):
    """Use real coverage data: only the newly added function changes test coverage."""
    rules = conditions(q, True)
    server.configure(project, rules, ['python'])
    with tempfile.TemporaryDirectory(prefix='factory-quality-canary-') as tmp:
        tree = Path(tmp)
        source = tree / 'sample.py'
        source.write_text('def describe(values):\n    smallest = min(values)\n    largest = max(values)\n'
                          '    span = largest - smallest\n    count = len(values)\n    total = sum(values)\n'
                          '    mean = total / count\n    return mean, span\n', encoding='utf-8')
        options = ['-Dsonar.sources=sample.py']
        server.wait_task(scan(server, token, tree, base, project, options), project)
        with source.open('a', encoding='utf-8') as out:
            out.write('\n\ndef double(value):\n    return value * 2\n')
        for covered in (False, True):
            exercise = 'import sample\nsample.describe([1, 2, 3])\n'
            (tree / 'exercise.py').write_text(exercise + ('sample.double(4)\n' if covered else ''), encoding='utf-8')
            command([sys.executable, '-m', 'coverage', 'run', 'exercise.py'], tree)
            command([sys.executable, '-m', 'coverage', 'xml', '--include=sample.py'], tree)
            task_id = scan(server, token, tree, head, project,
                           options + ['-Dsonar.python.coverage.reportPaths=coverage.xml'])
            _, result = server.result(task_id, project)
            lines = server.measured_lines(project, True, 'code')
            expected = set() if covered else {'new_coverage'}
            if not status_result(result, rules, expected_errors=expected):
                raise RuntimeError('new-code coverage canary mismatch')
            new = next(row for row in result['conditions'] if row['metricKey'] == 'new_coverage')
            print('Coverage canary:', result['status'], lines, new['actualValue'])


def analyze(root, head, q, languages, *, smoke=False, coverage_paths=None, comparison_repo=None, tracked=None):
    token = os.environ.get(q['sonar_token_env'], '')
    server = Server(q['sonar_url'], token)
    server.wait()
    if not token:
        if not smoke:
            raise RuntimeError('missing Sonar token')
        token = server.bootstrap()
    options = coverage_options(coverage_paths or {})
    if not (root / 'sonar-project.properties').is_file():
        options.append('-Dsonar.sources=.')
    comparison = comparison_repo or root
    base = base_commit(comparison)
    if base == head:
        raise RuntimeError('no new-code comparison period')
    delta = delta_kind(comparison, base, head)
    # Isolate a rerun of the same head from the previous pair of analyses.
    project = 'factory-' + head + '-' + secrets.token_hex(6)
    if smoke:
        coverage_canary(server, token, project + '-canary', q, base, head)
    rules = conditions(q, bool(set(languages) - IAC))
    if delta == 'iac':
        # A tracked IaC-only edit adds no executable lines. Overall coverage remains mandatory.
        rules.pop('new_coverage', None)
    server.configure(project, rules, languages)
    reference(server, token, root, base, project)
    return execute(server, token, root, head, project, rules, options, languages,
                   tracked if tracked is not None else snapshot_files(root), delta)


def snapshot_files(root):
    return command(['git', 'ls-files', '-z'], root).stdout.split('\0')[:-1]


def ci_reports(root, tree, minimum):
    """The aggregate Sonar percentage cannot prove both fixture reports were produced."""
    python = 'coverage.xml'
    go = 'tests/fixtures/go_module/coverage.out'
    for relative in (python, go):
        source = root / relative
        if not source.is_file() or source.resolve() != source:
            raise RuntimeError('missing or unsafe CI coverage report')
        # Exclusive creation also rejects reports already tracked at the analyzed head.
        with (tree / relative).open('xb') as target:
            target.write(source.read_bytes())
    py_value = quality_coverage.python_report(tree / python, root)
    total = command(['go', 'tool', 'cover', '-func=coverage.out'], (tree / go).parent)
    if min(py_value, quality_coverage.go_total(total.stdout)) < minimum:
        raise RuntimeError('CI coverage below the per-language minimum')
    return {'python': [python], 'go': [go]}


def main():
    root = Path.cwd().resolve()
    head = command(['git', 'rev-parse', 'HEAD'], root).stdout.strip()
    if not re.fullmatch('[a-f0-9]{40}', head) or head != os.environ.get('FACTORY_EXPECTED_HEAD'):
        raise RuntimeError('CI checkout is not the event head')
    if command(['git', 'status', '--porcelain', '--untracked-files=no'], root).stdout:
        raise RuntimeError('CI tracked files changed during the build')
    # As in the local gate, never analyze the build directory with a credential.
    with tempfile.TemporaryDirectory(prefix='factory-quality-ci-') as tmp:
        tree = Path(tmp).resolve() / 'src'
        tracked = snapshot(root, head, tree)
        cfg = factory_config.parse_config(tree / 'config.yaml')
        cfg['quality']['sonar_url'] = 'http://127.0.0.1:9000'
        q = policy(cfg)
        paths = ci_reports(root, tree, q['coverage_min'])
        if not analyze(tree, head, q, sorted(detect_languages(tracked)), smoke=True,
                       coverage_paths=paths, comparison_repo=root, tracked=tracked):
            raise RuntimeError('control plane did not pass the custom gate')
    print('Sonar gate verified:', head)


if __name__ == '__main__':
    try:
        main()
    except (OSError, subprocess.SubprocessError, http.client.HTTPException, ValueError, KeyError) as error:
        sys.exit('Sonar evidence unavailable: ' + type(error).__name__)
