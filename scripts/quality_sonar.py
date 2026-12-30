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
MAX_TREE_PAGES = 10


def conditions(q, coverage):
    rules = {'violations': ('GT', q['max_issues']),
             'duplicated_lines_density': ('GT', q['duplication_max'])}
    for quality in ('security', 'reliability', 'maintainability'):
        rules[f'software_quality_{quality}_rating'] = ('GT', 1)
    if coverage:
        rules['coverage'] = ('LT', q['coverage_min'])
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
    evaluated = {row['metricKey']: row for row in result['conditions']}
    if (result['status'] not in ('OK', 'ERROR') or result.get('ignoredConditions') is not False
            or len(result['conditions']) != len(rules) or evaluated.keys() != rules.keys()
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
        for lang in sorted(languages):
            for key in PROFILES.get(lang, ()):
                self.api('qualityprofiles/add_project', True, project=project, language=key, qualityProfile='Sonar way')
        if gate not in {g['name'] for g in self.api('qualitygates/list')['qualitygates']}:
            self.api('qualitygates/create', True, name=gate)
        self.reconcile(gate, rules)
        self.api('qualitygates/select', True, projectKey=project, gateName=gate)
        if self.api('qualitygates/get_by_project', project=project)['qualityGate']['name'] != gate:
            raise RuntimeError('Sonar project gate mismatch')

    def reconcile(self, gate, rules):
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

    def verify_latest(self, project, sha, analysis_id):
        """Measures are latest-only. Bind both ends of the read to the completed CE analysis."""
        rows = self.api('project_analyses/search', project=project, ps=1)['analyses']
        if (not analysis_id or len(rows) != 1 or rows[0].get('key') != analysis_id
                or rows[0].get('projectVersion') != sha or rows[0].get('revision', sha) != sha):
            raise RuntimeError('Sonar analysis changed or revision mismatch')

    def components(self, project):
        """Read all files and their imported coverage, rejecting partial or overlapping pages."""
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
            self.validate_page(project, base, rows, paging, page, total, len(found))
            for row in rows:
                if row['path'] in found:
                    raise RuntimeError('duplicate Sonar source')
                found[row['path']] = row
            if len(found) == total:
                return found
        raise RuntimeError('Sonar component tree exceeds the read limit')

    @staticmethod
    def validate_page(project, base, rows, paging, page, total, size):
        if (base.get('key') != project or not isinstance(rows, list) or paging.get('pageIndex') != page
                or paging.get('pageSize') != 100 or type(total) is not int or paging.get('total') != total
                or len(rows) != min(100, total - size)
                or any(not isinstance(row, dict) or row.get('qualifier') != 'FIL'
                       or not isinstance(row.get('path'), str) for row in rows)):
            raise RuntimeError('unreadable Sonar component tree')

    def result(self, task_id, project):
        for _ in range(150):
            task = self.api('ce/task', id=task_id)['task']
            if task['id'] != task_id or task['componentKey'] != project:
                raise RuntimeError('Sonar task identity changed')
            if task['status'] == 'SUCCESS':
                analysis = task['analysisId']
                return analysis, self.api('qualitygates/project_status', analysisId=analysis)['projectStatus']
            if task['status'] not in ('PENDING', 'IN_PROGRESS'):
                raise RuntimeError('Sonar compute task failed')
            time.sleep(2)
        raise RuntimeError('Sonar compute timeout')


def command(argv, cwd, *, token=None, check=True):
    return subprocess.run(argv, cwd=cwd, env=quality_env.build({'SONAR_TOKEN': token}), check=check,
                          stdin=subprocess.DEVNULL, capture_output=True, encoding='utf-8', timeout=1200)


def verify_yaml_index(output, expected):
    # Community Build indexes YAML but omits files without measures from its API.
    # Keep the scanner log private. A missing file or format change fails closed.
    suffix = "' indexed with language 'yaml'"
    indexed = {line.partition("DEBUG '")[2].removesuffix(suffix)
               for line in output.splitlines() if line.endswith(suffix)}
    if expected - indexed:
        raise RuntimeError('Sonar did not index every tracked YAML file')
    print(f'Sonar verified {len(expected)} YAML files in the scanner index')


def scan(server, token, root, sha, project, options, yaml_files=frozenset()):
    """Wait for the submitted task before using its analysis or starting another scan."""
    with tempfile.TemporaryDirectory() as tmp:
        report = Path(tmp, 'task.txt')
        args = ['-Dsonar.host.url=' + server.url, '-Dsonar.projectKey=' + project,
                '-Dsonar.scm.disabled=true', '-Dsonar.scm.revision=' + sha,
                '-Dsonar.projectVersion=' + sha, '-Dsonar.scanner.metadataFilePath=' + str(report), *options]
        if yaml_files:
            args.extend(['-Dsonar.yaml.activate=true', '-Dsonar.log.level=DEBUG'])
        proc = command(quality_env.sonar_command(args, root), root, token=token)
        if yaml_files:
            verify_yaml_index(proc.stdout, yaml_files)
        lines = report.read_text(encoding='utf-8').splitlines()
        metadata = {}
        for line in lines:
            key, value = line.split('=', 1)
            metadata[key] = value
    if metadata['projectKey'] != project or metadata['serverUrl'].rstrip('/') != server.url:
        raise RuntimeError('Sonar scanner identity changed')
    return server.result(metadata['ceTaskId'], project)


def source_language(path):
    name = Path(path)
    if path.endswith('_test.go') or (path.startswith('tests/') and path.endswith('.py')):
        return None
    return 'dockerfile' if name.name == 'Dockerfile' else EXTENSIONS.get(name.suffix.lower())


def line_counts(row):
    measures = row.get('measures', [])
    counts = {m['metric']: int(str(m['value'])) for m in measures
              if m['metric'] in ('lines_to_cover', 'uncovered_lines')}
    if not counts:
        return 0, 0  # empty modules may have no executable lines
    total, missed = counts.get('lines_to_cover', -1), counts.get('uncovered_lines', -1)
    if not 0 <= missed <= total:
        raise RuntimeError('invalid Sonar coverage')
    return total - missed, total


def analyzed_sources(found, languages, tracked, minimum, hits):
    """Require the actual files and their coverage. A large Python tree cannot mask absent Go hits."""
    totals = {lang: [0, 0] for lang in set(languages) - IAC}
    covered = set()
    for path in tracked:
        lang = source_language(path)
        if lang not in languages or lang not in PROFILES:
            continue
        row = found.get(path, {})
        if row.get('language') not in PROFILES[lang]:
            raise RuntimeError(f'Sonar did not analyze a tracked {lang} source')
        if lang in totals:
            hit, count = line_counts(row)
            totals[lang][0] += hit
            totals[lang][1] += count
            if hit:
                covered.add(path)
    _verify_totals(totals, hits, covered, minimum)


def _verify_totals(totals, hits, covered, minimum):
    if hits - covered:
        raise RuntimeError('Sonar coverage did not map to the reported files')
    for lang, (hit, count) in totals.items():
        if not count or hit * 100 < minimum * count:
            raise RuntimeError(f'missing or insufficient Sonar {lang} coverage')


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


def execute(server, token, root, sha, project, rules, options, languages, tracked, hits):
    yaml_files = {p for p in tracked if source_language(p) == 'yaml'}
    analysis, result = scan(server, token, root, sha, project, options, yaml_files)
    if report := os.environ.get('FACTORY_SONAR_REPORT'):
        write_report(server, project, sha, result, report)
    if not status_result(result, rules):
        for row in result.get('conditions', []):
            metric = row.get('metricKey')
            if metric in rules and row.get('status') == 'ERROR':
                print(f'Sonar rejected {metric}: {float(row["actualValue"]):g} '
                      f'{rules[metric][0]} {rules[metric][1]}', file=sys.stderr)
        return False
    server.verify_latest(project, sha, analysis)
    analyzed_sources(server.components(project), languages, set(tracked) - yaml_files,
                     rules.get('coverage', ('LT', 0))[1], hits)
    server.verify_latest(project, sha, analysis)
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


def coverage_canary(server, token, project, q, head):
    """Check that the server rejects an untested function and accepts full coverage."""
    rules = conditions(q, True)
    server.configure(project, rules, ['python'])
    with tempfile.TemporaryDirectory(prefix='factory-quality-canary-') as tmp:
        tree = Path(tmp)
        (tree / 'sample.py').write_text('def double(value):\n    return value * 2\n\n\n'
                                        'def triple(value):\n    return value * 3\n', encoding='utf-8')
        for covered in (False, True):
            exercise = 'import sample\nsample.double(4)\n'
            (tree / 'exercise.py').write_text(exercise + ('sample.triple(4)\n' if covered else ''), encoding='utf-8')
            command([sys.executable, '-m', 'coverage', 'run', 'exercise.py'], tree)
            command([sys.executable, '-m', 'coverage', 'xml', '--include=sample.py'], tree)
            analysis, result = scan(server, token, tree, head, project,
                                    ['-Dsonar.sources=sample.py', '-Dsonar.python.coverage.reportPaths=coverage.xml'])
            server.verify_latest(project, head, analysis)
            expected = set() if covered else {'coverage'}
            if not status_result(result, rules, expected_errors=expected):
                raise RuntimeError('overall coverage canary mismatch')
            value = next(row['actualValue'] for row in result['conditions'] if row['metricKey'] == 'coverage')
            print('Coverage canary:', result['status'], value)


def analyze(root, head, q, languages, *, smoke=False, coverage_paths=None,
            tracked=None, hits=frozenset()):
    token = os.environ.get(q['sonar_token_env'], '')
    server = Server(q['sonar_url'], token)
    server.wait()
    if not token:
        if not smoke:
            raise RuntimeError('missing Sonar token')
        token = server.bootstrap()
    if tracked is None:
        # Local builds also use a fresh, separate analysis checkout.
        tracked = set(snapshot_files(root))
        for profile in (coverage_paths or {}).get('go', []):
            hits = hits.union(quality_coverage.go_report(root, profile, tracked))
    options = coverage_options(coverage_paths or {})
    if not (root / 'sonar-project.properties').is_file():
        options.extend(['-Dsonar.sources=.', '-Dsonar.exclusions=tests/**/*.py,**/*_test.go'])
        if (root / 'tests').is_dir():
            options.extend(['-Dsonar.tests=tests', '-Dsonar.test.inclusions=tests/**/*.py,tests/**/*_test.go'])
    project = 'factory-' + head + '-' + secrets.token_hex(6)
    if smoke:
        coverage_canary(server, token, project + '-canary', q, head)
    rules = conditions(q, bool(set(languages) - IAC))
    server.configure(project, rules, languages)
    return execute(server, token, root, head, project, rules, options, languages, tracked, hits)


def snapshot_files(root):
    return command(['git', 'ls-files', '-z'], root).stdout.split('\0')[:-1]


def copy_report(folder, tree, relative):
    source = folder / relative
    if not source.is_file() or source.resolve() != source or ',' in relative:
        raise RuntimeError('missing or unsafe CI coverage report')
    with (tree / relative).open('xb') as target:
        target.write(source.read_bytes())


def ci_reports(root, tree, minimum, tracked, head):
    """Check all caller modules, including reports supplied by a caller's native build."""
    folder = Path(os.environ.get('FACTORY_COVERAGE_DIR', root)).resolve()
    if folder != root and (folder / 'revision').read_text(encoding='ascii') != head:
        raise RuntimeError('coverage revision mismatch')
    languages = detect_languages(tracked)
    paths, hits = {}, set()
    if 'python' in languages:
        python = quality_coverage.PYTHON_XML
        copy_report(folder, tree, python)
        if quality_coverage.python_report(tree / python, root) < minimum:
            raise RuntimeError('CI Python coverage below minimum')
        paths['python'] = [python]
        hits.update(quality_coverage.python_hits(tree / python, tracked))
    if 'go' in languages:
        paths['go'], go_hits = go_reports(folder, tree, minimum, tracked)
        hits.update(go_hits)
    imported = languages & {'javascript', 'kotlin'}
    if imported:
        native = Path(os.environ.get('FACTORY_NATIVE_REPORTS', root)).resolve()
        reports = quality_coverage.import_reports(native, tree, tracked, head)
        for lang in sorted(imported):
            value, paths[lang] = quality_coverage.measure(lang, tree, tracked, command, reports)
            if value < minimum:
                raise RuntimeError(f'CI {lang} coverage below minimum')
    return paths, hits


def go_reports(folder, tree, minimum, tracked):
    profiles, hits = [], set()
    for module in sorted(p for p in tracked if Path(p).name == 'go.mod'):
        go = Path(module).with_name('coverage.out').as_posix()
        copy_report(folder, tree, go)
        total = command(['go', 'tool', 'cover', '-func=coverage.out'], (tree / go).parent)
        if quality_coverage.go_total(total.stdout) < minimum:
            raise RuntimeError('CI Go coverage below minimum')
        hits.update(quality_coverage.go_report(tree, go, tracked))
        profiles.append(go)
    return profiles, hits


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
        cfg = factory_config.parse_config(Path(__file__).resolve().parents[1] / 'config.yaml')
        cfg['quality']['sonar_url'] = 'http://127.0.0.1:9000'
        q = policy(cfg)
        paths, hits = ci_reports(root, tree, q['coverage_min'], set(tracked), head)
        if not analyze(tree, head, q, sorted(detect_languages(tracked)), smoke=True,
                       coverage_paths=paths, tracked=tracked, hits=hits):
            raise RuntimeError('repository did not pass the overall gate')
    print('Sonar gate verified:', head)


if __name__ == '__main__':
    try:
        main()
    except (OSError, subprocess.SubprocessError, http.client.HTTPException, ValueError, KeyError) as error:
        sys.exit('Sonar evidence unavailable: ' + type(error).__name__)
