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
from quality_policy import IAC, policy

PROFILES = {'python': ('py',), 'javascript': ('js', 'ts'), 'go': ('go',), 'kotlin': ('kotlin',),
            'terraform': ('terraform',), 'dockerfile': ('docker',), 'yaml': ('kubernetes',)}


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
        gate = 'Factory strict ' + ('coverage' if 'coverage' in rules else 'IaC')
        if not any(row['key'] == project for row in self.api('projects/search', projects=project)['components']):
            self.api('projects/create', True, project=project, name=project)
        for lang in sorted(languages):
            for key in PROFILES.get(lang, ()):
                self.api('qualityprofiles/add_project', True, project=project, language=key, qualityProfile='Sonar way')
        if gate not in {g['name'] for g in self.api('qualitygates/list')['qualitygates']}:
            self.api('qualitygates/create', True, name=gate)
            for metric, (op, threshold) in rules.items():
                self.api('qualitygates/create_condition', True, gateName=gate, metric=metric, op=op, error=threshold)
        current = self.api('qualitygates/show', name=gate)['conditions']
        actual = {c['metric']: (c['op'], float(c['error'])) for c in current}
        if actual != rules or len(current) != len(rules):
            raise RuntimeError('Sonar gate condition mismatch')
        self.api('qualitygates/select', True, projectKey=project, gateName=gate)
        if self.api('qualitygates/get_by_project', project=project)['qualityGate']['name'] != gate:
            raise RuntimeError('Sonar project gate mismatch')

    def result(self, task_id, project):
        for _ in range(150):
            task = self.api('ce/task', id=task_id)['task']
            if task['id'] != task_id or task['componentKey'] != project:
                raise RuntimeError('Sonar task identity changed')
            if task['status'] == 'SUCCESS':
                return self.api('qualitygates/project_status', analysisId=task['analysisId'])['projectStatus']
            if task['status'] not in ('PENDING', 'IN_PROGRESS'):
                raise RuntimeError('Sonar compute task failed')
            time.sleep(2)
        raise RuntimeError('Sonar compute timeout')


def execute(server, token, root, head, project, rules, languages, options):
    server.configure(project, rules, languages)
    with tempfile.TemporaryDirectory() as tmp:
        report = Path(tmp, 'task.txt')
        args = ['sonar-scanner', '-Dsonar.host.url=' + server.url, '-Dsonar.projectKey=' + project,
                '-Dsonar.scm.revision=' + head, '-Dsonar.scanner.metadataFilePath=' + str(report), *options]
        subprocess.run(args, cwd=root, env=dict(os.environ, SONAR_TOKEN=token), check=True,
                       stdin=subprocess.DEVNULL, capture_output=True, timeout=1200)
        metadata = dict(line.split('=', 1) for line in report.read_text(encoding='utf-8').splitlines())
    if metadata['projectKey'] != project or metadata['serverUrl'].rstrip('/') != server.url:
        raise RuntimeError('Sonar scanner identity changed')
    result = server.result(metadata['ceTaskId'], project)
    if result['status'] == 'ERROR':
        return False
    evaluated = {row['metricKey'] for row in result['conditions'] if row['status'] == 'OK'}
    if (result['status'] != 'OK' or result.get('ignoredConditions')
            or not {key for key in rules if not key.startswith('new_')} <= evaluated):
        raise RuntimeError('incomplete Sonar evidence')
    return True


def analyze(root, head, q, languages, *, smoke=False):
    token = os.environ.get(q['sonar_token_env'], '')
    server = Server(q['sonar_url'], token)
    server.wait()
    if not token:
        if not smoke:
            raise RuntimeError('missing Sonar token')
        token = server.bootstrap()
    rules = conditions(q, bool(set(languages) - IAC))
    project = 'factory-' + head
    if smoke:
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, 'dirty.py').write_text('def example():\n    return 1\n    return 2\n', encoding='utf-8')
            if execute(server, token, tmp, head, project + '-canary', rules, ['python'], ['-Dsonar.sources=.']):
                raise RuntimeError('dirty Sonar canary passed')
            print('Dirty canary: rejected by quality gate')
    options = []
    if not (root / 'sonar-project.properties').is_file():
        options = ['-Dsonar.sources=.', '-Dsonar.python.coverage.reportPaths=coverage.xml',
                   '-Dsonar.go.coverage.reportPaths=**/coverage.out', '-Dsonar.terraform.provider.aws.version=5.100.0',
                   '-Dsonar.javascript.lcov.reportPaths=**/lcov.info',
                   '-Dsonar.coverage.jacoco.xmlReportPaths=**/jacoco*.xml,**/kover*.xml']
    return execute(server, token, root, head, project, rules, languages, options)


def main():
    root = Path.cwd()
    cfg = factory_config.parse_config(root / 'config.yaml')
    cfg['quality']['sonar_url'] = 'http://127.0.0.1:9000'
    head = subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip()
    if not re.fullmatch('[a-f0-9]{40}', head) or head != os.environ.get('FACTORY_EXPECTED_HEAD'):
        raise RuntimeError('CI checkout is not the event head')
    if not analyze(root, head, policy(cfg), ['python', 'go', 'terraform', 'yaml'], smoke=True):
        raise RuntimeError('control plane did not pass the custom gate')
    print('Sonar gate verified:', head)


if __name__ == '__main__':
    try:
        main()
    except (OSError, subprocess.SubprocessError, http.client.HTTPException, ValueError, KeyError) as error:
        sys.exit('Sonar evidence unavailable: ' + type(error).__name__)
