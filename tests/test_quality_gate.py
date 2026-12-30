#!/usr/bin/env python3
"""Test pure policy, coverage parsers and receipts with deterministic fake tools."""
import contextlib
import datetime
import hashlib
import importlib.util
import io
import json
import os
import re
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


def utc_today():
    """Exception expiry is a UTC date; a local midnight must not extend or shorten it."""
    return datetime.datetime.now(datetime.timezone.utc).date()


def process(code, stdout='', stderr=''):
    return mock.Mock(returncode=code, stdout=stdout, stderr=stderr, args=[], cwd='')


def subprocess_run(argv, cwd, check=True):
    import subprocess
    return subprocess.run(argv, cwd=cwd, capture_output=True, text=True,
                          stdin=subprocess.DEVNULL, check=check)


def git_repo(repo, *args):
    return subprocess_run(['git', *args], repo)


def head_of(repo):
    return git_repo(repo, 'rev-parse', 'HEAD').stdout.strip()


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

    def test_shell_only_receipt_omits_sonar(self):
        """A shell tree has no Sonar analyzer: no KeyError, and a sonar entry is invalid."""
        lines = ['Factory quality: ok N=' + 'a' * 40, 'Factory head: ' + 'a' * 40,
                 'Languages: shell', 'Coverage: none',
                 'Tools: semgrep=local(0)', 'Exceptions: 0']
        self.assertEqual(policy.validate_evidence(lines, {'shell'}, CFG, set())['tools'], 1)
        with self.assertRaisesRegex(ValueError, 'Tools'):
            policy.validate_evidence(['Factory quality: ok N=' + 'a' * 40, 'Factory head: ' + 'a' * 40,
                                      'Languages: shell', 'Coverage: none',
                                      'Tools: semgrep=local(0),sonar=local(0)',
                                      'Exceptions: 0'], {'shell'}, CFG, set())
        with self.assertRaisesRegex(ValueError, 'Tools'):
            policy.validate_evidence(['Factory quality: ok N=' + 'a' * 40, 'Factory head: ' + 'a' * 40,
                                      'Languages: shell', 'Coverage: none', 'Tools: semgrep=local(0),'
                                      'sonar=ci', 'Exceptions: 0'],
                                     {'shell'}, CFG, {'sonar'})

    def test_empty_language_receipt_round_trips(self):
        lines = ['Factory quality: ok N=' + 'a' * 40, 'Factory head: ' + 'a' * 40,
                 'Languages: none', 'Coverage: none', 'Tools: none', 'Exceptions: 0']
        self.assertEqual(policy.validate_evidence(lines, set(), CFG, set()),
                         {'languages': 0, 'tools': 0, 'exceptions': 0})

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
            path = root / 'coverage.xml'
            run = lambda argv, cwd, **kw: (path.write_text('<coverage lines-valid="50" lines-covered="40"/>') or process(0)) if argv[0] == 'coverage' and argv[1] == 'xml' else process(0)
            self.assertEqual(coverage.measure('python', root, ['a.py'], run, {}), (80, ['coverage.xml']))

            def missing(argv, cwd, **kw):
                if argv[:2] == ['coverage', 'xml']:
                    path.unlink(missing_ok=True)
                return process(0)
            with self.assertRaisesRegex(ValueError, 'missing coverage.xml'):
                coverage.measure('python', root, ['a.py'], missing, {})
            self.assertEqual(coverage.go_total('example.go:12: foo 80.0%\ntotal: (statements) 75%\n'), 75)
            with self.assertRaisesRegex(ValueError, 'missing coverage.xml'):
                coverage.measure('python', root, ['go.mod'], lambda *args: process(0), {})
            with self.assertRaisesRegex(ValueError, 'no Go module measured'):
                coverage.measure('go', root, ['a.py'], lambda *args: process(0), {})

    def test_python_coverage_follows_the_clean_analysis_tree(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            report = root / 'coverage.xml'
            for source in (root, root / 'scripts', root.parent):
                report.write_text(f'<coverage lines-valid="10" lines-covered="9"><sources>'
                                  f'<source>{source}</source></sources></coverage>')
                if source == root.parent:
                    with self.assertRaises(ValueError):
                        coverage.python_report(report, root)
                else:
                    self.assertEqual(coverage.python_report(report, root), 90)
                    self.assertEqual(coverage._xml(report).findtext('./sources/source'),
                                     source.relative_to(root).as_posix())

    def test_imported_reports_bind_to_this_head(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp, 'repo')
            snap = Path(tmp, 'src')
            head = 'a' * 40
            tracked = []

            def export(path, text):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text)
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
                path.with_name(path.name + '.factory').write_text(f'{head} {digest}\n')

            for module, hit in [('one', 9), ('two', 8)]:
                tracked.extend([f'{module}/package.json', f'{module}/build.gradle.kts'])
                tracked.extend([f'{module}/src/app.ts', f'{module}/src/main/kotlin/org/example/Thing.kt'])
                lcov = repo / module / 'coverage/lcov.info'
                export(lcov, f'SF:src/app.ts\nLF:10\nLH:{hit}\nend_of_record\n')
                jacoco = repo / module / 'build/reports/jacoco/test/jacocoTestReport.xml'
                export(jacoco, '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                       '<!DOCTYPE report PUBLIC "-//JACOCO//DTD Report 1.1//EN" "report.dtd">'
                       '<report name="app"><package name="org/example"><sourcefile name="Thing.kt">'
                       '<line nr="1" mi="0" ci="1" mb="0" cb="0"/></sourcefile></package>'
                       f'<counter type="LINE" missed="{10 - hit}" covered="{hit}"/></report>')
            imported = coverage.import_reports(repo, snap, tracked, head)
            for language in ('javascript', 'kotlin'):
                value, paths = coverage.measure(language, snap, tracked, None, imported)
                self.assertEqual(value, 80)
                self.assertEqual(len(set(paths)), 2)
                self.assertTrue(all((snap / p).is_file() for p in paths))
            self.assertIn('SF:two/src/app.ts', (snap / imported['javascript'][1]).read_text())
            for language, path in [('javascript', lcov), ('kotlin', jacoco)]:
                with self.subTest(language=language):
                    original = path.read_bytes()
                    path.unlink()
                    with self.assertRaisesRegex(ValueError, 'missing ' + language + ' module'):
                        coverage.import_reports(repo, snap / language, tracked, head)
                    path.write_bytes(original)
            # A parent manifest without source of its own needs no separate report.
            tracked.extend(['package.json', 'build.gradle.kts', 'settings.gradle.kts'])
            self.assertEqual(coverage.import_reports(repo, snap / 'nested', tracked, head), imported)
            tracked.append('one/sub/package.json')
            tracked.append('one/sub/index.ts')
            with self.assertRaisesRegex(ValueError, 'missing javascript module'):
                coverage.import_reports(repo, snap / 'sub', tracked, head)
            del tracked[-2:]
            lcov.touch()
            with self.assertRaisesRegex(ValueError, 'head and build'):
                coverage.import_reports(repo, snap / 'stale', tracked, 'b' * 40)
            lcov.write_text('SF:src/app.ts\nLF:10\nLH:10\nend_of_record\n')
            with self.assertRaisesRegex(ValueError, 'head and build'):
                coverage.import_reports(repo, snap / 'changed', tracked, head)
            export(lcov, 'SF:other/ghost.ts\nLF:50\nLH:40\nend_of_record\n')
            with self.assertRaisesRegex(ValueError, 'outside this head'):
                coverage.import_reports(repo, snap / 'ghost', tracked, head)

    def test_kover_sourcefile_and_unsafe_xml(self):
        with tempfile.TemporaryDirectory() as tmp:
            xml = Path(tmp, 'kover.xml')
            xml.write_text('<report name="Kover"><package name="org/example"><sourcefile name="T.kt"/>'
                           '</package><counter type="LINE" covered="8" missed="2"/></report>')
            self.assertEqual(coverage.artifact_sources(xml, 'kotlin'), ['org/example/T.kt'])
            self.assertEqual(coverage.xml_coverage(xml, 'kotlin'), 80)
            xml.write_text('<!DOCTYPE report [<!ENTITY x "not allowed">]><report/>')
            with self.assertRaisesRegex(ValueError, 'unsafe XML'):
                coverage.xml_coverage(xml, 'kotlin')


class ExceptionTest(unittest.TestCase):
    def registry(self, entries):
        return 'policy\n```factory-exceptions\n' + json.dumps(entries) + '\n```\n'

    def test_expired_unexplained_and_hash_identity(self):
        detail = ('subprocess', 'x')
        digest = exceptions.finding('bandit', 'B603', 'scripts/a.py', detail, {})['hash']
        valid = {'id': 'x', 'tool': 'bandit', 'rule': 'B603', 'path': 'scripts/a.py',
                 'hash': digest, 'reason': 'trusted gh command', 'expires': '2999-01-01'}
        expired = {**valid, 'expires': utc_today().isoformat()}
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


class StaticIdentityTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.path = 'scripts/a.py'
        (self.root / 'scripts').mkdir()
        self.source = self.root / self.path
        self.call = 'subprocess.run(\n    args, check=True)\n'
        self.source.write_text(self.call, encoding='utf-8')

    def scan(self, tool, spans, entries=None, message='check argv'):
        if tool == 'bandit':
            data = {'errors': [], 'metrics': {self.path: {}}, 'results': [
                {'test_id': 'B603', 'filename': self.path, 'issue_text': message,
                 'line_number': first, 'line_range': [first, last],
                 'code': f'{first - 1} context\n{first} subprocess.run(\n{last}     args, check=True)\n'}
                for first, last in spans]}
        else:
            data = {'errors': [], 'paths': {'scanned': [self.path]}, 'results': [
                {'check_id': 'p/security', 'path': self.path, 'extra': {'message': message},
                 'start': {'line': first}, 'end': {'line': last}} for first, last in spans]}
        run = lambda argv, cwd, **kw: process(1, json.dumps(data))
        with mock.patch.object(tools, 'semgrep_rules', return_value=['--config', 'rules']):
            return tools.scan(tool, self.root, [self.path], run, CFG['tool_versions'], entries or {})[1]

    def test_line_drift_preserves_only_the_same_multiline_finding(self):
        for tool, rule in [('bandit', 'B603'), ('semgrep', 'p/security')]:
            with self.subTest(tool=tool):
                self.source.write_bytes(self.call.encode())
                row, = self.scan(tool, [(1, 2)])
                key = (tool, rule, self.path, row['hash'])
                entries = {key: 'reviewed'}
                self.source.write_bytes(('# moved\n' + self.call + '# new context\n').replace('\n', '\r\n').encode())
                moved, = self.scan(tool, [(2, 3)], entries)
                self.assertEqual(moved['hash'], row['hash'])
                self.assertEqual(moved['exception'], 'reviewed')
                self.assertEqual(moved['line'], 2)
                for wrong in ((*key[:3], '0' * 64), (tool, rule, 'b.py', key[3]), (tool, 'other', *key[2:])):
                    self.assertIsNone(self.scan(tool, [(2, 3)], {wrong: 'wrong'})[0]['exception'])
                self.assertIsNone(self.scan(tool, [(2, 3)], entries, message='new risk')[0]['exception'])
                self.source.write_text(self.call.replace('args', 'other'), encoding='utf-8')
                changed, = self.scan(tool, [(1, 2)], entries)
                self.assertNotEqual(changed['hash'], row['hash'])
                self.assertIsNone(changed['exception'])

    def test_one_exception_cannot_cover_duplicate_statements(self):
        self.source.write_text(self.call * 2, encoding='utf-8')
        for tool in ('bandit', 'semgrep'):
            with self.subTest(tool=tool):
                row, = self.scan(tool, [(1, 2)])
                entries = {(tool, row['rule'], self.path, row['hash']): 'reviewed'}
                rows = self.scan(tool, [(1, 2), (3, 4)], entries)
                self.assertEqual([r['exception'] for r in rows], [None, None])

    def test_invalid_finding_span_blocks_instead_of_hashing_empty_source(self):
        for tool in ('bandit', 'semgrep'):
            for span in ((0, 1), (2, 1), (1, 99)):
                with self.subTest(tool=tool, span=span), self.assertRaises(ValueError):
                    self.scan(tool, [span])


class AdapterTest(unittest.TestCase):
    def test_both_auditors_must_account_for_each_unconditional_pin(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            manifest = 'requirements-tools.txt'
            (root / manifest).write_text('First_Pkg==1.0.0\nsecond == 2.0.0  # exact\n'
                                         'other==3.0.0; python_version < "3"\n', encoding='utf-8')
            pins = [('first-pkg', '1.0.0'), ('second', '2.0.0')]

            def scan(tool, reported, source=manifest):
                def run(argv, cwd, **kw):
                    if tool == 'osv':
                        packages = [{'package': {'name': name, 'version': version, 'ecosystem': 'PyPI'}}
                                    for name, version in reported]
                        data = {'results': [{'source': {'path': source, 'type': 'lockfile'},
                                             'packages': packages}]}
                        return process(0, json.dumps(data), f'Scanned {manifest} file and found 2 packages')
                    return process(0, json.dumps({'dependencies': [
                        {'name': name, 'version': version, 'vulns': []} for name, version in reported]}))
                return tools.scan(tool, root, [manifest], run, CFG['tool_versions'], {})

            for tool in ('osv', 'pip-audit'):
                for reported in ([], pins[:1], [pins[0], ('second', '2.1.0')]):
                    with self.subTest(tool=tool, reported=reported), self.assertRaisesRegex(RuntimeError, 'pin'):
                        scan(tool, reported)
                self.assertEqual(scan(tool, pins + [('transitive', '1.2.3')]), (0, [], {'python'}))
            with self.assertRaisesRegex(RuntimeError, 'pin'):
                scan('osv', pins, 'other/requirements-tools.txt')

    def test_pip_audit_does_not_skip_projects_beside_requirements(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / 'lib').mkdir()
            (root / 'lib/pyproject.toml').write_text('[project]\nname="lib"\ndependencies=["requests"]\n')
            (root / 'pyproject.toml').write_text('[tool.formatter]\n')
            files = ['requirements-tools.txt', 'lib/pyproject.toml', 'pyproject.toml']
            commands = list(tools.commands('pip-audit', root, files, None, CFG['tool_versions']))
            targets = {manifest: (argv, cwd) for argv, cwd, manifest in commands}
            self.assertCountEqual(targets, files[:2])
            argv, cwd = targets['lib/pyproject.toml']
            self.assertEqual((cwd / argv[-1]).resolve(), root / 'lib')
            self.assertIn('--strict', argv)
            self.assertIn('--', argv)
            with self.assertRaisesRegex(RuntimeError, 'no scanner target'):
                tools.scan('pip-audit', root, ['pyproject.toml'], None, CFG['tool_versions'], {})

    def test_trivy_and_checkov_plan(self):
        trivy = {'SchemaVersion': 2, 'ArtifactName': 'plan.json',
                 'Results': [{'Target': 'plan.json', 'Type': 'terraformplan', 'Misconfigurations': [
                     {'ID': 'Trivy-IaC', 'Status': 'FAIL', 'CauseMetadata': {}, 'Message': 'wide ingress'}]}]}
        checkov = {'check_type': 'terraform_plan', 'results': {'passed_checks': [],
                   'failed_checks': [{'check_id': 'CKV_AWS_20', 'file_path': '/plan.json',
                                                  'resource': 'bucket', 'file_line_range': [1, 2]}],
                               'parsing_errors': [], 'skipped_checks': []}, 'summary': {'failed': 1, 'passed': 0}}
        def run(argv, cwd, **kw):
            return process(1 if argv[1] == 'fs' else 0, json.dumps(checkov if argv[0] == 'checkov' else trivy))
        found = tools.scan('trivy', ROOT, ['plan.json'], run, CFG['tool_versions'], {})
        self.assertEqual(len(found[1]), 3)
        self.assertEqual({row['path'] for row in found[1]}, {'plan.json'})
        self.assertEqual(tools.scan('checkov', ROOT, ['plan.json'], lambda argv, cwd, **kw:
                           process(1, json.dumps(checkov)), CFG['tool_versions'], {})[1][0]['path'], 'plan.json')

    def test_trivy_config_accepts_no_database_flags(self):
        """Pinned Trivy v0.77.0 keeps --no-progress on fs only; config must not inherit it."""
        built = [argv for argv, _cwd, _manifest in
                 tools.commands('trivy', ROOT, ['infra/main.tf', 'infra/plan.json'],
                                lambda *a: process(0), CFG['tool_versions'])]
        configs = [c for c in built if c[1] == 'config']
        self.assertEqual(len(configs), 2)
        self.assertIn('--skip-files', configs[0])
        self.assertNotIn('--skip-files', configs[1])
        for argv in configs:
            self.assertNotIn('--no-progress', argv)
            self.assertNotIn('--show-suppressed', argv)
            self.assertIn('--include-non-failures', argv)
            self.assertIn('--ignorefile', argv)
        fs = [c for c in built if c[1] == 'fs']
        self.assertEqual(len(fs), 1)
        self.assertIn('--no-progress', fs[0])

    def test_module_evidence_is_separate_from_a_plan_artifact(self):
        files = {'infra/main.tf', 'infra/plan.json', 'other/plan.json'}
        row = {'Type': 'terraformplan', 'Target': '.', 'Misconfigurations': [{'ID': 'check', 'Status': 'PASS'}]}
        data = {'ArtifactName': 'infra/plan.json', 'Results': [row]}
        self.assertEqual(tools.inspected('trivy', ROOT, files, data, 'infra/plan.json'), set())
        with self.assertRaisesRegex(RuntimeError, 'requested plan'):
            tools.inspected('trivy', ROOT, files, data, 'other/plan.json')
        row.update(Type='terraform', Target='other')
        self.assertEqual(tools.inspected('trivy', ROOT, files, data, ''), set())
        row.update(Target='infra')
        self.assertEqual(tools.inspected('trivy', ROOT, files, data, ''), {'terraform'})

    def test_plain_yaml_and_shell_need_real_inspection(self):
        files = {'a.yml', 'b.sh'}
        self.assertEqual(tools.inspected('semgrep', ROOT, files, {'paths': {'scanned': ['outside.sh']}}, ''), set())
        self.assertEqual(tools.inspected('semgrep', ROOT, files, {'paths': {'scanned': ['b.sh']}}, ''), {'shell'})
        trivy = {'Results': [{'Type': 'yaml', 'Target': 'a.yml', 'Misconfigurations': [{'ID': 'FACTORY-YAML-001'}]}]}
        checkov = {'check_type': 'yaml', 'results': {'passed_checks': [{'file_path': '/a.yml',
                                                                       'check_id': 'CKV_FACTORY_1'}], 'failed_checks': []}}
        for name, report in [('trivy', trivy), ('checkov', checkov)]:
            self.assertEqual(tools.inspected(name, ROOT, files, report, ''), {'yaml'})
            self.assertEqual(tools.inspected(name, ROOT, files | {'missing.yaml'}, report, ''), set())
        with mock.patch.dict(os.environ, {'TFLINT_OPA_POLICY_DIR': 'untrusted'}), \
                mock.patch.object(gate.subprocess, 'run') as invoke:
            gate.run(['tflint', '--format=json'], ROOT)
            self.assertEqual(invoke.call_args.kwargs['env']['TFLINT_OPA_POLICY_DIR'], str(tools.OPA_POLICIES))

    def test_adapters_use_trusted_factory_configs(self):
        fixture = 'tests/fixtures/go_module/clamp.go'
        with mock.patch.object(tools, 'semgrep_rules', return_value=[]):
            (argv, _, _), = tools.commands('semgrep', ROOT, ['app.go', fixture], None, CFG['tool_versions'])
        self.assertEqual(argv[argv.index('--') + 1:], ['.', fixture])
        built = {}
        for tool in ('golangci', 'tflint', 'bandit', 'osv'):
            built[tool] = [argv for argv, _cwd, _manifest in
                           tools.commands(tool, ROOT, ['go/go.mod', 'infra/main.tf', 'a.py'],
                                          lambda *a: process(0), CFG['tool_versions'])]
        self.assertIn(str(ROOT / 'scripts' / 'quality.golangci.yml'), built['golangci'][0])
        self.assertIn('--show-stats=false', built['golangci'][0])
        self.assertIn('relative-path-mode: wd', tools.lint_config('golangci').read_text())
        self.assertIn(str(ROOT / 'scripts' / 'quality.tflint.hcl'), built['tflint'][0])
        self.assertIn('--ignore-nosec', built['bandit'][0])
        self.assertIn('--config=' + str(ROOT / 'scripts' / 'quality.osv.toml'), built['osv'][0])

    def test_checkov_cannot_import_home_directory_policy(self):
        with mock.patch.object(gate.subprocess, 'run') as invoke:
            gate.run(['checkov', '-d', '.'], ROOT)
            env = invoke.call_args.kwargs['env']
            self.assertEqual(env['HOME'], str(ROOT))
            self.assertEqual(env['USERPROFILE'], str(ROOT))

    def test_repository_suppression_policies_are_rejected(self):
        for name in ('.semgrepignore', 'osv-scanner.toml', '.trivyignore', '.bandit', 'pkg/.checkov.yml',
                     '.checkov.yaml', 'trivy.yaml', 'trivy.yml', 'pkg/.BANDIT',
                     '.tflint.d/policies/untrusted.rego', 'infra/.TFLINT.D/plugins/other'):
            with self.subTest(name=name):
                with mock.patch.object(tools, 'semgrep_rules', return_value=['--config', 'rules']):
                    with self.assertRaisesRegex(RuntimeError, 'suppression'):
                        list(tools.commands('semgrep', ROOT, [name], lambda *a: process(0),
                                            CFG['tool_versions']))

    def test_osv_database_failure_blocks(self):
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
        self.assertIn('go', self.govuln(good)[2])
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

    def test_sca_coverage_is_per_language(self):
        """A Go module scan proves nothing about a JS package that has no supported lockfile."""
        files = ['go/go.mod', 'go/main.go', 'web/app.js', 'web/package.json']
        def clean(argv, cwd, **kw):
            self.assertEqual(argv[-2], '-L')
            return process(0, '{"results": []}', f'Scanned {cwd / argv[-1]} file and found 1 package\n')
        def scan(run):
            return tools.scan('osv', ROOT, files, run, CFG['tool_versions'], {})[2]
        self.assertEqual(scan(clean), {'go'})
        files.append('web/package-lock.json')
        self.assertEqual(scan(clean), {'go', 'javascript'})
        files.append('unlocked/package.json')
        self.assertEqual(scan(clean), {'go'})
        with self.assertRaisesRegex(RuntimeError, 'confirm'):
            scan(lambda *a, **kw: process(0, '{"results": []}', 'Scanned go/go.mod file and found 1 package'))
        with self.assertRaisesRegex(RuntimeError, 'confirm'):
            scan(lambda *a, **kw: process(0, '{"results": []}'))

    def test_scanner_reports_not_input_suffixes_prove_targets(self):
        files = ['main.tf', 'app.yaml', 'Dockerfile', 'main.py', 'main.go']
        semgrep = {'errors': [], 'results': [], 'paths': {'scanned': ['main.py', 'untracked.go']}}
        checkov = {'check_type': 'terraform', 'summary': {'passed': 1, 'failed': 0},
                   'results': {'passed_checks': [{'file_path': '/main.tf', 'check_id': 'CKV_AWS_24'}], 'failed_checks': [],
                               'skipped_checks': [], 'parsing_errors': []}}
        trivy = {'SchemaVersion': 2, 'ArtifactName': 'src', 'Results': [
            {'Target': 'main.tf', 'Type': 'terraform', 'Misconfigurations': [{'ID': 'AWS-1', 'Status': 'PASS'}]}]}
        def scan(tool, data):
            with mock.patch.object(tools, 'semgrep_rules', return_value=[]):
                return tools.scan(tool, ROOT, files, lambda *a, **kw: process(0, json.dumps(data)),
                                  CFG['tool_versions'], {})
        self.assertEqual(scan('semgrep', semgrep)[2], {'python'})
        for name, payload in [('checkov', checkov), ('trivy', trivy)]:
            self.assertEqual(scan(name, payload), (0, [], {'terraform'}))
            files.append('plan.json')
            with self.assertRaisesRegex(RuntimeError, 'requested plan'):
                scan(name, payload)
            files.pop()
        with self.assertRaisesRegex(ValueError, 'incomplete Trivy'):
            scan('trivy', {'SchemaVersion': 2, 'ArtifactName': 'src'})
        trivy['Results'][0]['Misconfigurations'][0]['Status'] = 'EXCEPTION'
        with self.assertRaisesRegex(ValueError, 'skipped'):
            scan('trivy', trivy)
        checkov['results']['skipped_checks'].append({})
        with self.assertRaisesRegex(ValueError, 'skipped'):
            scan('checkov', checkov)

    def test_inline_waivers_are_not_registry_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            for marker in ('# trivy:ignore:AWS-0001', '# checkov:skip=CKV_AWS_24', '# tflint-ignore: aws'):
                Path(tmp, 'main.tf').write_text(marker)
                with self.assertRaisesRegex(RuntimeError, 'suppression'):
                    tools.scan('trivy', Path(tmp), ['main.tf'], None, CFG['tool_versions'], {})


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
    """The suite must never run the real gate against this repository (#53 review F3)."""

    def fixture(self, tmp):
        repo = Path(tmp, 'repo')
        (repo / 'scripts').mkdir(parents=True)
        (repo / 'tests').mkdir()
        (repo / 'requirements.txt').write_text('')
        (repo / 'scripts' / 'value.py').write_text('VALUE = 1\n')
        (repo / 'tests' / 'test_value.py').write_text('import unittest\nfrom scripts.value import VALUE\n'
                                                      'class Canary(unittest.TestCase):\n'
                                                      '    def test_value(self):\n        self.assertEqual(VALUE, 1)\n')
        git_repo(repo, 'init', '--quiet', '-b', 'canary')
        git_repo(repo, 'add', '--all')
        git_repo(repo, '-c', 'user.name=CI', '-c', 'user.email=ci@example.invalid',
                 'commit', '--quiet', '-m', 'fixture')
        return repo

    def fake(self, argv, cwd, head=None, covered=70):
        """Deterministic stand-in for every external binary a python-only tree needs."""
        tool = str(argv[0])
        if tool == 'git':
            return subprocess_run(argv, cwd)
        if tool == 'gh':
            return process(0, json.dumps({'check_runs': [{'name': 'sonar', 'head_sha': head,
                                                          'status': 'completed', 'conclusion': 'success'}],
                                          'total_count': 1}))
        if tool == 'coverage' and argv[1:2] == ['xml']:
            Path(cwd, 'coverage.xml').write_text(
                f'<coverage lines-valid="100" lines-covered="{covered}"/>')
            return process(0)
        if tool == 'coverage':
            return process(0)
        if tool == 'osv-scanner':
            return process(0, '{"results": []}', 'Scanned requirements.txt file and found 1 package')
        if tool == 'pip-audit':
            return process(0, json.dumps({'dependencies': []}))
        return process(0, json.dumps({'errors': [], 'results': [], 'metrics': {'scripts/value.py': {}},
                                      'paths': {'scanned': ['scripts/value.py', 'web/app.js']}}))

    def run_cli(self, repo, argv, head=None, covered=70):
        out = Path(repo.parent, 'report.json')
        stdout = io.StringIO()
        with mock.patch.object(gate, 'run', lambda a, c, **kw: self.fake(a, c, head, covered)), \
                mock.patch.object(gate.quality_tools, 'semgrep_rules', lambda run, pin: ['--config', 'rules']):
            with contextlib.redirect_stdout(stdout):
                code = gate.main(argv + ['--json-out', str(out)])
        return code, json.loads(out.read_text()), stdout.getvalue()

    def test_partial_run_measures_nothing_and_prints_no_receipt(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.fixture(tmp)
            def runner(argv, cwd, **kw):
                if argv[0] == 'coverage':
                    raise AssertionError('a diagnostic --only run must not measure coverage')
                return self.fake(argv, cwd)
            out = Path(tmp, 'partial.json')
            stdout = io.StringIO()
            with mock.patch.object(gate, 'run', runner), mock.patch.object(
                    gate.quality_tools, 'semgrep_rules', lambda run, pin: ['--config', 'rules']):
                with contextlib.redirect_stdout(stdout):
                    code = gate.main(['--repo-path', str(repo), '--only', 'bandit', '--json-out', str(out)])
            data = json.loads(out.read_text())
            self.assertTrue(data['partial'])
            self.assertEqual(data['coverage'], {})
            self.assertTrue(stdout.getvalue().startswith('Diagnostic:'))
            self.assertFalse(stdout.getvalue().startswith('Factory quality:'))
            self.assertEqual(code, 0)

    def test_cli_fails_below_coverage_threshold_without_missing_tools(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.fixture(tmp)
            code, data, text = self.run_cli(repo, ['--repo-path', str(repo), '--key', 'owner/repo#1'],
                                            head_of(repo))
            self.assertEqual(code, 1, f'blockers={data["blockers"]}')
            self.assertEqual(data['status'], 'fail')
            self.assertEqual(data['blockers'], [])
            self.assertIn('python coverage below 80%', data['failures'])
            self.assertEqual(data['coverage'], {'python': 70.0})
            self.assertTrue(text.startswith('Factory quality: fail'))

    def test_cli_passes_a_clean_python_fixture(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.fixture(tmp)
            code, data, text = self.run_cli(repo, ['--repo-path', str(repo), '--key', 'owner/repo#1'],
                                            head_of(repo), covered=95)
            self.assertEqual(code, 0, f'blockers={data["blockers"]}')
            self.assertEqual(data['status'], 'ok')
            self.assertTrue(text.startswith('Factory quality: ok N='))
            self.assertIn('python=95.0', text)

    def test_unscanned_language_blocks_instead_of_duplicating_a_green_row(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.fixture(tmp)
            (repo / 'web').mkdir()
            (repo / 'web' / 'package.json').write_text('{"name":"canary"}\n')
            (repo / 'web' / 'app.js').write_text('export const x = 1\n')
            git_repo(repo, 'add', '--all')
            git_repo(repo, '-c', 'user.name=CI', '-c', 'user.email=ci@example.invalid',
                     'commit', '--quiet', '--amend', '-m', 'fixture')
            code, data, _ = self.run_cli(repo, ['--repo-path', str(repo), '--key', 'owner/repo#1'],
                                         head_of(repo), covered=95)
            self.assertEqual(code, 2)
            self.assertIn('javascript', data['languages'])
            self.assertIn('osv: no javascript targets', data['blockers'])
            self.assertEqual({row['language']: row['status'] for row in data['tools'] if row['tool'] == 'osv'},
                             {'javascript': 'blocked', 'python': 'pass'})

    def test_scan_tree_drift_blocks_sonar_analysis(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = dict(key='owner/repo#1', head='a' * 40, languages=['python'], coverage={},
                          coverage_paths={}, tools=[], exceptions=[], issues=0, findings=[],
                          blockers=[], failures=[], partial=False)
            names = []

            def git(root, *args):
                if args[0] == 'status':
                    return ' M scripts/value.py'
                if args[0] == 'rev-parse':
                    return report['head']
                return ''

            def check(name, *args, **kw):
                names.append(name)
                return {'tool': name, 'mode': 'local', 'exit_code': 0, 'findings': 0,
                        'status': 'pass', 'covers': ['python']}
            with mock.patch.object(gate, 'git', git), mock.patch.object(gate, 'check_tool', check), \
                    mock.patch.object(gate, 'snapshot', return_value=['scripts/value.py']), \
                    mock.patch.object(gate.quality_coverage, 'measure', lambda *args, **kw: (95.0, ['coverage.xml'])), \
                    mock.patch.object(gate.quality_coverage, 'import_reports', lambda *args, **kw: {}):
                gate.evaluate(Path(tmp), Path(tmp), ['scripts/value.py'], CFG, None, report)
            self.assertIn('scan tree changed during analysis', report['blockers'])
            self.assertNotIn('sonar', names)

    def test_local_sonar_never_uses_build_checkout_or_generated_settings(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.fixture(tmp)
            old = head_of(repo)
            (repo / 'changed.py').write_text('VERSION = 2\n')
            git_repo(repo, 'add', '--all')
            git_repo(repo, '-c', 'user.name=CI', '-c', 'user.email=ci@example.invalid', 'commit', '-qm', 'next')
            head = head_of(repo)
            for move in (False, True):
                build = Path(tmp, str(move), 'src')
                build.parent.mkdir()
                files = gate.snapshot(repo, head, build)
                report = dict(head=head, coverage={}, coverage_paths={}, tools=[], exceptions=[],
                              findings=[], blockers=[], failures=[])
                seen = []

                def generate(*args):
                    (build / 'sonar-project.properties').write_text('sonar.sources=missing')
                    if move:
                        git_repo(build, 'checkout', '-q', '--detach', old)
                    (build / 'coverage.xml').write_bytes(b'<coverage lines-valid="2" lines-covered="2"/>')
                    return 100, ['coverage.xml']

                def check(name, root, *args, **kwargs):
                    if name == 'sonar':
                        seen.append(head_of(root))
                        self.assertNotEqual(root, build)
                        self.assertFalse((root / 'sonar-project.properties').exists())
                        self.assertEqual((root / 'coverage.xml').read_bytes(), (build / 'coverage.xml').read_bytes())
                    return dict(tool=name, mode='local', status='pass', covers=['python'], findings=0)

                with mock.patch.object(gate.quality_coverage, 'measure', generate), \
                        mock.patch.object(gate, 'check_tool', check):
                    gate.evaluate(repo, build, files, CFG, None, report)
                self.assertEqual(seen, [] if move else [head])
                self.assertEqual(bool(report['blockers']), move)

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
            if argv[0] == 'gh':
                return process(0, json.dumps({'check_runs': [{'name': 'sonar', 'head_sha': git_head(),
                                                              'status': 'completed', 'conclusion': 'success'}],
                                              'total_count': 1}))
            raise AssertionError(argv)
        with mock.patch.object(gate, 'run', fake_run):
            row = gate.check_tool('sonar', ROOT, ['a.py'], CFG, {}, {'key': 'owner/repo#1',
                                                                    'head': git_head(), 'languages': ['python'],
                                                                    'findings': [], 'tools': [], 'coverage_paths': {}})
        self.assertEqual(row['status'], 'pass')
        self.assertEqual(calls[-1][0], 'gh')

    def test_report_lives_in_the_control_plane_runs_directory(self):
        """A worktree-local report would make cleanup reject every finished item (#53 review F19)."""
        hygiene = load('file_hygiene')
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.fixture(tmp)
            control = Path(tmp, 'control')
            (control / 'runs').mkdir(parents=True)
            (control / 'config.yaml').write_text((ROOT / 'config.yaml').read_text(encoding='utf-8'))
            safe = re.sub(r'[^A-Za-z0-9._-]', '-', 'owner/repo#1')
            with mock.patch.dict(os.environ, {'FACTORY_REPO': str(control),
                                             'FACTORY_CONFIG': str(control / 'config.yaml'),
                                             'FACTORY_LEDGER': str(control / 'ledger.json'),
                                             'FACTORY_PROGRESS': str(control / 'progress.jsonl')}), \
                    mock.patch.object(gate, 'run', lambda a, c, **kw: self.fake(a, c)), \
                    mock.patch.object(gate.quality_tools, 'semgrep_rules', lambda run, pin: ['--config', 'rules']):
                stdout = io.StringIO()
                with contextlib.redirect_stdout(stdout):
                    code = gate.main(['--repo-path', str(repo), '--key', 'owner/repo#1', '--only', 'bandit'])
            self.assertEqual(code, 0, f'blockers={json.loads((control / "runs" / f"{safe}-quality-1.json").read_text())["blockers"]}')
            self.assertEqual([p.name for p in (control / 'runs').iterdir()], [f'{safe}-quality-1.json'])
            self.assertFalse((Path(repo) / 'runs').exists())
            owned = list(hygiene.scratch_files({'runs': control / 'runs', 'state': control}, safe))
            self.assertEqual([p.name for p in owned], [f'{safe}-quality-1.json'])


def git_head():
    return subprocess_head()


def subprocess_head():
    import subprocess
    return subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip()


if __name__ == '__main__':
    unittest.main()
