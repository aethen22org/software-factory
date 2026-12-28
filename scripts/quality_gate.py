#!/usr/bin/env python3
"""Run the quality contract against a disposable checkout, never the monitor's working tree."""
import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from xml.etree.ElementTree import ParseError

import factory_config
import quality_coverage
import quality_tools
from quality_exceptions import registry
from quality_policy import detect_languages, policy, required_tools

HERE = Path(__file__).resolve().parent
FAILURES = (OSError, RuntimeError, subprocess.SubprocessError, ValueError, TypeError,
            KeyError, IndexError, AttributeError, ParseError)


def run(argv, cwd, check=True):
    # Do not expose the worker's credentials to a project's tests or scanners. Tools
    # receive the OS/toolchain environment, not the factory's tokens or live locations.
    allowed = {'PATH', 'PATHEXT', 'SYSTEMROOT', 'COMSPEC', 'HOME', 'USERPROFILE', 'TMP', 'TEMP',
               'TMPDIR', 'LOCALAPPDATA', 'APPDATA', 'LANG', 'GOPATH', 'GOCACHE', 'GOMODCACHE',
               'GOPROXY', 'JAVA_HOME', 'VIRTUAL_ENV', 'SSL_CERT_FILE', 'REQUESTS_CA_BUNDLE'}
    env = {k: v for k, v in os.environ.items() if k.upper() in allowed}
    env.update(GIT_TERMINAL_PROMPT='0', GOTOOLCHAIN='local', PYTHONUTF8='1',
               PIP_NO_INPUT='1', SEMGREP_SEND_METRICS='off')
    for name in ('FACTORY_SEMGREP_RULES', 'TFLINT_PLUGIN_DIR', 'TRIVY_CACHE_DIR', 'GOVULNDB'):
        if name in os.environ:
            env[name] = os.environ[name]
    return subprocess.run(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True,
                          encoding='utf-8', timeout=1800, check=check)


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
           'findings': 0, 'status': 'blocked'}
    try:
        if ci:
            sonar_ci(root, report['key'], report['head'])
        elif name == 'sonar':
            from quality_sonar import analyze
            if not analyze(root, report['head'], q, report['languages']):
                raise Rejected('SonarQube gate failed')
        else:
            code, findings = quality_tools.scan(name, root, files, run, q['tool_versions'], entries)
            row['exit_code'] = code
            report['findings'].extend(findings)
            row['findings'] = sum(not f['exception'] for f in findings)
            if row['findings']:
                raise Rejected('counted findings')
            if findings:
                row['status'] = 'exempt'
                return row
        row.update(status='pass', exit_code=row['exit_code'] or 0)
    except Rejected as exc:
        row.update(status='fail', reason=str(exc))
        if row['exit_code'] is None:
            row.update(exit_code=1, findings=1)
    except FAILURES as exc:
        row.update(reason=reason(exc), exit_code=getattr(exc, 'returncode', None))
    return row


def measure(repo, root, files, report, q):
    artifacts = quality_coverage.reports(repo) if set(report['languages']) & {'javascript', 'kotlin'} else {}
    for language in report['languages']:
        if language in q['iac_no_coverage']:
            report['coverage'][language] = 'exempt'
            continue
        try:
            value = quality_coverage.measure(language, root, files, run, artifacts)
            report['coverage'][language] = value
            if value < q['coverage_min']:
                report['failures'].append(f'{language} coverage below {q["coverage_min"]}%')
        except FAILURES as exc:
            report['coverage'][language] = None
            report['blockers'].append(f'{language} coverage: {reason(exc)}')
    return artifacts


def evaluate(repo, root, files, q, only, report):
    report['languages'] = sorted(detect_languages(files))
    path = q['exceptions_path']
    entries = registry(git(root, 'show', report['head'] + ':' + path)) if path in files else {}
    selected = required_tools(q, report['languages'])
    if only:
        if not only <= selected:
            raise RuntimeError('unknown or inapplicable --only tool')
        selected = only
    # Scan before tests can create, rewrite or hide files. Share one tool invocation
    # across languages; keep a row per language but count each finding only once.
    rows = {name: check_tool(name, root, files, q, entries, report)
            for name in sorted(selected - {'sonar'})}
    measure(repo, root, files, report, q)
    if 'sonar' in selected:
        rows['sonar'] = check_tool('sonar', root, files, q, entries, report)
    for lang in report['languages']:
        for name in q['tools'][lang]:
            if name in rows:
                report['tools'].append(dict(rows[name], language=lang))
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
    if git(repo, 'rev-parse', 'HEAD') != report['head']:
        report['blockers'].append('head changed during analysis')


def receipt(report):
    coverage, tools = [], {}
    for lang, value in report['coverage'].items():
        coverage.append(f"{lang}={value if value is not None else 'blocked'}")
    for row in report['tools']:
        value = 'ci' if row['mode'] == 'ci' else f"local({row['findings']})"
        # Duplicate local rows collapse identically; mixed CI and local modes would be ambiguous.
        new = 'blocked' if row['status'] == 'blocked' else value
        if row['tool'] in tools and tools[row['tool']] != new:
            raise RuntimeError('conflicting scanner modes')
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
    output = args.json_out or Path('runs', f'{safe}-quality-{args.attempt}.json')
    report = dict(key=key, attempt=args.attempt, head='', languages=[], coverage={}, tools=[],
                  exceptions=[], issues=0, findings=[], blockers=[], failures=[], partial=args.only is not None)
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
    report['status'] = 'blocked' if report['blockers'] else 'fail' if report['failures'] else 'ok'
    output.parent.mkdir(exist_ok=True, parents=True)
    factory_config.save_json(output, report)
    if report['partial'] or not re.fullmatch('[0-9a-f]{40]', report['head']):
        print('Diagnostic:', report['status'], *report['blockers'], *report['failures'])
    else:
        print(receipt(report))
    return {'ok': 0, 'fail': 1, 'blocked': 2}[report['status']]


if __name__ == '__main__':
    sys.exit(main())
