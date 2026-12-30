"""Opt-in integration tests. Never download or install tools during discovery."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import zipfile

from tests.test_quality_gate import CFG, ROOT, exceptions, gate, tools
from tests.test_quality_provisioning import measured_conditions, setup, sonar
from tests import quality_fixtures
from tests.quality_fixtures import expect


class CanaryEvidenceTest(unittest.TestCase):
    def test_pip_audit_resolves_bootstrap_packages_without_changing_other_commands(self):
        with mock.patch.dict(os.environ, {'PIP_IGNORE_INSTALLED': '0'}), \
                mock.patch.object(gate.subprocess, 'run') as invoke:
            gate.run(['pip-audit', '-r', 'requirements-tools.txt'], ROOT)
            self.assertEqual(invoke.call_args.kwargs['env']['PIP_IGNORE_INSTALLED'], '1')
            gate.run(['python', '-m', 'unittest'], ROOT)
            self.assertNotIn('PIP_IGNORE_INSTALLED', invoke.call_args.kwargs['env'])

    def test_shell_and_yaml_evidence_is_scanner_specific(self):
        self.assertEqual(CFG['tools']['shell'], ['semgrep'])
        self.assertEqual(set(CFG['tools']['yaml']), {'semgrep', 'trivy', 'sonar'})
        for language in ('dockerfile', 'terraform'):
            self.assertIn('trivy', CFG['tools'][language])
        files = ['build.sh', 'project.yaml', 'deployment.yml']
        semgrep = {'paths': {'scanned': ['build.sh', 'project.yaml']}}
        self.assertEqual(tools.inspected('semgrep', ROOT, files, semgrep, ''), {'shell'})
        semgrep['paths']['scanned'].append('deployment.yml')
        self.assertEqual(tools.inspected('semgrep', ROOT, files, semgrep, ''), {'shell', 'yaml'})

        def result(kind, target, rule='A'):
            return dict(Type=kind, Target=target, Misconfigurations=[{'ID': rule, 'Status': 'PASS'}])

        trivy = {'Results': [result('shell', 'build.sh'), result('yaml', 'project.yaml'),
                             result('kubernetes', 'deployment.yml')]}
        self.assertEqual(tools.inspected('trivy', ROOT, files, trivy, ''), set())
        trivy['Results'].append(result('yaml', 'project.yaml', 'FACTORY-YAML-001'))
        self.assertEqual(tools.inspected('trivy', ROOT, files, trivy, ''), {'yaml'})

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
                       dict(path='plan.json'), dict(exception='waived'), dict(tool='tflint')):
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                expect([dict(row, **change)], *args)
        with self.assertRaises(RuntimeError):
            expect([row], *args, present=False)

    def test_gosec_rule_survives_the_adapter(self):
        issue = {'FromLinter': 'gosec', 'Text': 'G302: Expect file permissions to be restricted',
                 'Pos': {'Line': 7, 'Filename': 'negative.go'}}
        result, = tools.parse('golangci', {'Issues': [issue]}, '')
        self.assertEqual(result[:2], ('gosec/G302', 'negative.go'))
        (argv, folder, _), = tools.commands('golangci', ROOT, ['pkg/go.mod'], None, {})
        self.assertIn('--show-stats=false', argv)
        self.assertEqual(folder, ROOT / 'pkg')
        self.assertIn('relative-path-mode: wd', tools.lint_config('golangci').read_text())

    def test_semgrep_explicitly_scans_go_fixtures_and_still_scans_tree(self):
        target = 'tests/fixtures/go_module/clamp.go'
        with mock.patch.object(tools, 'semgrep_rules', return_value=[]):
            (argv, _, _), = tools.commands('semgrep', ROOT, [target, 'app.go'], None, CFG['tool_versions'])
        self.assertEqual(argv[:3], ['osemgrep', 'scan', '--experimental'])
        self.assertIn('--strict', argv)
        self.assertEqual(argv[argv.index('--') + 1:], ['.', target])

    def test_native_semgrep_extraction_omits_python_launcher(self):
        prefix = 'semgrep-1.data/purelib/semgrep/'
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp, 'native')
            with zipfile.ZipFile(Path(tmp, 'semgrep.whl'), 'w') as archive:
                archive.writestr(prefix + 'bin/semgrep-core.exe', b'cli')
                archive.writestr(prefix + 'bin/libcurl.dll', b'lib')
                archive.writestr(prefix + 'cli.py', b'launcher')
                setup.extract_semgrep(archive, '1', dest)
            self.assertEqual({p.name: p.read_bytes() for p in dest.iterdir()},
                             {'osemgrep.exe': b'cli', 'libcurl.dll': b'lib'})

    def test_semgrep_timeout_blocks_even_if_native_exit_is_zero(self):
        partial = subprocess.CompletedProcess([], 0, '{}', 'Fixpoint timeout while performing taint analysis')
        with mock.patch.object(tools, 'semgrep_rules', return_value=[]), \
                self.assertRaisesRegex(RuntimeError, 'Semgrep analysis timed out'):
            tools.scan('semgrep', ROOT, ['app.py'], mock.Mock(return_value=partial), CFG['tool_versions'], {})

    def test_govulncheck_unreachable_database_probe_is_blocked(self):
        error = 'creating client: unrecognized vulndb format; see https://go.dev/security/vuln/database'
        failed = subprocess.CompletedProcess([], 1, '', error)
        with self.assertRaisesRegex(RuntimeError, 'database or network unavailable'):
            tools.scan('govulncheck', ROOT, ['go.mod'], mock.Mock(return_value=failed), {}, {})

    def test_trivy_module_directory_and_plan_require_distinct_evidence(self):
        plan = 'infra/plan.json'
        files = ['infra/main.tf', plan, 'other/plan.json']
        commands = list(tools.commands('trivy', ROOT, files, None, {}))
        source = commands[0][0]
        self.assertEqual([source[i + 1] for i, arg in enumerate(source) if arg == '--skip-files'], files[1:])
        self.assertEqual([manifest for _, _, manifest in commands if manifest], files[1:])

        row = dict(Type='terraform', Target='infra', Misconfigurations=[{'ID': 'AWS-0132', 'Status': 'PASS'}])
        report = dict(ArtifactName='.', Results=[row])
        self.assertEqual(tools.inspected('trivy', ROOT, files, report, ''), {'terraform'})
        row.update(Target='other')
        self.assertEqual(tools.inspected('trivy', ROOT, files, report, ''), set())
        row.update(Type='terraformplan', Target='.')
        for artifact in ('.', 'other/plan.json', 'plan.json'):
            with self.subTest(artifact=artifact), self.assertRaisesRegex(RuntimeError, 'requested plan'):
                tools.inspected('trivy', ROOT, files, dict(report, ArtifactName=artifact), plan)
        report.update(ArtifactName=plan)
        self.assertEqual(tools.inspected('trivy', ROOT, files, report, plan), set())
        self.assertEqual(tools.inspected('trivy', ROOT, files, report, ''), set())


class ScannerIntegrationTest(unittest.TestCase):
    @unittest.skipUnless(os.environ.get('FACTORY_TEST_COVERAGE'), 'requires the pinned coverage module')
    def test_sonar_canary_generates_real_poor_and_good_overall_coverage(self):
        # Exercise the actual sample and test commands independently of the
        # service. The simulated transport here does not establish a Sonar pass.
        env = gate.quality_env.build()
        if os.environ.get('PYTHONPATH'):
            env['PYTHONPATH'] = os.environ['PYTHONPATH']
        measured = []

        def run(argv, cwd):
            return subprocess.run(argv, cwd=cwd, env=env, check=True, capture_output=True, timeout=60)

        def observe(server, token, tree, sha, project, options):
            report = tree / 'coverage.xml'
            xml = gate.quality_coverage._xml(report)
            self.assertEqual(xml.get('version'), CFG['tool_versions']['coverage'])
            value = gate.quality_coverage.xml_coverage(report, 'python')
            measured.append(value)
            status = 'OK' if value >= CFG['coverage_min'] else 'ERROR'
            rows = measured_conditions(sonar.conditions(CFG, True), coverage=value)
            next(r for r in rows if r['metricKey'] == 'coverage')['status'] = status
            return 'A1', {'status': status, 'conditions': rows, 'ignoredConditions': False}

        with mock.patch.object(sonar, 'command', run), mock.patch.object(sonar, 'scan', observe):
            sonar.coverage_canary(mock.Mock(), 'test', 'canary', CFG, 'head')
        self.assertEqual(measured, [75, 100])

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
            with mock.patch.dict(os.environ, {'FACTORY_COVERAGE_DIR': str(build)}):
                _, hits = sonar.ci_reports(build, tree, CFG['coverage_min'], tracked, 'a' * 40)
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
        version = gate.run(['osemgrep', '--experimental', '--version'], ROOT)
        self.assertIn(CFG['tool_versions']['semgrep'], version.stdout + version.stderr)
        registry = exceptions.registry((ROOT / CFG['exceptions_path']).read_text(encoding='utf-8'))
        files = gate.git(ROOT, 'ls-files', '-z').split('\0')[:-1]
        _, rows, inspected = tools.scan('semgrep', ROOT, files, gate.run, CFG['tool_versions'], registry)
        self.assertLessEqual({'go', 'python', 'yaml'}, inspected)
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
