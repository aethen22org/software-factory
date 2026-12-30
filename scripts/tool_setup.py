#!/usr/bin/env python3
"""Deterministic tool inventory and explicitly interactive Windows provisioning."""
import argparse
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

import factory_config
import quality_env
from quality_policy import policy

HERE = Path(__file__).resolve().parent
TFLINT_CONFIG = str(HERE / 'quality.tflint.hcl')
PIP_TOOLS = ('coverage', 'bandit', 'pip', 'pip-audit')
# Changing a binary pin also requires a reviewed archive hash, never a remote latest tag.
ARCHIVES = {
    'zizmor': ('https://github.com/zizmorcore/zizmor/releases/download/v{v}/zizmor-x86_64-pc-windows-msvc.zip',
               'c80588cb3a9e2babd751f8eb0af2952b1e678b663ad35b0e75a67042514b76ba'),
    'semgrep': ('https://files.pythonhosted.org/packages/40/f5/b996f31eb4e46eecb3e08e5ca257415d1464555a166fd57a00bfaf85e38b/'
                'semgrep-{v}-cp310.cp311.cp312.cp313.cp314.cp315.py310.py311.py312.py313.py314.py315-none-win_amd64.whl',
                'bf6f2f39523476944e15e40942123b0f172e404ef0e2f9bb28a16adf0c3ff762'),
    'go': ('https://dl.google.com/go/go{v}.windows-amd64.zip',
           'd32fac0b088b92c35df5c230fd5e8a71f3b68c5196c5c53dd349cbcb989e1847'),
    'sonar-scanner': ('https://binaries.sonarsource.com/Distribution/sonar-scanner-cli/sonar-scanner-cli-{v}.zip',
                      '4d0e8b2631974c90427a4085dd6ca8be7e3587de2055a69a96d020941e3a629e'),
    'golangci-lint': ('https://github.com/golangci/golangci-lint/releases/download/v{v}/golangci-lint-{v}-windows-amd64.zip',
                      '56481aba18cd0c47d93598c85e369090375e83c0ee1da0b4e08f381d6cec8219'),
    'tflint': ('https://github.com/terraform-linters/tflint/releases/download/v{v}/tflint_windows_amd64.zip',
               'e3acd1d89c735ce6e09108c9277f26076ebeb385c1f77a73c1cbf1826ed626a7'),
    'trivy': ('https://github.com/aquasecurity/trivy/releases/download/v{v}/trivy_{v}_windows-64bit.zip',
              'a9edb7f1fa8cc1617368dc9012a949448f37e0649f3995028bf15d0915115ceb'),
    'osv-scanner': ('https://github.com/google/osv-scanner/releases/download/v{v}/osv-scanner_windows_amd64.exe',
                    'aa70d283726977941ff7a0f227601f763b359b68d81f24e8514e7fe7b90809af'),
}


def call(argv, **kwargs):
    return subprocess.run(argv, timeout=600, check=True, capture_output=True, encoding='utf-8',
                          errors='replace', stdin=subprocess.DEVNULL, **kwargs)


def probe(name, pin, base):
    if name == 'semgrep-rules':
        rules = Path(os.environ.get('FACTORY_SEMGREP_RULES', base / name))
        if not rules.is_dir() or call(['git', 'status', '--porcelain'], cwd=rules).stdout:
            return False
        return call(['git', 'rev-parse', 'HEAD'], cwd=rules).stdout.strip() == pin
    if name == 'sonarqube':
        return bool(call(['docker', 'image', 'inspect', '--format', '{{.Id}}', pin]).stdout.strip())
    cmd = {'go': ['go', 'version'], 'govulncheck': ['govulncheck', '-version'],
           'semgrep': ['osemgrep', '--experimental', '--version'],
           'tflint-aws': ['tflint', '--version', '--config', TFLINT_CONFIG],
           'tflint-opa': ['tflint', '--version', '--config', TFLINT_CONFIG],
           'golangci-lint': ['golangci-lint', 'version']}.get(name, [name, '--version'])
    if name == 'sonar-scanner':
        cmd = quality_env.sonar_command(['--version'], Path.cwd())
    result = call(cmd, env=quality_env.build())
    text = result.stdout + '\n' + result.stderr
    if name.startswith('tflint-'):
        plugin = name.split('-', 1)[1]
        text = '\n'.join(line for line in text.splitlines() if plugin in line.lower())
    return bool(re.search(r'(?<![\d.])' + re.escape(pin) + r'(?![\d.])', text))


def inventory(pins, state):
    result = {}
    for key, pin in sorted(pins.items()):
        try:
            status = 'ok' if probe(key, pin, state / 'tools') else 'mismatch'
        except FileNotFoundError:
            status = 'missing'
        except (OSError, ValueError, subprocess.SubprocessError):
            status = 'unavailable'
        result[key] = {'expected': pin, 'status': status}
    state.mkdir(parents=True, exist_ok=True)
    factory_config.save_json(state / 'toolset.json', result)
    return [key for key, row in result.items() if row['status'] != 'ok']


def operator():
    # No worker, scheduled task, redirected stdin or copied runtime script can provision.
    # The pinned release archives are Windows artifacts, so provisioning stays on Windows.
    # --check carries the same guard (#53 CHECKGUARD53): it rewrites the operator's verified
    # inventory, so measuring it from a stripped environment is not a harmless read.
    if (os.name != 'nt' or not sys.stdin.isatty() or not sys.stdout.isatty()
            or any(os.environ.get(k) for k in ('FACTORY_STAGE_WORKER', 'FACTORY_DAILY', 'FACTORY_AUDIT',
                                               'FACTORY_ORCHESTRATOR', 'CI', 'GITHUB_ACTIONS',
                                               'HERMES_SESSION_ID'))):
        return False
    root = Path.cwd().resolve()
    return (root == HERE.parent and (root / '.git').is_dir()
            and 'runs' not in {p.casefold() for p in root.parts})


def extract_semgrep(archive, pin, native):
    # Keep the native CLI and its DLLs together, outside the Python venv.
    native.mkdir(exist_ok=True)
    prefix = f'semgrep-{pin}.data/purelib/semgrep/bin/'
    members = {Path(name).name: name for name in archive.namelist()
               if name.startswith(prefix) and name.endswith('.dll')}
    members['osemgrep.exe'] = prefix + 'semgrep-core.exe'
    for filename, member in members.items():
        with archive.open(member) as src, (native / filename).open('wb') as out:
            shutil.copyfileobj(src, out)


def fetch(name, pin, folder, base):
    url, digest = ARCHIVES[name]
    path = folder / name
    call(['curl.exe', '--fail', '--location', '--proto', '=https', '--proto-redir', '=https',
          '--output', str(path), url.format(v=pin)])
    with path.open('rb') as binary:
        if hashlib.file_digest(binary, 'sha256').hexdigest() != digest:
            raise ValueError(f'archive mismatch: {name}')
    dest = base / 'bin' / (name + '.exe')
    if name == 'osv-scanner':
        shutil.copyfile(path, dest)
        return
    with zipfile.ZipFile(path) as archive:
        if name == 'semgrep':
            extract_semgrep(archive, pin, base / 'semgrep')
        elif name in ('go', 'sonar-scanner'):
            for member in archive.namelist():
                if not (base / member).resolve().is_relative_to(base):
                    raise ValueError('archive path outside tool directory')
            archive.extractall(base)
        else:
            member, = [p for p in archive.namelist() if Path(p).name == dest.name]
            with archive.open(member) as src, dest.open('wb') as out:
                shutil.copyfileobj(src, out)


def install(pins, base):
    if not operator() or input('Provision the pinned local toolset? Type INSTALL: ') != 'INSTALL':
        raise PermissionError('operator terminal in primary Windows checkout required')
    (base / 'bin').mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=base) as tmp:
        for name in ARCHIVES:
            fetch(name, pins[name], Path(tmp), base)
    paths = [base / 'bin', base / 'semgrep', base / 'go/bin', base / ('sonar-scanner-' + pins['sonar-scanner']) / 'bin',
             base / 'venv/Scripts']
    os.environ['PATH'] = os.pathsep.join(map(str, paths)) + os.pathsep + os.environ['PATH']
    os.environ['TFLINT_PLUGIN_DIR'] = str((base / '.tflint' / 'plugins').resolve())
    call(['go', 'install', 'golang.org/x/vuln/cmd/govulncheck@v' + pins['govulncheck']],
         env=dict(os.environ, GOBIN=str(paths[0])))
    call(['tflint', '--init', '--config', TFLINT_CONFIG])
    python = [sys.executable] if sys.version_info[:2] == (3, 12) else ['py', '-3.12']
    call([*python, '-m', 'venv', '--clear', str(base / 'venv')])
    call([str(paths[-1] / 'python.exe'), '-m', 'pip', 'install', '-r', 'requirements-tools.txt'])
    rules = base / 'semgrep-rules'
    if not rules.exists():
        call(['git', 'clone', '--no-checkout', 'https://github.com/semgrep/semgrep-rules.git', str(rules)])
    call(['git', 'checkout', '--detach', pins['semgrep-rules']], cwd=rules)
    call(['docker', 'pull', pins['sonarqube']])
    os.environ['FACTORY_SEMGREP_RULES'] = str((base / 'semgrep-rules').resolve())
    print('Prepend to your tools terminal PATH:', os.pathsep.join(map(str, paths)))
    print('Export TFLINT_PLUGIN_DIR:', os.environ['TFLINT_PLUGIN_DIR'])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_mutually_exclusive_group(required=True)
    actions.add_argument('--check', action='store_true')
    actions.add_argument('--install', action='store_true')
    options = parser.parse_args()
    config = HERE.parent / 'config.yaml' if (HERE.parent / '.git').exists() else HERE / factory_config.MARKER_NAME
    pins = policy(factory_config.parse_config(config))['tool_versions']
    # The inventory belongs to the control plane's state directory, resolved from config and
    # env, never the caller's cwd: a run from a worker worktree or a runtime copy would leave
    # an unowned state/toolset.json that hygiene never purges (#53 TOOLSTATE53).
    state = Path(factory_config.state_path(__file__))
    if options.install:
        install(pins, state / 'tools')
    elif not operator():
        raise PermissionError('operator terminal in primary Windows checkout required')
    missing = inventory(pins, state)
    print('toolset:', ', '.join(missing) + ' not verified' if missing else 'ok')
    return int(bool(missing))


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        sys.exit('Tool setup refused or incomplete: ' + type(error).__name__)
