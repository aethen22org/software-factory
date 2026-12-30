"""Opt-in integration tests. Never download or install tools during discovery."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from tests.test_quality_gate import CFG, ROOT, exceptions, gate, tools
from tests.test_quality_provisioning import measured_conditions, sonar
from tests import quality_fixtures
from tests.quality_fixtures import expect


class CanaryEvidenceTest(unittest.TestCase):
    def test_python_canary_needs_the_expected_advisory_from_both_scanners(self):
        findings = [dict(tool=tool, path='requirements.txt', rule='PYSEC-2018-28', exception=None)
                    for tool in ('osv', 'pip-audit')]
        for missing in ('osv', 'pip-audit', None):
            rows = [dict(row, rule='unrelated') if row['tool'] == missing else row for row in findings]
            with self.subTest(missing=missing), tempfile.TemporaryDirectory() as tmp, \
                    mock.patch.object(quality_fixtures, 'verify', return_value=rows), mock.patch('builtins.print'):
                root = Path(tmp)
                shutil.copyfile(ROOT / 'tests/fixtures/python/vulnerable.txt', root / 'vulnerable.txt')
                if missing:
                    with self.assertRaisesRegex(RuntimeError, 'PYSEC-2018-28'):
                        quality_fixtures.python(root)
                else:
                    quality_fixtures.python(root)

    def test_exact_rule_and_resource_not_just_any_failure(self):
        row = dict(tool='trivy', rule='AVD-AWS-0107', resource='aws_security_group.wide',
                   path='negative.tf', exception=None)
        args = ('trivy', 'AWS-0107', 'negative.tf', 'aws_security_group.wide')
        expect([row], *args)
        for change in (dict(rule='AWS-0088'), dict(resource='aws_security_group.other'),
                       dict(path='plan.json'), dict(exception='waived'), dict(tool='checkov')):
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                expect([dict(row, **change)], *args)
        with self.assertRaises(RuntimeError):
            expect([row], *args, present=False)

    def test_gosec_rule_survives_the_adapter(self):
        issue = {'FromLinter': 'gosec', 'Text': 'G302: Expect file permissions to be restricted',
                 'Pos': {'Line': 7, 'Filename': 'negative.go'}}
        result, = tools.parse('golangci', {'Issues': [issue]}, '')
        self.assertEqual(result[:2], ('gosec/G302', 'negative.go'))


class ScannerIntegrationTest(unittest.TestCase):
    @unittest.skipUnless(os.environ.get('FACTORY_TEST_COVERAGE'), 'requires the pinned coverage module')
    def test_sonar_canary_generates_real_poor_and_good_new_line_coverage(self):
        # Exercise the actual sample and test commands independently of the
        # service. The simulated transport here does not establish a Sonar pass.
        env = gate.quality_env.build()
        if os.environ.get('PYTHONPATH'):
            env['PYTHONPATH'] = os.environ['PYTHONPATH']
        measured = []

        def run(argv, cwd):
            return subprocess.run(argv, cwd=cwd, env=env, check=True, capture_output=True, timeout=60)

        def observe(server, token, tree, sha, project, options):
            source = (tree / 'sample.py').read_text().splitlines()
            if sha == 'base':
                self.assertNotIn('def double(value):', source)
                return
            report = tree / 'coverage.xml'
            xml = gate.quality_coverage._xml(report)
            self.assertEqual(xml.get('version'), CFG['tool_versions']['coverage'])
            lines = xml.findall('.//class[@filename="sample.py"]/lines/line')
            new = [line for line in lines if int(line.get('number')) > source.index('def double(value):')]
            value = gate.quality_coverage.percent(sum(int(line.get('hits')) > 0 for line in new), len(new))
            overall = gate.quality_coverage.xml_coverage(report, 'python')
            self.assertGreaterEqual(overall, CFG['coverage_min'])
            measured.append(value)
            status = 'OK' if value >= CFG['new_code_coverage_min'] else 'ERROR'
            rows = measured_conditions(sonar.conditions(CFG, True), coverage=overall, new_coverage=value)
            next(r for r in rows if r['metricKey'] == 'new_coverage')['status'] = status
            return 'A1', {'status': status, 'period': {'mode': 'PREVIOUS_VERSION', 'date': '2026-01-01T00:00:00Z'},
                          'conditions': rows, 'ignoredConditions': False}

        with mock.patch.object(sonar, 'command', run), mock.patch.object(sonar, 'scan', observe):
            sonar.coverage_canary(mock.Mock(), 'test', 'canary', CFG, 'base', 'head')
        self.assertEqual(measured, [50, 100])

    @unittest.skipUnless(os.environ.get('FACTORY_TEST_COVERAGE') and shutil.which('go'), 'requires coverage and Go')
    def test_native_reports_map_to_snapshot_sources(self):
        with tempfile.TemporaryDirectory() as tmp:
            build, tree = Path(tmp, 'build').resolve(), Path(tmp, 'tree').resolve()
            module = Path('tests/fixtures/go_module')
            (build / 'scripts').mkdir(parents=True)
            (build / 'scripts/app.py').write_text('value = 1\n')
            shutil.copytree(ROOT / module, build / module, ignore=shutil.ignore_patterns('coverage.out'))
            shutil.copytree(build, tree)
            tracked = {p.relative_to(tree).as_posix() for p in tree.rglob('*') if p.is_file()}
            sonar.command(['coverage', 'run', '--source=scripts', 'scripts/app.py'], build)
            sonar.command(['coverage', 'xml', '--include=scripts/*'], build)
            sonar.command(['go', 'test', '-coverprofile=coverage.out', './...'], build / module)
            _, hits = sonar.ci_reports(build, tree, CFG['coverage_min'], tracked)
            self.assertEqual(hits, {'scripts/app.py', 'tests/fixtures/go_module/clamp.go'})

    @unittest.skipUnless(os.environ.get('FACTORY_TEST_OSV'), 'set FACTORY_TEST_OSV to the OSV executable')
    def test_real_osv_clean_vulnerable_and_mixed_tree(self):
        exe = str(Path(os.environ['FACTORY_TEST_OSV']).resolve(strict=True))
        version = gate.run([exe, '--version'], ROOT)
        self.assertIn(CFG['tool_versions']['osv-scanner'], version.stdout + version.stderr)

        def run(argv, cwd, **kw):
            return gate.run([exe, *argv[1:]], cwd, **kw)

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp).resolve()
            fixture = ROOT / 'tests/fixtures/go_module'
            shutil.copyfile(fixture / 'go.mod', repo / 'go.mod')
            # OSV runs govulncheck on vulnerable modules when Go is available.
            # A manifest without a package causes an incomplete scan on Linux.
            shutil.copyfile(fixture / 'clamp.go', repo / 'clamp.go')
            files = ['go.mod', 'clamp.go']
            self.assertEqual(tools.scan('osv', repo, files, run, {}, {}), (0, [], {'go'}))
            (repo / 'web').mkdir()
            (repo / 'web/package.json').write_text('{"name":"test"}')
            (repo / 'web/app.js').write_text('export const x = 1;')
            files.extend(['web/package.json', 'web/app.js'])
            self.assertEqual(tools.scan('osv', repo, files, run, {}, {})[2], {'go'})
            shutil.copyfile(fixture / 'vulnerable.mod.txt', repo / 'go.mod')
            shutil.copyfile(ROOT / 'tests/fixtures/python/vulnerable.txt', repo / 'requirements.txt')
            files.append('requirements.txt')
            code, rows, inspected = tools.scan('osv', repo, files, run, {}, {})
            self.assertEqual(code, 1)
            self.assertEqual(inspected, {'go', 'python'})
            self.assertEqual({row['path'] for row in rows}, {'go.mod', 'requirements.txt'})
            self.assertIn('GO-2022-1059', {row['rule'] for row in rows})
            expect(rows, 'osv', 'PYSEC-2018-28', 'requirements.txt')

    @unittest.skipUnless(os.environ.get('FACTORY_TEST_SEMGREP'), 'requires Semgrep and the pinned rules')
    def test_real_semgrep_matches_the_current_registry(self):
        version = gate.run(['semgrep', '--version'], ROOT)
        self.assertIn(CFG['tool_versions']['semgrep'], version.stdout + version.stderr)
        registry = exceptions.registry((ROOT / CFG['exceptions_path']).read_text(encoding='utf-8'))
        files = gate.git(ROOT, 'ls-files', '-z').split('\0')[:-1]
        _, rows, inspected = tools.scan('semgrep', ROOT, files, gate.run, CFG['tool_versions'], registry)
        self.assertTrue({'go', 'python', 'yaml'} <= inspected)
        self.assertCountEqual([row['exception'] for row in rows],
                              [value for key, value in registry.items() if key[0] == 'semgrep'])

    @unittest.skipUnless(os.environ.get('FACTORY_TEST_BANDIT'), 'requires the pinned Bandit module')
    def test_real_bandit_matches_the_current_registry(self):
        def run(argv, cwd, **kw):
            env = gate.quality_env.build()
            if os.environ.get('PYTHONPATH'):
                env['PYTHONPATH'] = os.environ['PYTHONPATH']
            return subprocess.run([sys.executable, '-m', 'bandit', *argv[1:]], cwd=cwd,
                                  env=env, capture_output=True, encoding='utf-8', timeout=120, **kw)

        version = run(['bandit', '--version'], ROOT, check=True)
        self.assertIn(CFG['tool_versions']['bandit'], version.stdout + version.stderr)
        registry = exceptions.registry((ROOT / CFG['exceptions_path']).read_text(encoding='utf-8'))
        files = gate.git(ROOT, 'ls-files', '-z').split('\0')[:-1]
        code, rows, inspected = tools.scan('bandit', ROOT, files, run, CFG['tool_versions'], registry)
        self.assertEqual(inspected, {'python'})
        remaining = [row for row in rows if not row['exception']]
        for row in remaining:
            print(row['path'], row.get('line'), row['rule'], row['hash'])
        self.assertEqual(len(remaining), 0, 'unregistered Bandit results')
        self.assertCountEqual([row['exception'] for row in rows],
                              [value for key, value in registry.items() if key[0] == 'bandit'])
        self.assertEqual(code, int(bool(rows)))
