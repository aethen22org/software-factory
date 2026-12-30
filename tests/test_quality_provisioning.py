"""Sonar gate contracts and operator-only provisioning, without network or real tools (#53)."""
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]


def load(name):
    path = ROOT / 'scripts' / (f'{name}.py' if '-' not in name else name)
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(path.parent))
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(path.parent))
    return module


sonar = load('quality_sonar')
setup = load('tool_setup')
config = load('factory_config')
policy_mod = load('quality_policy')
CFG = policy_mod.policy(config.parse_config(str(ROOT / 'config.yaml')))


class FakeResponse:
    def __init__(self, status, payload):
        self.status = status
        self.payload = payload

    def read(self):
        return json.dumps(self.payload).encode('utf-8')


class FakeServer:
    """Stateful stand-in for the Sonar REST surface; records every POST it receives."""

    def __init__(self, gates=None, conditions=None, gate_name=None, components=None):
        self.requests = []
        self.gates = list(gates or [])
        self.conditions = conditions or {}
        # A server that refuses new conditions is how a condition mismatch is observed.
        self.frozen = False
        self.gate_name = gate_name
        self.components = list(components or [])
        self.task = {'id': 'T1', 'componentKey': 'factory-head', 'status': 'SUCCESS', 'analysisId': 'A1'}
        self.status = {'projectStatus': {'status': 'OK', 'conditions': [], 'ignoredConditions': None}}

    def connection(self, host, port=None, timeout=None):
        return FakeConnection(self, host, port)


class FakeConnection:
    def __init__(self, state, host, port):
        self.state, self.host, self.port = state, host, port
        self.response = None

    def request(self, method, path, body=None, headers=None):
        route = path.split('/api/')[1].split('?')[0]
        self.state.requests.append((route, body or ''))
        if route == 'system/status':
            self.response = FakeResponse(200, {'status': 'UP'})
        elif route == 'users/change_password':
            self.response = FakeResponse(200, {})
        elif route == 'user_tokens/generate':
            self.response = FakeResponse(200, {'token': 'tok'})
        elif route == 'projects/search':
            self.response = FakeResponse(200, {'components': self.state.components})
        elif route == 'projects/create':
            self.state.components.append({'key': 'factory-head'})
            self.response = FakeResponse(200, {})
        elif route in ('qualityprofiles/add_project', 'new_code_periods/set', 'settings/set'):
            self.response = FakeResponse(200, {})
        elif route == 'qualitygates/list':
            self.response = FakeResponse(200, {'qualitygates': [{'name': g} for g in self.state.gates]})
        elif route == 'qualitygates/create':
            self.state.gates.append(params(body)['name'])
            self.state.conditions.update(new_violations=('GT', 0), new_coverage=('LT', 80),
                                         new_duplicated_lines_density=('GT', 3),
                                         new_security_hotspots_reviewed=('LT', 100))
            self.response = FakeResponse(200, {'qualityGate': {'name': self.state.gates[-1]}})
        elif route == 'qualitygates/create_condition':
            row = params(body)
            if row['metric'] in self.state.conditions:
                raise AssertionError('duplicate metric')
            if not self.state.frozen:
                self.state.conditions[row['metric']] = (row['op'], float(row['error']))
            self.response = FakeResponse(200, {})
        elif route == 'qualitygates/update_condition':
            row = params(body)
            if row['id'] != 'cond-' + row['metric'] or row['metric'] not in self.state.conditions:
                raise AssertionError('invalid update id')
            if not self.state.frozen:
                self.state.conditions[row['metric']] = (row['op'], float(row['error']))
            self.response = FakeResponse(200, {})
        elif route == 'qualitygates/delete_condition':
            row = params(body)
            metric, = [name for name in self.state.conditions if 'cond-' + name == row['id']]
            if not self.state.frozen:
                del self.state.conditions[metric]
            self.response = FakeResponse(200, {})
        elif route == 'qualitygates/show':
            # Community Build identifies conditions by UUID; update/delete need it.
            self.response = FakeResponse(200, {'conditions': [
                {'id': 'cond-' + metric, 'metric': metric, 'op': op, 'error': err}
                for metric, (op, err) in sorted(self.state.conditions.items())]})
        elif route == 'qualitygates/select':
            self.state.gate_name = self.state.gates[-1]
            self.response = FakeResponse(200, {})
        elif route == 'qualitygates/get_by_project':
            self.response = FakeResponse(200, {'qualityGate': {'name': self.state.gate_name}})
        elif route == 'ce/task':
            self.response = FakeResponse(200, {'task': self.state.task})
        elif route == 'qualitygates/project_status':
            self.response = FakeResponse(200, self.state.status)
        else:
            self.response = FakeResponse(404, {'errors': [{'msg': 'unsupported route'}]})

    def getresponse(self):
        return self.response

    def close(self):
        pass


def params(body):
    return {key: value[0] for key, value in parse_qs(body, keep_blank_values=True).items()}


def measured_conditions(rules, **values):
    # Community Build returns the comparator, threshold and actual value per metric.
    return [{'metricKey': key, 'status': 'OK', 'comparator': op, 'errorThreshold': str(limit),
             'actualValue': str(values.get(key, limit))} for key, (op, limit) in rules.items()]


def component(language, lines=10, missed=1):
    return {'language': language, 'measures': [{'metric': 'lines_to_cover', 'value': str(lines)},
                                              {'metric': 'uncovered_lines', 'value': str(missed)}]}


class SonarGateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory(prefix='factory-sonar53-'))
        self.bin = Path(self.tmp, 'trusted bin')
        self.bin.mkdir()
        self.launcher = self.bin / 'sonar-scanner.bat'
        self.launcher.write_text('@echo SonarScanner CLI ' + CFG['tool_versions']['sonar-scanner'] + '\n')
        self.enterContext(mock.patch.dict(os.environ, {'PATH': str(self.bin) + os.pathsep + os.environ['PATH']}))

    def server(self, state):
        """Server plus the transport patch: callers must use it inside `with patch:`."""
        return mock.patch.object(sonar.http.client, 'HTTPConnection', state.connection)

    def test_conditions_name_every_metric(self):
        rules = sonar.conditions(CFG, True)
        self.assertEqual(rules['violations'], ('GT', 0))
        self.assertEqual(rules['new_violations'], ('GT', 0))
        self.assertEqual(rules['duplicated_lines_density'], ('GT', 3))
        self.assertEqual(rules['coverage'], ('LT', CFG['coverage_min']))
        self.assertEqual(rules['new_coverage'], ('LT', CFG['new_code_coverage_min']))
        for quality in ('security', 'reliability', 'maintainability'):
            self.assertEqual(rules[f'software_quality_{quality}_rating'], ('GT', 1))
            self.assertEqual(rules[f'new_software_quality_{quality}_rating'], ('GT', 1))
        iac = sonar.conditions(CFG, False)
        self.assertNotIn('coverage', iac)
        self.assertEqual(set(iac) - {'coverage', 'new_coverage'}, set(rules) - {'coverage', 'new_coverage'})

    def test_wait_and_unavailable(self):
        with mock.patch.object(sonar.http.client, 'HTTPConnection', FakeServer().connection), \
                mock.patch.object(sonar.time, 'sleep'):
            sonar.Server('http://127.0.0.1:9000', '').wait()

        def down(host, port=None, timeout=None):
            return mock.Mock(**{'getresponse.return_value': FakeResponse(503, {}), 'close': lambda: None})

        with mock.patch.object(sonar.http.client, 'HTTPConnection', down), \
                mock.patch.object(sonar.time, 'sleep'):
            with self.assertRaisesRegex(RuntimeError, 'unavailable'):
                sonar.Server('http://127.0.0.1:9000', '').wait()

    def test_bootstrap_only_for_ci_localhost(self):
        with mock.patch.object(sonar.http.client, 'HTTPConnection', FakeServer().connection):
            with self.assertRaisesRegex(RuntimeError, 'credentials unavailable'):
                sonar.Server('http://127.0.0.1:9000', '').bootstrap()
            with mock.patch.dict(__import__('os').environ, {'SONAR_BOOTSTRAP_PASSWORD': 'old',
                                                            'GITHUB_ACTIONS': 'false'}):
                with self.assertRaisesRegex(RuntimeError, 'credentials unavailable'):
                    sonar.Server('http://127.0.0.1:9000', '').bootstrap()
            with mock.patch.dict(__import__('os').environ, {'SONAR_BOOTSTRAP_PASSWORD': 'old',
                                                            'GITHUB_ACTIONS': 'true'}):
                with self.assertRaisesRegex(RuntimeError, 'credentials unavailable'):
                    sonar.Server('https://sonar.example.test', '').bootstrap()

    def test_ci_bootstrap_and_gate_configuration(self):
        state = FakeServer(components=[{'key': 'factory-head'}])
        with mock.patch.dict(__import__('os').environ, {'SONAR_BOOTSTRAP_PASSWORD': 'old',
                                                        'GITHUB_ACTIONS': 'true'}):
            with self.server(state):
                server = sonar.Server('http://127.0.0.1:9000', '')
                self.assertEqual(server.bootstrap(), 'tok')
                rules = sonar.conditions(CFG, True)
                server.configure('factory-head', rules, ['python', 'go', 'terraform'])
                self.assertEqual(state.gate_name, 'Factory strict coverage')
                self.assertEqual(state.conditions, rules)
                self.assertIn('qualitygates/select', [route for route, _ in state.requests])
                mismatch = FakeServer(components=[{'key': 'factory-head'}])
                mismatch.conditions = {'violations': ('GT', 5)}
                mismatch.frozen = True
                with self.server(mismatch):
                    with self.assertRaisesRegex(RuntimeError, 'condition mismatch'):
                        sonar.Server('http://127.0.0.1:9000', 'tok').configure(
                            'factory-head', sonar.conditions(CFG, True), ['python'])

    def test_seeded_gates_reconcile_by_id_then_require_no_more_condition_writes(self):
        for coverage in (True, False):
            state = FakeServer()
            server = sonar.Server('http://127.0.0.1:9000', 'tok')
            rules = sonar.conditions(dict(CFG, new_code_coverage_min=90), coverage)
            with self.subTest(coverage=coverage), self.server(state):
                for first in (True, False):
                    state.requests.clear()
                    server.configure('factory-head', rules, ['terraform'])
                    self.assertEqual(state.conditions, rules)
                    posts = [(route, params(body)) for route, body in state.requests if body]
                    self.assertIn(('new_code_periods/set', {'project': 'factory-head', 'type': 'PREVIOUS_VERSION'}), posts)
                    self.assertIn(('settings/set', {'component': 'factory-head', 'value': 'false',
                                                    'key': 'sonar.qualitygate.ignoreSmallChanges'}), posts)
                    edits = [(route, row) for route, row in posts if route.endswith('_condition')]
                    if not first:
                        self.assertEqual(edits, [])
                        continue
                    deleted = {row['id'] for route, row in edits if route.endswith('delete_condition')}
                    self.assertEqual(deleted, {'cond-new_duplicated_lines_density', 'cond-new_security_hotspots_reviewed'}
                                     | (set() if coverage else {'cond-new_coverage'}))
                    updated = [row['id'] for route, row in edits if route.endswith('update_condition')]
                    self.assertEqual(updated, ['cond-new_coverage'] if coverage else [])

    def test_result_identity_and_failure(self):
        state = FakeServer()
        with self.server(state), mock.patch.object(sonar.time, 'sleep'):
            server = sonar.Server('http://127.0.0.1:9000', '')
            self.assertEqual(server.result('T1', 'factory-head'), ('A1', state.status['projectStatus']))
            state.task = {'id': 'other', 'componentKey': 'factory-head', 'status': 'SUCCESS', 'analysisId': 'A1'}
            with self.assertRaisesRegex(RuntimeError, 'identity changed'):
                server.result('T1', 'factory-head')
            state.task = {'id': 'T1', 'componentKey': 'factory-head', 'status': 'FAILED'}
            with self.assertRaisesRegex(RuntimeError, 'compute task failed'):
                server.result('T1', 'factory-head')

    def test_execute_requires_complete_evidence(self):
        state = FakeServer()
        server = sonar.Server('http://127.0.0.1:9000', '')
        rules = sonar.conditions(CFG, True)
        evaluated = [{'metricKey': key, 'status': 'OK'} for key in rules if not key.startswith('new_')]

        with mock.patch.object(server, 'measured_lines') as measured, mock.patch.object(server, 'result'), \
                mock.patch.object(server, 'verify_latest') as latest, \
                mock.patch.object(server, 'components', return_value={'app.py': component('py')}):
            server.result.side_effect = lambda *args: ('A1', server.result.return_value)
            # Scanner stub writes the metadata file the caller asked for.
            def scanner(argv, **kwargs):
                target = Path([a for a in argv if a.startswith('-Dsonar.scanner.metadataFilePath=')][0].split('=', 1)[1])
                target.write_text('projectKey=factory-head\nserverUrl=http://127.0.0.1:9000\nceTaskId=T1\n',
                                  encoding='utf-8')
                return mock.Mock(returncode=0)
            with mock.patch.object(sonar.subprocess, 'run', scanner):
                def execute():
                    return sonar.execute(server, 'tok', Path(self.tmp), 'head', 'factory-head', rules,
                                         ['-Dsonar.sources=.'], ['python'], ['app.py'], 'code', {'app.py'})

                server.result.return_value = {'status': 'ERROR'}
                self.assertFalse(execute())
                server.result.return_value = {'status': 'OK', 'conditions': [], 'ignoredConditions': None}
                with self.assertRaisesRegex(RuntimeError, 'incomplete Sonar evidence'):
                    execute()
                server.result.return_value = {'status': 'OK', 'conditions': evaluated,
                                              'ignoredConditions': ['new_coverage']}
                with self.assertRaisesRegex(RuntimeError, 'incomplete Sonar evidence'):
                    execute()
                server.result.return_value = {'status': 'OK', 'conditions': evaluated,
                                              'ignoredConditions': None}
                with self.assertRaisesRegex(RuntimeError, 'incomplete Sonar evidence'):
                    # A green overall verdict must not hide conditions nobody evaluated (#53 F5).
                    execute()
                complete = measured_conditions(rules, coverage=96, new_coverage=96)
                server.result.return_value = {'status': 'OK', 'conditions': complete,
                                              'ignoredConditions': False}
                with self.assertRaisesRegex(RuntimeError, 'incomplete Sonar evidence'):
                    execute()
                server.result.return_value['period'] = {'mode': 'PREVIOUS_VERSION', 'date': '2026-01-01T00:00:00Z'}
                self.assertTrue(execute())
                measured.assert_called_once_with('factory-head', True, 'code')
                self.assertEqual(latest.call_args_list, [mock.call('factory-head', 'head', 'A1')] * 2)
                rows = {r['metricKey']: r for r in complete}
                rows['new_coverage']['actualValue'] = '40'
                self.assertFalse(execute())
                rows['new_coverage']['actualValue'] = '96'
                rows['new_violations']['status'] = 'ERROR'
                self.assertFalse(execute())

    def test_green_status_cannot_override_any_measured_limit(self):
        for coverage in (True, False):
            rules = sonar.conditions(CFG, coverage)
            result = {'status': 'OK', 'ignoredConditions': False, 'conditions': measured_conditions(rules),
                      'period': {'mode': 'PREVIOUS_VERSION', 'date': '2026-01-01T00:00:00Z'}}
            self.assertTrue(sonar.status_result(result, rules))
            for key, (op, limit) in rules.items():
                with self.subTest(coverage=coverage, metric=key):
                    outside = limit + (1 if op == 'GT' else -1)
                    result['conditions'] = measured_conditions(rules, **{key: outside})
                    self.assertFalse(sonar.status_result(result, rules))

    def test_unmeasured_duplicate_or_changed_sonar_conditions_block(self):
        rules = sonar.conditions(CFG, True)
        result = {'status': 'OK', 'ignoredConditions': False,
                  'period': {'mode': 'PREVIOUS_VERSION', 'date': '2026-01-01T00:00:00Z'}}
        for key, field, value in [('violations', 'actualValue', None), ('new_violations', 'actualValue', 'NaN'),
                                  ('software_quality_security_rating', 'actualValue', '0'),
                                  ('duplicated_lines_density', 'actualValue', '-1'),
                                  ('new_coverage', 'errorThreshold', '50'), ('coverage', 'comparator', 'GT')]:
            rows = measured_conditions(rules)
            target = next(r for r in rows if r['metricKey'] == key)
            if value is None:
                target.pop(field)
            else:
                target[field] = value
            with self.subTest(metric=key, field=field), self.assertRaises(RuntimeError):
                sonar.status_result(dict(result, conditions=rows), rules)
        rows = measured_conditions(rules)
        with self.assertRaises(RuntimeError):
            sonar.status_result(dict(result, conditions=[rows[0], *rows]), rules)

    def test_dirty_canary_requires_only_the_measured_new_coverage_failure(self):
        rules = sonar.conditions(CFG, True)
        rows = measured_conditions(rules, coverage=92, new_coverage=50)
        by_key = {row['metricKey']: row for row in rows}
        by_key['new_coverage']['status'] = 'ERROR'
        result = {'status': 'ERROR', 'ignoredConditions': False, 'conditions': rows,
                  'period': {'mode': 'PREVIOUS_VERSION', 'date': '2026-01-01T00:00:00Z'}}
        self.assertFalse(sonar.status_result(result, rules))
        self.assertTrue(sonar.status_result(result, rules, expected_errors={'new_coverage'}))
        by_key['new_coverage']['actualValue'] = '95'
        self.assertFalse(sonar.status_result(result, rules, expected_errors={'new_coverage'}))
        by_key['new_coverage']['actualValue'] = '50'
        by_key['violations'].update(status='ERROR', actualValue='1')
        self.assertFalse(sonar.status_result(result, rules, expected_errors={'new_coverage'}))

    def test_real_period_counts_are_required_for_the_same_project(self):
        server = sonar.Server('http://127.0.0.1:9000', 'tok')
        measures = [{'metric': 'new_lines', 'period': {'value': '4'}}]
        component = {'key': 'sample', 'measures': measures}
        with mock.patch.object(server, 'api', return_value={'component': component}):
            self.assertEqual(server.measured_lines('sample', False), {'new_lines': 4})
            with self.assertRaises(RuntimeError):
                server.measured_lines('sample', True)
            with self.assertRaises(RuntimeError):
                server.measured_lines('sample', True, 'iac')
            measures.append({'metric': 'new_lines_to_cover', 'period': {'value': '2'}})
            self.assertEqual(server.measured_lines('sample', True)['new_lines_to_cover'], 2)
            with self.assertRaises(RuntimeError):
                server.measured_lines('sample', True, 'iac')
            measures[1]['period']['value'] = '0'
            self.assertEqual(server.measured_lines('sample', True, 'iac')['new_lines_to_cover'], 0)
            with self.assertRaises(RuntimeError):
                server.measured_lines('sample', True, 'code')
            measures[1]['period']['value'] = '2'
            with self.assertRaises(RuntimeError):
                server.measured_lines('other', True)
            measures[0]['period']['value'] = '0'
            with self.assertRaises(RuntimeError):
                server.measured_lines('sample', True)

    def test_mixed_tree_delta_keeps_overall_and_only_exempts_iac(self):
        root = Path(self.tmp)
        sonar.command(['git', 'init', '-q'], root)
        commit = ['git', '-c', 'user.name=CI', '-c', 'user.email=ci@example.invalid', 'commit', '-qm', 'sample']
        (root / 'app.py').write_text('n = 1\n')
        (root / 'main.tf').write_text('locals { n = 1 }\n')
        sonar.command(['git', 'add', '.'], root)
        sonar.command(commit, root)
        base = sonar.command(['git', 'rev-parse', 'HEAD'], root).stdout.strip()
        for path, kind in [('main.tf', 'iac'), ('app.py', 'code')]:
            file = root / path
            file.write_text(file.read_text().replace('1', '2'))
            sonar.command([*commit, '-a'], root)
            delta = sonar.delta_kind(root, base, 'HEAD')
            self.assertEqual(delta, kind)
            rules = sonar.conditions(CFG, True, delta)
            self.assertIn('coverage', rules)
            self.assertEqual('new_coverage' in rules, kind == 'code')
            self.assertIn('new_violations', rules)

    def test_sonar_components_cannot_substitute_languages_or_unmapped_hits(self):
        files = ['scripts/app.py', 'pkg/small.go', 'main.tf', 'pkg/small_test.go', 'tests/test_app.py']
        found = {'scripts/app.py': component('py', 1000), 'pkg/small.go': component('go', 2, 0),
                 'main.tf': {'language': 'terraform'}}

        def verify(rows):
            sonar.analyzed_sources(rows, ['python', 'go', 'terraform'], files, 80, set(files[:2]))

        verify(found)
        for path in files[:3]:
            with self.assertRaisesRegex(RuntimeError, 'did not analyze'):
                verify({k: v for k, v in found.items() if k != path})
        for bad in (component('py'), {'language': 'go'}, component('go', 2, 2),
                    component('go', 2, 1), component('go', 1, 2)):
            with self.assertRaises(RuntimeError):
                verify({**found, 'pkg/small.go': bad})

    def test_components_require_complete_pages_and_matching_analysis(self):
        server = sonar.Server('http://127.0.0.1:9000', '')
        first = {'baseComponent': {'key': 'project'}, 'paging': {'total': 101, 'pageIndex': 1, 'pageSize': 100},
                 'components': [{'path': f'{i}.py', 'qualifier': 'FIL'} for i in range(100)]}
        last = dict(first, paging=dict(first['paging'], pageIndex=2), components=[{'path': 'end.py', 'qualifier': 'FIL'}])
        with mock.patch.object(server, 'api', side_effect=[first, last]) as api:
            self.assertEqual(len(server.components('project')), 101)
            self.assertEqual([call.kwargs['p'] for call in api.call_args_list], [1, 2])
        for changed in (dict(last, components=[]), dict(last, components=first['components'][:1]),
                        dict(last, paging=dict(last['paging'], total=102))):
            with mock.patch.object(server, 'api', side_effect=[first, changed]), self.assertRaises(RuntimeError):
                server.components('project')
        match = {'key': 'A', 'projectVersion': 'head', 'revision': 'head'}
        with mock.patch.object(server, 'api', return_value={'analyses': [match]}) as api:
            server.verify_latest('project', 'head', 'A')
            for key in match:
                api.return_value = {'analyses': [dict(match, **{key: 'other'})]}
                with self.assertRaisesRegex(RuntimeError, 'analysis changed'):
                    server.verify_latest('project', 'head', 'A')

    def test_scanner_identity_must_match(self):
        server = sonar.Server('http://127.0.0.1:9000', '')
        with mock.patch.object(server, 'configure'), mock.patch.object(server, 'result'):
            def scanner(argv, **kwargs):
                target = Path([a for a in argv if a.startswith('-Dsonar.scanner.metadataFilePath=')][0].split('=', 1)[1])
                target.write_text('projectKey=other\nserverUrl=http://127.0.0.1:9000\nceTaskId=T1\n', encoding='utf-8')
                return mock.Mock(returncode=0)
            with mock.patch.object(sonar.subprocess, 'run', scanner):
                with self.assertRaisesRegex(RuntimeError, 'scanner identity changed'):
                    sonar.execute(server, 'tok', Path(self.tmp), 'head', 'factory-head',
                                  sonar.conditions(CFG, True), ['-Dsonar.sources=.'],
                                  ['python'], ['app.py'], 'code', set())

    def test_analyze_missing_token_blocks(self):
        q = dict(CFG, sonar_url='http://127.0.0.1:9000', sonar_token_env='SONAR_TOKEN')
        with mock.patch.object(sonar, 'Server') as stub, mock.patch.object(sonar.time, 'sleep'):
            stub.return_value.wait = lambda: None
            with mock.patch.dict(__import__('os').environ, {'SONAR_TOKEN': ''}, clear=False):
                with self.assertRaisesRegex(RuntimeError, 'missing Sonar token'):
                    sonar.analyze(Path(self.tmp), 'head', q, ['python'], smoke=False)


    def test_scanner_env_is_restricted(self):
        """The Sonar scanner must not inherit unrelated factory credentials (#53 F12)."""
        server = sonar.Server('http://127.0.0.1:9000', 'tok')
        seen = []

        def run(argv, **kwargs):
            seen.append(([str(a) for a in argv], kwargs.get('env')))
            target = Path([a for a in argv if a.startswith('-Dsonar.scanner.metadataFilePath=')][0].split('=', 1)[1])
            target.write_text('projectKey=factory-head\nserverUrl=http://127.0.0.1:9000\nceTaskId=T1\n',
                              encoding='utf-8')
            return mock.Mock(returncode=0)
        with mock.patch.object(sonar.subprocess, 'run', run), mock.patch.object(server, 'result'), \
                mock.patch.dict(os.environ, {'SONAR_TOKEN': 'sonar-secret', 'GH_TOKEN': 'factory-credential',
                                             'FACTORY_LEDGER': 'ledger.json'}, clear=False):
            sonar.scan(server, 'tok', Path(self.tmp), 'head', 'factory-head', ['-Dsonar.sources=.'])
        argv, env = seen[0]
        self.assertEqual(env['SONAR_TOKEN'], 'tok')
        self.assertNotIn('GH_TOKEN', env)
        self.assertNotIn('FACTORY_LEDGER', env)
        self.assertIn('PATH', env)
        self.assertIn('-Dsonar.scm.disabled=true', argv)
        self.assertIn('-Dsonar.projectVersion=head', argv)
        self.assertEqual(argv[0], str(self.launcher.resolve()) if os.name == 'nt' else 'sonar-scanner')
        self.assertTrue([a for a in argv if a.startswith('-Dsonar.projectKey=factory-head')])

    @unittest.skipUnless(os.name == 'nt', 'Windows batch resolution')
    def test_windows_probe_runs_batch_and_analysis_rejects_shell_metacharacters(self):
        pin = CFG['tool_versions']['sonar-scanner']
        self.assertEqual(setup.inventory({'sonar-scanner': pin}, Path(self.tmp, 'state')), [])
        # Exercise CreateProcess for an analysis, not just a version probe. A
        # failing launcher must reach the caller as a failure, never a green task.
        self.launcher.write_text('@if not defined SONAR_TOKEN exit /b 13\n@exit /b 17\n')
        with self.assertRaises(sonar.subprocess.CalledProcessError) as failed:
            sonar.scan(sonar.Server('http://127.0.0.1:9000', 'tok'), 'tok', Path(self.tmp), 'head', 'sample', [])
        self.assertEqual(failed.exception.returncode, 17)
        self.assertEqual(failed.exception.cmd[0], str(self.launcher.resolve()))
        with self.assertRaises(ValueError):
            sonar.quality_env.sonar_command(['-Dsonar.sources=a&b'], Path(self.tmp))
        with mock.patch.dict(os.environ, {'PATH': str(self.bin)}), self.assertRaises(FileNotFoundError):
            sonar.quality_env.sonar_command(['--version'], self.bin)

    def test_analyze_establishes_a_comparison_period(self):
        """Without a base analysis there are no new-code measurements to verify (#53 F5)."""
        seen = []

        def scan(server, token, root, sha, project, options):
            seen.append(sha)
            return 'A1', {'status': 'OK', 'period': {'mode': 'PREVIOUS_VERSION', 'date': '2026-01-01T00:00:00Z'},
                          'conditions': measured_conditions(sonar.conditions(CFG, True), coverage=90, new_coverage=90),
                          'ignoredConditions': False}
        with mock.patch.object(sonar, 'Server') as stub, mock.patch.object(sonar, 'scan', scan), \
                mock.patch.object(sonar, 'reference', lambda *args, **kw: seen.append(args[3])), \
                mock.patch.object(sonar, 'base_commit', lambda root: 'e' * 40), \
                mock.patch.object(sonar, 'delta_kind', return_value='code'):
            stub.return_value.wait = lambda: None
            stub.return_value.components.return_value = {'app.py': component('py')}
            stub.return_value.configure.side_effect = lambda *args: seen.append('configure')
            with mock.patch.dict(os.environ, {'SONAR_TOKEN': 'tok'}, clear=False):
                self.assertTrue(sonar.analyze(Path(self.tmp), 'a' * 40, CFG, ['python'], tracked=['app.py']))
        self.assertEqual(seen, ['configure', 'e' * 40, 'a' * 40])

    def test_ci_isolates_the_head_and_requires_both_coverage_inputs(self):
        root = Path(self.tmp, 'build').resolve()
        module = root / 'tests/fixtures/go_module'
        module.mkdir(parents=True)
        (root / 'scripts').mkdir()
        source = root / 'scripts/example.py'
        source.write_text('VALUE = 1\n')
        (root / 'config.yaml').write_bytes((ROOT / 'config.yaml').read_bytes())
        (module / 'go.mod').write_text('module example.org/fixture\n')
        (module / 'value.go').write_text('package fixture\nfunc Value() int { return 1 }\n')
        commit = ['-c', 'user.name=CI', '-c', 'user.email=ci@example.invalid', 'commit', '-qm', 'sample']
        for args in (['init', '-q'], ['add', '.'], commit):
            sonar.command(['git', *args], root)
        head = sonar.command(['git', 'rev-parse', 'HEAD'], root).stdout.strip()
        self.enterContext(mock.patch.dict(os.environ, {'FACTORY_EXPECTED_HEAD': head}))
        self.enterContext(mock.patch.object(Path, 'cwd', return_value=root))
        (root / 'scripts/generated.py').write_text('VALUE = 2\n')
        report = root / 'coverage.xml'
        profile = module / 'coverage.out'
        report.write_text(f'<coverage lines-covered="1" lines-valid="1"><sources>'
                          f'<source>{root / "scripts"}</source></sources><packages><package><classes>'
                          '<class filename="example.py"><lines><line number="1" hits="1"/></lines></class>'
                          '</classes></package></packages></coverage>')
        run = sonar.command
        go = mock.Mock(stdout='total: (statements) 100.0%\n')

        def command(argv, cwd, **kw):
            if argv[0] == 'go':
                self.assertEqual(argv[1:], ['tool', 'cover', '-func=coverage.out'])
                self.assertEqual((cwd / 'coverage.out').read_bytes(), profile.read_bytes())
                return go
            return run(argv, cwd, **kw)

        def analyze(tree, sha, q, languages, *, smoke, coverage_paths, comparison_repo, tracked, hits):
            self.assertTrue(smoke)
            self.assertEqual(hits, {'scripts/example.py', 'tests/fixtures/go_module/value.go'})
            self.assertTrue(hits <= set(tracked))
            self.assertEqual((sha, comparison_repo), (head, root))
            self.assertNotEqual(tree, root)
            self.assertFalse((tree / 'scripts/generated.py').exists())
            self.assertEqual(coverage_paths, {'python': ['coverage.xml'], 'go': ['tests/fixtures/go_module/coverage.out']})
            self.assertIn('<source>scripts</source>', (tree / 'coverage.xml').read_text())
            self.assertEqual((tree / coverage_paths['go'][0]).read_bytes(), profile.read_bytes())
            return True

        with mock.patch.object(sonar, 'command', command), mock.patch.object(sonar, 'analyze') as scan, \
                mock.patch('builtins.print'):
            with self.assertRaisesRegex(RuntimeError, 'coverage'):
                sonar.main()  # No Go profile; aggregate Python coverage must not be enough.
            profile.write_text('mode: set\nexample.org/fixture/value.go:2.1,2.2 1 1\n')
            source.write_text('VALUE = 2\n')
            with self.assertRaisesRegex(RuntimeError, 'changed'):
                sonar.main()
            run(['git', 'restore', 'scripts/example.py'], root)
            go.stdout = 'total: (statements) 79.9%\n'
            with self.assertRaisesRegex(RuntimeError, 'coverage'):
                sonar.main()
            go.stdout = 'total: (statements) 100.0%\n'
            original = report.read_bytes()
            report.unlink()
            with self.assertRaisesRegex(RuntimeError, 'coverage'):
                sonar.main()
            report.write_text('<coverage lines-covered="79" lines-valid="100"/>')
            with self.assertRaisesRegex(RuntimeError, 'coverage'):
                sonar.main()
            report.write_text('<coverage lines-covered="90" lines-valid="100"/>')
            with self.assertRaisesRegex(RuntimeError, 'coverage lines'):
                sonar.main()
            report.write_bytes(original.replace(b'example.py', b'generated.py'))
            with self.assertRaisesRegex(RuntimeError, 'unmapped Python'):
                sonar.main()
            report.write_bytes(original)
            profile.write_text('mode: set\nexample.org/fixture/absent.go:2.1,2.2 1 1\n')
            with self.assertRaisesRegex(RuntimeError, 'unmapped Go'):
                sonar.main()
            scan.assert_not_called()
            profile.write_text('mode: set\nexample.org/fixture/value.go:2.1,2.2 1 1\n')
            scan.side_effect = analyze
            sonar.main()
            scan.assert_called_once()
            self.assertEqual(report.read_bytes(), original)


class ProvisioningTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='factory-tools53-'))

    def pins(self):
        return {'coverage': '7.18.1', 'bandit': '1.9.4', 'trivy': '0.77.0', 'tflint': '0.66.0'}

    def test_inventory_is_deterministic_and_reports_gaps(self):
        def probe(name, pin, base):
            if name == 'coverage':
                return True
            if name == 'bandit':
                raise FileNotFoundError
            if name == 'trivy':
                return False
            raise OSError('docker daemon absent')
        with mock.patch.object(setup, 'probe', probe):
            first = setup.inventory(self.pins(), self.tmp)
            second = setup.inventory(self.pins(), self.tmp)
        written = (self.tmp / 'toolset.json').read_bytes()
        self.assertEqual(sorted(first), sorted(second))
        self.assertEqual(set(first), {'bandit', 'trivy', 'tflint'})
        rows = json.loads(written)
        self.assertEqual(rows['coverage'], {'expected': '7.18.1', 'status': 'ok'})
        self.assertEqual(rows['bandit']['status'], 'missing')
        self.assertEqual(rows['trivy']['status'], 'mismatch')
        self.assertEqual(rows['tflint']['status'], 'unavailable')
        with mock.patch.object(setup, 'probe', probe):
            setup.inventory(self.pins(), self.tmp)
        self.assertEqual((self.tmp / 'toolset.json').read_bytes(), written)

    def test_operator_refuses_workers_and_worktrees(self):
        primary = self.tmp / 'checkout'
        (primary / 'scripts').mkdir(parents=True)
        (primary / '.git').mkdir()

        def check(cwd, env, tty=True, name='nt'):
            with mock.patch.object(setup.os, 'name', name), \
                    mock.patch.object(Path, 'cwd', return_value=cwd), \
                    mock.patch.object(sys.stdin, 'isatty', lambda: tty), \
                    mock.patch.object(sys.stdout, 'isatty', lambda: tty), \
                    mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch.object(setup, 'HERE', primary / 'scripts'):
                return setup.operator()

        # The pinned archives are Windows releases: only a simulated Windows operator terminal passes.
        self.assertTrue(check(primary, {}))
        self.assertFalse(check(primary, {}, tty=False))
        self.assertFalse(check(primary, {}, name='posix'))
        for env in ({'FACTORY_STAGE_WORKER': '1'}, {'FACTORY_DAILY': '1'}, {'FACTORY_AUDIT': '1'},
                    {'FACTORY_ORCHESTRATOR': '1'}, {'CI': 'true'}, {'GITHUB_ACTIONS': 'true'},
                    {'HERMES_SESSION_ID': 'x'}):
            self.assertFalse(check(primary, env), env)
        self.assertFalse(check(primary / 'runs' / 'wt-aethen22org-software-factory-53', {}))
        self.assertFalse(check(self.tmp / 'other', {}))

    def test_install_never_runs_without_operator(self):
        with mock.patch.object(setup, 'operator', lambda: False), mock.patch.object(setup, 'call') as call:
            with self.assertRaises(PermissionError):
                setup.install(self.pins(), self.tmp / 'tools')
            with mock.patch.object(setup, 'operator', lambda: True), \
                    mock.patch.object(setup, 'input', lambda prompt: 'no'):
                with self.assertRaises(PermissionError):
                    setup.install(self.pins(), self.tmp / 'tools')
        call.assert_not_called()

    def test_tflint_probe_and_install_use_the_trusted_config(self):
        """A fixture or product tree never supplies the lint config the adapters need (#53 F7)."""
        seen = []

        def run(argv, **kwargs):
            seen.append(([str(a) for a in argv], kwargs.get('env')))
            return mock.Mock(returncode=0, stdout='+ ruleset.aws (0.50.0)\n+ ruleset.opa (0.12.0)\n', stderr='')
        with mock.patch.object(setup, 'call', run), mock.patch.object(setup, 'HERE', ROOT / 'scripts'):
            self.assertTrue(setup.probe('tflint-aws', '0.50.0', self.tmp / 'tools'))
            self.assertTrue(setup.probe('tflint-opa', '0.12.0', self.tmp / 'tools'))
            self.assertFalse(setup.probe('tflint-opa', '0.50.0', self.tmp / 'tools'))
        self.assertIn(str(ROOT / 'scripts' / 'quality.tflint.hcl'), seen[0][0])

        seen.clear()
        with mock.patch.object(setup, 'operator', lambda: True), \
                mock.patch.object(setup, 'input', lambda prompt: 'INSTALL'), \
                mock.patch.object(setup, 'call', run), \
                mock.patch.object(setup, 'fetch', lambda *args, **kwargs: None), \
                mock.patch.object(setup, 'HERE', ROOT / 'scripts'), \
                mock.patch.dict(os.environ, {'PATH': 'C:\\Windows\\System32'}, clear=True):
            setup.install(CFG['tool_versions'], self.tmp / 'tools')
            plugin_dir = os.environ.get('TFLINT_PLUGIN_DIR')
        init = [row for row in seen if row[0][:2] == ['tflint', '--init']]
        self.assertEqual(len(init), 1)
        self.assertIn(str(ROOT / 'scripts' / 'quality.tflint.hcl'), init[0][0])
        self.assertEqual(plugin_dir, str((self.tmp / 'tools' / '.tflint' / 'plugins')))

    def test_fetch_requires_the_pinned_digest(self):
        def curl(argv, **kwargs):
            Path(str(argv[argv.index('--output') + 1])).write_bytes(b'not the pinned archive')
            return mock.Mock(returncode=0)
        with mock.patch.object(setup, 'call', curl):
            with self.assertRaisesRegex(ValueError, 'archive mismatch'):
                setup.fetch('tflint', '0.66.0', self.tmp, self.tmp)

    def test_check_exit_codes(self):
        state = self.tmp / 'control-state'
        with mock.patch.object(Path, 'cwd', return_value=self.tmp), \
                mock.patch.dict(os.environ, {'FACTORY_STATE': str(state)}), \
                mock.patch.object(setup, 'operator', lambda: True), \
                mock.patch.object(setup, 'probe', lambda name, pin, base: True), \
                mock.patch.object(sys, 'argv', [str(ROOT / 'scripts' / 'tool_setup.py'), '--check']):
            self.assertEqual(setup.main(), 0)
        with mock.patch.object(Path, 'cwd', return_value=self.tmp), \
                mock.patch.dict(os.environ, {'FACTORY_STATE': str(state)}), \
                mock.patch.object(setup, 'operator', lambda: True), \
                mock.patch.object(setup, 'probe', lambda name, pin, base: False), \
                mock.patch.object(sys, 'argv', [str(ROOT / 'scripts' / 'tool_setup.py'), '--check']):
            self.assertEqual(setup.main(), 1)

    def test_check_never_writes_the_inventory_into_the_callers_cwd(self):
        """TOOLSTATE53: a stray state/toolset.json in a worktree or runtime copy is unowned."""
        stray = self.tmp / 'runs' / 'wt-aethen22org-software-factory-53'
        stray.mkdir(parents=True)
        state = self.tmp / 'control-state'
        with mock.patch.object(Path, 'cwd', return_value=stray), \
                mock.patch.dict(os.environ, {'FACTORY_STATE': str(state)}), \
                mock.patch.object(setup, 'operator', lambda: True), \
                mock.patch.object(setup, 'probe', lambda name, pin, base: True), \
                mock.patch.object(sys, 'argv', [str(ROOT / 'scripts' / 'tool_setup.py'), '--check']):
            self.assertEqual(setup.main(), 0)
        self.assertTrue((state / 'toolset.json').is_file())
        self.assertFalse((stray / 'state').exists())

    def test_check_refuses_every_context_that_is_not_the_operator_terminal(self):
        """CHECKGUARD53: --check rewrites the operator-owned inventory, so it needs --install's guard."""
        primary = self.tmp / 'checkout'
        (primary / 'scripts').mkdir(parents=True)
        (primary / '.git').mkdir()
        (primary / 'config.yaml').write_text((ROOT / 'config.yaml').read_text(encoding='utf-8'),
                                             encoding='utf-8')
        state = self.tmp / 'control-state'

        def refused(cwd, env):
            with mock.patch.object(Path, 'cwd', return_value=cwd), \
                    mock.patch.object(setup.os, 'name', 'nt'), \
                    mock.patch.object(sys.stdin, 'isatty', lambda: True), \
                    mock.patch.object(sys.stdout, 'isatty', lambda: True), \
                    mock.patch.dict(os.environ, {'FACTORY_STATE': str(state), **env}, clear=True), \
                    mock.patch.object(setup, 'HERE', primary / 'scripts'), \
                    mock.patch.object(setup, 'inventory', mock.Mock()) as inv, \
                    mock.patch.object(sys, 'argv', [str(primary / 'scripts' / 'tool_setup.py'), '--check']):
                with self.assertRaises(PermissionError):
                    setup.main()
            inv.assert_not_called()
            self.assertFalse((state / 'toolset.json').exists(), 'refused context wrote the inventory')

        # A worker spawn sets FACTORY_STAGE_WORKER; CI, audits and Hermes sessions must not measure it either.
        for env in ({'FACTORY_STAGE_WORKER': '1'}, {'CI': 'true'}, {'GITHUB_ACTIONS': 'true'},
                    {'HERMES_SESSION_ID': 'x'}, {'FACTORY_DAILY': '1'}, {'FACTORY_AUDIT': '1'},
                    {'FACTORY_ORCHESTRATOR': '1'}):
            refused(primary, env)
        refused(primary / 'runs' / 'wt-aethen22org-software-factory-53', {})
        refused(self.tmp / 'elsewhere', {})

    def test_check_still_runs_for_an_interactive_operator_terminal(self):
        """The guard blocks contexts, not the operator: a primary checkout still inventories."""
        primary = self.tmp / 'checkout2'
        (primary / 'scripts').mkdir(parents=True)
        (primary / '.git').mkdir()
        (primary / 'config.yaml').write_text((ROOT / 'config.yaml').read_text(encoding='utf-8'),
                                             encoding='utf-8')
        state = self.tmp / 'control-state'
        with mock.patch.object(Path, 'cwd', return_value=primary), \
                mock.patch.object(setup, 'os', SimpleNamespace(name='nt', environ=os.environ)), \
                mock.patch.object(sys.stdin, 'isatty', lambda: True), \
                mock.patch.object(sys.stdout, 'isatty', lambda: True), \
                mock.patch.dict(os.environ, {'FACTORY_STATE': str(state)}, clear=True), \
                mock.patch.object(setup, 'HERE', primary / 'scripts'), \
                mock.patch.object(setup, 'inventory', mock.Mock(return_value=[])) as inv, \
                mock.patch.object(sys, 'argv', [str(primary / 'scripts' / 'tool_setup.py'), '--check']):
            self.assertEqual(setup.main(), 0)
        inv.assert_called_once_with(CFG['tool_versions'], state)

    def test_install_uses_the_resolved_state_root(self):
        state = self.tmp / 'control-state'
        seen = []

        def call(argv, **kwargs):
            seen.append([str(a) for a in argv])
            return mock.Mock(returncode=0, stdout='', stderr='')

        with mock.patch.object(Path, 'cwd', return_value=self.tmp / 'elsewhere'), \
                mock.patch.dict(os.environ, {'FACTORY_STATE': str(state)}), \
                mock.patch.object(setup, 'operator', lambda: True), \
                mock.patch.object(setup, 'input', lambda prompt: 'INSTALL'), \
                mock.patch.object(setup, 'call', call), \
                mock.patch.object(setup, 'fetch', lambda *args, **kw: None), \
                mock.patch.object(setup, 'probe', lambda name, pin, base: True), \
                mock.patch.object(setup, 'HERE', ROOT / 'scripts'), \
                mock.patch.object(sys, 'argv', [str(ROOT / 'scripts' / 'tool_setup.py'), '--install']):
            self.assertEqual(setup.main(), 0)
            self.assertEqual(setup.factory_config.state_path(str(ROOT / 'scripts' / 'tool_setup.py')),
                             str(state))
        self.assertTrue((state / 'tools' / 'bin').is_dir())
        self.assertFalse((self.tmp / 'elsewhere' / 'state').exists())
        self.assertIn('docker', ' '.join(' '.join(row) for row in seen))


class PolicyDocumentTest(unittest.TestCase):
    """Criterion 14: the policy doc is the registry, and the install doc pins match config."""

    def test_factory_toolchain_pins_are_targets_of_both_dependency_scanners(self):
        # AC4 includes the tools venv even though the factory runtime is stdlib-only.
        manifest = 'requirements-tools.txt'
        lines = (ROOT / manifest).read_text(encoding='utf-8').splitlines()
        pins = [line.strip() for line in lines if line.strip() and not line.lstrip().startswith('#')]
        self.assertCountEqual(pins, [f"{name}=={CFG['tool_versions'][name]}" for name in setup.PIP_TOOLS])
        tools = load('quality_tools')
        for tool, flag in [('osv', '-L'), ('pip-audit', '-r')]:
            with self.subTest(tool=tool):
                self.assertIn(tool, CFG['tools']['python'])
                command, = tools.commands(tool, ROOT, [manifest], None, CFG['tool_versions'])
                argv, cwd, target = command
                self.assertEqual((argv[-2:], cwd, target), ([flag, manifest], ROOT, manifest))
                if tool == 'osv':
                    self.assertIn('--all-packages', argv)

    def test_policy_doc_has_only_complete_specific_exception_identities(self):
        exceptions = load('quality_exceptions')
        text = (ROOT / 'docs' / 'QUALITY-GATES.md').read_text(encoding='utf-8')
        rows = json.loads(text.split(exceptions.REGISTRY)[1].split('\n```')[0])
        parsed = exceptions.registry(text)
        self.assertEqual(len(parsed), len(rows), 'remove expired or incomplete entries')
        for row in rows:
            identity = tuple(row[k] for k in ('tool', 'rule', 'path', 'hash'))
            self.assertEqual(parsed[identity], row['id'])
            self.assertIn(row['tool'], policy_mod.TOOLS)
            self.assertNotIn(row['tool'], ('osv', 'pip-audit'), 'AC4 requires zero factory advisories, not waivers')
            self.assertTrue((ROOT / row['path']).is_file())
            self.assertGreater(len(row['reason'].strip()), 20)

    def test_install_doc_names_only_pinned_versions(self):
        doc = (ROOT / 'docs' / 'TOOLSET-INSTALL.md').read_text(encoding='utf-8')
        pins = CFG['tool_versions']
        table = {}
        for line in doc.splitlines():
            cells = [cell.strip() for cell in line.split('|')]
            if len(cells) == 4 and cells[1] in pins:
                table[cells[1]] = cells[2]
        self.assertEqual(table, pins)
        for key, pin in pins.items():
            self.assertIn(pin, doc)


if __name__ == '__main__':
    unittest.main()
