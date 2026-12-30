"""Produce coverage on a non-credentialed runner for the exact caller revision."""
import os
from pathlib import Path
import re
import sys

import factory_config
import quality_coverage
from quality_gate import git, run
from quality_policy import detect_languages, policy


def test_command(argv, cwd):
    """Keep test names and counts visible without publishing captured output."""
    result = run(argv, cwd, check=False)
    if argv[:2] == ['coverage', 'run']:
        for line in result.stderr.splitlines():
            if re.fullmatch(r'(?:Ran \d+ tests? in [0-9.]+s|(?:ERROR|FAIL): [\w.]+(?: \([\w.]+\))?)', line):
                print(line, flush=True)
    result.check_returncode()
    return result


def build(root, output, head):
    if git(root, 'rev-parse', 'HEAD') != head:
        raise RuntimeError('coverage checkout is not the event head')
    files = git(root, 'ls-files', '-z').split('\0')[:-1]
    config = Path(__file__).resolve().parents[1] / 'config.yaml'
    minimum = policy(factory_config.parse_config(config))['coverage_min']
    output.mkdir(parents=True, exist_ok=False)
    for lang in sorted(detect_languages(files) & {'python', 'go'}):
        value, paths = quality_coverage.measure(lang, root, files, test_command, {})
        print(f'{lang} coverage {value:.2f}%')
        if value < minimum:
            raise RuntimeError(f'{lang} coverage below {minimum}%')
        for relative in paths:
            src = root / relative
            if relative in files or src.resolve() != src or not src.is_file():
                raise RuntimeError('invalid generated coverage path')
            target = output / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(src.read_bytes())
    if git(root, 'rev-parse', 'HEAD') != head or git(root, 'status', '--porcelain', '--untracked-files=no'):
        raise RuntimeError('checkout changed during tests')
    (output / 'revision').write_text(head, encoding='ascii')


if __name__ == '__main__':
    build(Path.cwd().resolve(), Path(sys.argv[1]), os.environ['FACTORY_EXPECTED_HEAD'])
