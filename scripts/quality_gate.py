#!/usr/bin/env python3
"""Run the quality contract against a disposable checkout, never the monitor's working tree."""
import argparse
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import factory_config
import quality_coverage
import quality_env
import quality_tools
from quality_exceptions import registry
from quality_policy import detect_languages, policy, required_tools

HERE = Path(__file__).resolve().parent
FAILURES = (OSError, RuntimeError, subprocess.SubprocessError, ValueError, TypeError,
            KeyError, IndexError, AttributeError)


def run(argv, cwd, check=True):
    # Do not expose the worker's credentials to a project's tests or scanners. Tools
    # receive the OS/toolchain environment, not the factory's tokens or live locations.
    extra = {}
    if argv[0] == 'tflint':
        extra['TFLINT_OPA_POLICY_DIR'] = str(quality_tools.OPA_POLICIES)
    elif argv[0] == 'pip-audit':
        # Include dependencies already installed in pip-audit's resolver venv,
        # including pip itself, in its dry-run inventory.
        extra['PIP_IGNORE_INSTALLED'] = '1'
    return subprocess.run(argv, cwd=cwd, env=quality_env.build(extra), stdin=subprocess.DEVNULL,
                          capture_output=True, encoding='utf-8', timeout=1800, check=check)


def git(root, *args):
    return run(['git', *args], root).stdout.rstrip('\r\n')


def snapshot(repo, head, root):
    if not re.fullmatch('[a-f0-9]{40}', head) or git(repo, 'rev-parse', 'HEAD') != head:
        raise RuntimeError('requested head is not the checkout tip')
    git(repo, 'clone', '--quiet', '--no-checkout', '--no-hardlinks', '--', str(repo), str(root))
    git(root, 'checkout', '--quiet', '--detach', head)
    files = git(root, 'ls-files', '-z').split('\0')[:-1]
    if any((root / p).is_symlink() or not (root / p).is_file() for p in files):
        raise RuntimeError('unsupported link or unmaterialized tracked file')
    return files


def sonar_ci(repo, key, head):
    target = key.partition('#')[0]
    if not re.fullmatch(r'[\w-]+/[\w.-]+', target):
        raise RuntimeError('CI needs a repository item key')
    endpoint = f'repos/{target}/commits/{head}/check-runs?check_name=sonar&filter=latest'
    data = json.loads(run(['gh', 'api', endpoint], repo).stdout)
    rows = data['check_runs']
    if not rows or len(rows) != data['total_count'] or not all(
            row['name'] == 'sonar' and row['head_sha'] == head and row['status'] == 'completed'
            for row in rows):
        raise RuntimeError('no completed sonar job on this head')
    if any(row['conclusion'] != 'success' for row in rows):
        raise Rejected('sonar job not green')


class Rejected(Exception):
    """The scanner ran, but its quality gate is red."""


def reason(exc):
    # Never include argv, stdout/stderr, paths or untrusted scanner messages in a receipt.
    if isinstance(exc, FileNotFoundError):
        return 'missing tool or artifact'
    if isinstance(exc, subprocess.CalledProcessError):
        return f'command exited {exc.returncode}'
    if isinstance(exc, RuntimeError):
        return str(exc)
    return type(exc).__name__


def check_tool(name, root, files, q, entries, report):
    ci = name == 'sonar' and not q['sonar_url']
    row = {'tool': name, 'mode': 'ci' if ci else 'local', 'exit_code': None,
           'findings': 0, 'status': 'blocked', 'covers': []}
    try:
        if ci:
            sonar_ci(root, report['key'], report['head'])
            row.update(covers=sorted(report['languages']))
        elif name == 'sonar':
            from quality_sonar import analyze
            if not analyze(root, report['head'], q, report['languages'],
                           coverage_paths=report['coverage_paths']):
                raise Rejected('SonarQube gate failed')
            row.update(covers=sorted(report['languages']))
        else:
            return _scan(row, root, files, q, entries, report)
        row.update(status='pass', exit_code=row['exit_code'] or 0)
    except Rejected as exc:
        row.update(status='fail', reason=str(exc))
        if row['exit_code'] is None:
            row.update(exit_code=1, findings=1)
    except FAILURES as exc:
        row.update(reason=reason(exc), exit_code=getattr(exc, 'returncode', None))
    return row


def _scan(row, root, files, q, entries, report):
    code, findings, langs = quality_tools.scan(row['tool'], root, files, run, q['tool_versions'], entries)
    report['findings'].extend(findings)
    count = sum(not f['exception'] for f in findings)
    row.update(exit_code=code, covers=sorted(langs), findings=count, status='pass')
    if count:
        row.update(status='fail', reason='counted findings')
    elif findings:
        row['status'] = 'exempt'
    return row


def _capture_reports(root, paths, files, generated):
    for relative in paths:
        source = root / relative
        if (source.resolve() != source or relative in files or ',' in relative
                or not source.is_file()):
            raise RuntimeError('invalid generated coverage path')
        generated[relative] = source.read_bytes()


def measure(root, files, report, q, languages, imported=None):
    """Capture generated reports before running another project's tests."""
    generated = {}
    for language in languages:
        if language in q['iac_no_coverage']:
            report['coverage'][language] = 'exempt'
            continue
        try:
            value, paths = quality_coverage.measure(language, root, files, run, imported or {})
            if imported is None:
                _capture_reports(root, paths, files, generated)
            report['coverage'][language] = value
            report['coverage_paths'][language] = paths
            if value < q['coverage_min']:
                report['failures'].append(f'{language} coverage below {q["coverage_min"]}%')
        except FAILURES as exc:
            report['coverage'][language] = None
            report['blockers'].append(f'{language} coverage: {reason(exc)}')
    return generated


def evaluate(repo, root, files, q, only, report):
    report['languages'] = sorted(detect_languages(files))
    path = q['exceptions_path']
    entries = registry(git(root, 'show', report['head'] + ':' + path)) if path in files else {}
    selected = required_tools(q, report['languages'])
    report["partial"] = only is not None
    if only == {'security'}:
        selected.discard('sonar')
    elif only:
        if only - selected:
            raise RuntimeError('unknown or inapplicable --only tool')
        selected = only
    # Scan before tests can create, rewrite or hide files. Share one tool invocation
    # across languages; keep a row per language but count each finding only once.
    rows = {name: check_tool(name, root, files, q, entries, report)
            for name in sorted(selected - {'sonar'})}
    if not report['partial'] or 'sonar' in selected:
        _coverage_and_sonar(repo, root, files, q, report, rows, selected, entries)
    _summarize(report, q, rows)
    if git(repo, 'rev-parse', 'HEAD') != report['head']:
        report['blockers'].append('head changed during analysis')


def _coverage_and_sonar(repo, root, files, q, report, rows, selected, entries):
    partial = report['partial']
    # Never run the credentialed scanner in a build's checkout. Even a clean git
    # status can hide an ignored sonar-project.properties or a different commit.
    imports = {'javascript', 'kotlin'} & set(report['languages'])
    if not partial:
        generated = measure(root, files, report, q, sorted(set(report['languages']) - imports))
    clean = root.parent / 'analysis'
    if snapshot(repo, report['head'], clean) != files or (clean / quality_coverage.IMPORT_DIR).exists():
        raise RuntimeError('unexpected analysis tree')
    if not partial:
        for relative, data in generated.items():
            with (clean / relative).open('xb') as target:
                target.write(data)
        if imports:
            imported = quality_coverage.import_reports(repo, clean, files, report['head'])
            measure(clean, files, report, q, sorted(imports), imported)
    if 'sonar' in selected:
        if (git(root, 'rev-parse', 'HEAD') != report['head']
                or git(root, 'status', '--porcelain', '--untracked-files=no')):
            report['blockers'].append('scan tree changed during analysis')
        else:
            rows['sonar'] = check_tool('sonar', clean, files, q, entries, report)


def _record_tool(report, lang, name, row):
    # A repo-wide pass does not prove that the scanner inspected this language.
    if name != 'sonar' and row['status'] in ('pass', 'exempt') and lang not in row['covers']:
        report['blockers'].append(f'{name}: no {lang} targets')
        row = dict(row, status='blocked', findings=0, reason=f'{name} scanned no {lang} targets')
    report['tools'].append(dict(row, language=lang))


def _summarize(report, q, rows):
    for lang in report['languages']:
        for name in q['tools'][lang]:
            if name in rows:
                _record_tool(report, lang, name, rows[name])
    if 'sonar' in rows and rows['sonar']['mode'] == 'local':
        report['tools'].append(dict(rows['sonar'], language='aggregate'))
    for name, row in rows.items():
        if row['status'] == 'blocked':
            report['blockers'].append(f"{name}: {row['reason']}")
        if row['status'] == 'fail':
            report['failures'].append(f"{name}: {row['reason']}")
    report['exceptions'] = sorted({f['exception'] for f in report['findings'] if f['exception']})
    report['issues'] = sum(row['findings'] for row in rows.values())
    if report['issues'] != q['max_issues']:
        report['failures'].append('issue threshold not met')


def _tool_value(row):
    if row['status'] == 'blocked':
        return 'blocked'
    if row['mode'] == 'ci':
        return 'ci'
    return f"local({row['findings']})"


def receipt(report):
    coverage, tools = [], {}
    for lang, value in report['coverage'].items():
        coverage.append(f"{lang}={value if value is not None else 'blocked'}")
    for row in report['tools']:
        # A blocked row dominates; mixing ci and local modes for one tool is ambiguous.
        new = _tool_value(row)
        previous = tools.get(row['tool'])
        if previous is not None and new != 'blocked' and previous != 'blocked' and previous != new:
            raise RuntimeError('conflicting scanner modes')
        if previous != 'blocked':
            tools[row['tool']] = new
    risks = '; '.join(report['blockers'] + report['failures']) or 'none reported by the configured scanners'
    return '\n'.join([f"Factory quality: {report['status']} N={report['head']}",
                      f"Factory head: {report['head']}",
                      'Languages: ' + (','.join(report['languages']) or 'none'),
                      'Coverage: ' + (','.join(coverage) or 'none'),
                      'Tools: ' + (','.join(f'{k}={v}' for k, v in sorted(tools.items())) or 'none'),
                      f"Exceptions: {len(report['exceptions'])}",
                      'Command: python scripts/quality_gate.py --repo-path . --head ' + report['head'],
                      'Remaining risks: ' + risks, '<!-- factory-bot -->'])


def _run_checks(args, repo, report):
    try:
        report['head'] = git(repo, 'rev-parse', 'HEAD')
        if args.head is not None and report['head'] != args.head:
            raise RuntimeError('requested head is not the checkout tip')
        config = args.config or (HERE.parent / 'config.yaml' if (HERE.parent / '.git').exists()
                                 else HERE / factory_config.MARKER_NAME)
        q = policy(factory_config.parse_config(config))
        with tempfile.TemporaryDirectory(prefix='factory-quality-') as tmp:
            root = Path(tmp).resolve() / 'src'
            files = snapshot(repo, report['head'], root)
            evaluate(repo, root, files, q, set(args.only.split(',')) if args.only is not None else None, report)
    except FAILURES as exc:
        report['blockers'].append(reason(exc))
        if isinstance(exc, ValueError) and 'quality' in str(exc):
            print(str(exc), file=sys.stderr)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo-path', required=True, type=Path)
    parser.add_argument('--head')
    parser.add_argument('--key')
    parser.add_argument('--attempt', type=int, default=1)
    parser.add_argument('--json-out', type=Path)
    parser.add_argument('--config', type=Path)
    parser.add_argument('--only', help='diagnostic subset; cannot issue a quality receipt')
    args = parser.parse_args(argv)
    if args.attempt < 1:
        parser.error('positive attempt required')
    repo = args.repo_path.resolve()
    key = args.key or repo.name
    safe = re.sub(r'[^A-Za-z0-9._-]', '-', key)
    # The report belongs to the control plane's runs directory, where cleanup owns it;
    # a worktree-local copy would make every finished item unremovable.
    output = args.json_out or Path(factory_config.runs_path(__file__), f'{safe}-quality-{args.attempt}.json')
    report = {'key': key, 'attempt': args.attempt, 'head': '', 'languages': [], 'coverage': {},
              'coverage_paths': {}, 'tools': [], 'exceptions': [], 'issues': 0, 'findings': [],
              'blockers': [], 'failures': [], 'partial': args.only is not None}
    _run_checks(args, repo, report)
    report['status'] = 'fail' if report['failures'] else 'ok'
    if report['blockers']:
        report['status'] = 'blocked'
    output.parent.mkdir(exist_ok=True, parents=True)
    factory_config.save_json(output, report)
    if report['partial'] or not re.fullmatch('[0-9a-f]{40}', report['head']):
        print('Diagnostic:', report['status'], *report['blockers'], *report['failures'])
    else:
        print(receipt(report))
    return {'ok': 0, 'fail': 1, 'blocked': 2}[report['status']]


if __name__ == '__main__':
    sys.exit(main())
