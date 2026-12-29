"""Run actual CI scanners against disposable positive and negative Git fixtures."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
GATE = ROOT / 'scripts/quality_gate.py'
FIXTURES = ROOT / 'tests/fixtures'
sys.path.insert(0, str(ROOT / 'scripts'))
from quality_tools import LINT_CONFIGS, SUPPRESSION  # noqa: E402


def command(root, *argv):
    subprocess.run(argv, cwd=root, check=True)


def trusted_setup(root):
    """The gate never reads a fixture's own lint or suppression config."""
    for tool, name in LINT_CONFIGS.items():
        if not (ROOT / 'scripts' / name).is_file():
            raise RuntimeError(f'trusted {name} missing for {tool}')
    for path in root.rglob('*'):
        if path.is_file() and path.name in SUPPRESSION:
            raise RuntimeError(f'untrusted suppression policy in fixture: {path.name}')


def verify(root, tools, expected):
    trusted_setup(root)
    command(root, 'git', 'add', '--all')
    command(root, 'git', '-c', 'user.name=CI', '-c', 'user.email=ci@example.invalid',
            'commit', '--quiet', '-m', 'quality canary')
    report = root.parent / 'result.json'
    report.unlink(missing_ok=True)
    code = subprocess.run([sys.executable, str(GATE), '--repo-path', str(root), '--only', ','.join(tools),
                           '--json-out', str(report)], cwd=ROOT).returncode
    data = json.loads(report.read_text(encoding='utf-8'))
    rows = {r['tool']: r['status'] for r in data['tools']}
    target = {'ok': 'pass', 'fail': 'fail', 'blocked': 'blocked'}[expected]
    if (code != {'ok': 0, 'fail': 1, 'blocked': 2}[expected] or data['status'] != expected
            or rows != dict.fromkeys(tools, target)):
        raise RuntimeError(f'{tools}: expected {expected}, got {rows}: {data["blockers"]}, {data["failures"]}')
    print(expected, rows, data['coverage'])


def go(root):
    verify(root, ['golangci', 'govulncheck', 'osv'], 'ok')
    bad = root / 'negative.go'
    shutil.copyfile(root / 'dirty.go.txt', bad)
    verify(root, ['golangci'], 'fail')
    bad.unlink()
    shutil.copyfile(root / 'vulnerable.mod.txt', root / 'go.mod')
    command(root, 'go', 'mod', 'download')
    verify(root, ['govulncheck', 'osv'], 'fail')


def terraform(root):
    tools = ['tflint', 'checkov', 'trivy']
    verify(root, tools, 'ok')
    shutil.copyfile(root / 'dirty.tf.txt', root / 'negative.tf')
    verify(root, tools, 'fail')


def python(root):
    (root / 'scripts').mkdir()
    (root / 'tests').mkdir()
    (root / 'scripts/value.py').write_text('VALUE = 1\n')
    (root / 'tests/test_value.py').write_text('import unittest\nfrom scripts.value import VALUE\n'
                                              'class Canary(unittest.TestCase):\n'
                                              '    def test_value(self):\n        self.assertEqual(VALUE, 1)\n')
    shutil.copyfile(root / 'vulnerable.txt', root / 'requirements.txt')
    verify(root, ['osv', 'pip-audit'], 'fail')


if __name__ == '__main__':
    name = sys.argv[1]
    with tempfile.TemporaryDirectory() as tmp:
        repo = Path(tmp) / 'canary'
        shutil.copytree(FIXTURES / ('go_module' if name == 'go' else name), repo,
                        ignore=shutil.ignore_patterns('.terraform', 'coverage.out'))
        command(repo, 'git', 'init', '--quiet', '-b', 'canary')
        {'python': python, 'go': go, 'terraform': terraform}[name](repo)
