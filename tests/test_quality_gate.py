#!/usr/bin/env python3
"""Test pure policy, coverage parsers and receipts with deterministic fake tools."""
import datetime
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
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


tools = load('quality_tools')
coverage = load('quality_coverage')
exceptions = load('quality_exceptions')
policy = load('quality_policy')
config = load('factory_config')
gate = load('quality_gate')
CFG = policy.policy(config.parse_config(str(ROOT / 'config.yaml')))


def process(code, stdout='', stderr=''):
    return mock.Mock(returncode=code, stdout=stdout, stderr=stderr, args=[], cwd='')


class PolicyTest(unittest.TestCase):
    def test_languages_and_receipt(self):
        files = ['a.py', 'pkg/app.ts', 'pkg/package.json', 'go/main.go', 'go/go.mod',
                 'infra/x.tf', 'Dockerfile', 'run.sh', 'workflow.yml', 'ignored.js']
        tracked = [f for f in files if f != 'ignored.js']
        self.assertEqual(policy.detect_languages(files, tracked=tracked),
                         {'python', 'javascript', 'go', 'terraform', 'dockerfile', 'shell', 'yaml'})
        self.assertEqual(policy.detect_languages(['only.js'], tracked=[]), set())
        lines = ['Factory quality: ok N=' + 'a' * 40, 'Factory head: ' + 'a' * 40,
                 'Languages: python,go', 'Coverage: python=80.2,go=81',
                 'Tools: sonar=ci,semgrep=local(0),bandit=local(0),osv=local(0),pip-audit=local(0),'
                 'golangci=local(0),govulncheck=local(0)', 'Exceptions: 0']
        # sonar appears once per language row plus the aggregate verdict.
        self.assertEqual(policy.validate_evidence(lines, {'python', 'go'}, CFG, {'sonar'})['tools'], 7)
        with self.assertRaisesRegex(ValueError, 'Tools'):
            policy.validate_evidence(lines, {'python', 'go'}, CFG, set())
        lines[3] = 'Coverage: python=79.99,go=81'
        with self.assertRaisesRegex(ValueError, r"invalid quality\.Coverage"):
            policy.validate_evidence(lines, {'python', 'go'}, CFG, {'sonar'})

    def test_invalid_config_names_key(self):
        bad = {**CFG, 'coverage_min': 79.9}
        with self.assertRaisesRegex(ValueError, r"invalid quality\.coverage_min"):
            policy.policy({'quality': bad})


class CoverageTest(unittest.TestCase):
    def test_xml_lcov_and_go_and_python_measure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            xml = root / 'c.xml'
            xml.write_text('<coverage lines-valid="50" lines-covered="40"/>')
            self.assertEqual(coverage.xml_coverage(xml, 'python'), 80)
            xml.write_text('<coverage lines-valid="0" lines-covered="0"/>')
            with self.assertRaisesRegex(ValueError, 'invalid'):
                coverage.xml_coverage(xml, 'python')
            lcov = root / 'lcov.info'
            lcov.write_text('SF:a.ts\nLF:50\nLH:40\nend_of_record\n')
            self.assertEqual(coverage.lcov(lcov), 80)
            lcov.write_text('SF:a.ts\nLF:50\n')
            with self.assertRaisesRegex(ValueError, 'unterminated'):
                coverage.lcov(lcov)
            run = lambda argv, cwd, **kw: (path.write_text('<coverage lines-valid="50" lines-covered="40"/>') or process(0)) if argv[0] == 'coverage' and argv[1] == 'xml' else process(0)
            path = root / 'coverage.xml'
            self.assertEqual(coverage.measure('python', root, ['a.py'], run, {}), 80)
            def missing(argv, cwd, **kw):
                if argv[:2] == ['coverage', 'xml']:
                    path.unlink(missing_ok=True)
                return process(0)
            with self.assertRaisesRegex(ValueError, 'missing coverage.xml'):
                coverage.measure('python', root, ['a.py'], missing, {})
            self.assertEqual(coverage.go_total('example.go:12: foo 80.0%\ntotal: (statements) 75%\n'), 75)
            with self.assertRaisesRegex(ValueError, 'missing coverage.xml'):
                coverage.measure('python', root, ['go.mod'], lambda *args: process(0), {})


class ExceptionTest(unittest.TestCase):
    def registry(self, entries):
        return 'policy\n```factory-exceptions\n' + json.dumps(entries) + '\n```\n'

    def test_expired_unexplained_and_hash_identity(self):
        detail = ('subprocess', 'x')
        digest = exceptions.finding('bandit', 'B603', 'scripts/a.py', detail, {})['hash']
        valid = {'id': 'x', 'tool': 'bandit', 'rule': 'B603', 'path': 'scripts/a.py',
                 'hash': digest, 'reason': 'trusted gh command', 'expires': '2999-01-01'}
        expired = {**valid, 'expires': datetime.date.today().isoformat()}
        blank = {**valid, 'reason': ''}
        self.assertEqual(len(exceptions.registry(self.registry([valid]))), 1)
        self.assertEqual(len(exceptions.registry(self.registry([expired]))), 0)
        self.assertEqual(len(exceptions.registry(self.registry([blank]))), 0)
        self.assertEqual(exceptions.registry(self.registry([])), {})
        self.assertEqual(exceptions.finding('bandit', 'B603', 'scripts/a.py', detail,
                                            exceptions.registry(self.registry([valid])))['exception'], 'x')
        with self.assertRaisesRegex(ValueError, 'registry'):
            exceptions.registry('```factory-exceptions\n[]\n```\n```factory-exceptions\n[]\n```\n')

    def test_malformed_registry_blocks(self):
        with self.assertRaises(ValueError):
            exceptions.registry(self.registry({'unknown': True}))


class AdapterTest(unittest.TestCase):
    def test_trivy_and_checkov_plan(self):
        trivy = {'SchemaVersion': 2, 'ArtifactName': 'plan.json',
                 'Results': [{'Target': 'plan.json', 'Misconfigurations': [
                     {'ID': 'Trivy-IaC', 'CauseMetadata': {}, 'Message': 'wide ingress'}]}]}
        checkov = {'results': {'failed_checks': [{'check_id': 'CKV_AWS_20', 'file_path': '/plan.json',
                                                  'resource': 'bucket', 'file_line_range': [1, 2]}],
                               'parsing_errors': [], 'skipped_checks': []}, 'summary': {'failed': 1}}
        def run(argv, cwd, **kw):
            return process(1 if argv[1] == 'fs' else 0, json.dumps(checkov if argv[0] == 'checkov' else trivy))
        found = tools.scan('trivy', ROOT, ['plan.json'], run, CFG['tool_versions'], {})
        self.assertEqual(len(found[1]), 3)
        self.assertEqual({row['path'] for row in found[1]}, {'plan.json'})
        self.assertEqual(tools.scan('checkov', ROOT, ['plan.json'], lambda argv, cwd, **kw:
                           process(1, json.dumps(checkov)), CFG['tool_versions'], {})[1][0]['path'], 'plan.json')

    def test_semgrep_bandit_and_db_failure(self):
        bandit = {'errors': [], 'results': [{'test_id': 'B603', 'filename': 'scripts/a.py',
                                             'line_number': 1, 'issue_text': 'x', 'code': 'y'}]}
        run = lambda argv, cwd, **kw: process(1, json.dumps(bandit))
        with mock.patch.object(tools, 'semgrep_rules', return_value=['--config', 'rules']):
            # argv is trusted; exception identity remains path/rule/deterministic detail.
            semgrep = {'errors': [], 'results': [{'check_id': 'p/security', 'path': 'scripts/a.py',
                                             'start': {'line': 1}, 'extra': {'message': 'x'}}]}
            semgrep_run = lambda argv, cwd, **kw: process(1, json.dumps(semgrep))
            self.assertEqual(tools.scan('semgrep', ROOT, ['scripts/a.py'], semgrep_run,
                                        CFG['tool_versions'], {})[1][0]['rule'], 'p/security')
            self.assertEqual(len(tools.scan('bandit', ROOT, ['scripts/a.py'], run, CFG['tool_versions'], {})[1]), 1)
        fail = lambda argv, cwd, **kw: process(1, '', 'connection refused')
        with self.assertRaisesRegex(RuntimeError, 'unavailable'):
            tools.scan('osv', ROOT, ['go.mod'], fail, CFG['tool_versions'], {})

    def test_incomplete_results_are_blocked(self):
        bad = {'errors': [{'message': 'partial'}], 'results': []}
        with mock.patch.object(tools, 'semgrep_rules', return_value=['--config', 'rules']):
            with self.assertRaisesRegex(ValueError, 'incomplete'):
                tools.scan('semgrep', ROOT, ['a.py'], lambda argv, cwd, **kw:
                           process(0, json.dumps(bad)), CFG['tool_versions'], {})

    def govuln(self, text):
        return tools.scan('govulncheck', ROOT / 'repo', ['go.mod'], lambda argv, cwd, **kw:
                          process(3, text), CFG['tool_versions'], {})

    def test_govuln_stream(self):
        good = ('{"config":{"scanner_name":"govulncheck","scan_level":"module"}}\n'
                '{"finding":{"osv":"GO-1","trace":[]}}')
        self.assertEqual(self.govuln(good)[1][0]['path'], 'go.mod')
        with self.assertRaisesRegex(RuntimeError, 'missing'):
            self.govuln('')
        with self.assertRaisesRegex(RuntimeError, 'invalid'):
            self.govuln('{"error":"crash"}\n{"config":{"scanner_name":"govulncheck"}}')

    def test_lint_and_tflint(self):
        golangci = {'Issues': [{'FromLinter': 'gosec', 'Pos': {'Filename': 'a.go', 'Line': 1}, 'Text': 'x'}]}
        tflint = {'errors': [], 'issues': [{'rule': {'name': 'aws_x'}, 'range': {'filename': 'a.tf',
                                                                                'start': {'line': 1}}, 'message': 'x'}]}
        root = ROOT / 'repo'
        self.assertEqual(tools.scan('golangci', root, ['go.mod'], lambda argv, cwd, **kw:
                                    process(1, json.dumps(golangci)), CFG['tool_versions'], {})[1][0]['rule'], 'gosec')
        self.assertEqual(tools.scan('tflint', root, ['a.tf'], lambda argv, cwd, **kw:
                                    process(2, json.dumps(tflint)), CFG['tool_versions'], {})[1][0]['rule'], 'aws_x')


class ReceiptTest(unittest.TestCase):
    def report(self, status='ok', blockers=(), failures=(), coverage={'python': 82}, languages=('python',)):
        return dict(status=status, head='a' * 40, languages=list(languages), coverage=coverage,
                    tools=[{'tool': 'bandit', 'mode': 'local', 'findings': 0, 'status': 'pass'}],
                    exceptions=[], blockers=list(blockers), failures=list(failures))

    def test_receipt_shape_and_blocked(self):
        lines = gate.receipt(self.report()).splitlines()
        self.assertEqual(lines[0], 'Factory quality: ok N=' + 'a' * 40)
        self.assertEqual(lines[-1], '<!-- factory-bot -->')
        blocked = gate.receipt(self.report('blocked', ('semgrep: unavailable tool'), coverage={'python': None}))
        self.assertTrue(blocked.startswith('Factory quality: blocked'))
        self.assertIn('bandit=local(0)', blocked.splitlines()[4])
        self.assertNotIn('unavailable tool', blocked)
        with self.assertRaisesRegex(ValueError, 'quality'):
            policy.validate_evidence(blocked.splitlines(), {'python'}, CFG, {'sonar'})


class GateIsolationTest(unittest.TestCase):
    def test_receipt_only_on_complete_run(self):
        tmp = tempfile.mkdtemp()
        out = os.path.join(tmp, 'partial.json')
        code = gate.main(['--repo-path', str(ROOT), '--only', 'bandit', '--json-out', out])
        data = json.loads(Path(out).read_text())
        self.assertTrue(data['partial'])
        self.assertNotEqual(code, 0)

    def test_ci_only_uses_gh(self):
        calls = []
        def fake_run(argv, cwd=None, **kw):
            calls.append(argv)
            if argv[:2] == ['git', 'rev-parse']:
                return process(0, git_head())
            if argv[:2] == ['git', 'clone']:
                return process(0)
            if argv[2:3] == ['checkout']:
                return process(0)
            if argv[:2] == ['git', 'ls-files']:
                return process(0, 'a.py\x00')
            if argv[:2] == ['git', 'show']:
                return process(0, '```factory-exceptions\n[]\n```\n')
            if argv[:3] == ['gh', 'api', 'repos/owner/repo/commits/a'*1]:
                pass
            if argv[0] == 'gh':
                return process(0, json.dumps({'check_runs': [{'name': 'sonar', 'head_sha': git_head(),
                                                              'status': 'completed', 'conclusion': 'success'}],
                                              'total_count': 1}))
            raise AssertionError(argv)
        with mock.patch.object(gate, 'run', fake_run):
            row = gate.check_tool('sonar', ROOT, ['a.py'], CFG, {}, {'key': 'owner/repo#1',
                                                                    'head': git_head(), 'languages': ['python'],
                                                                    'findings': [], 'tools': []})
        self.assertEqual(row['status'], 'pass')
        self.assertEqual(calls[-1][0], 'gh')


def git_head():
    return subprocess_head()


def subprocess_head():
    import subprocess
    return subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip()


if __name__ == '__main__':
    unittest.main()
