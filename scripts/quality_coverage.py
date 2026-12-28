"""Read coverage from native tools. Invalid/empty denominators are not zero coverage."""
import re
from pathlib import Path
from xml.etree import ElementTree


def percent(hit, total):
    if not 0 <= hit <= total or total <= 0:
        raise ValueError('invalid coverage totals')
    return 100 * hit / total


def xml_coverage(path, language):
    data = path.read_bytes()
    if b'<!ENTITY' in data.upper() or b'\x00' in data:
        raise ValueError('unsafe XML')
    root = ElementTree.fromstring(data)
    if language == 'python' and root.tag == 'coverage':
        return percent(int(root.attrib['lines-covered']), int(root.attrib['lines-valid']))
    if language == 'kotlin' and root.tag == 'report':
        line, = root.findall("./counter[@type='LINE']")
        covered = int(line.attrib['covered'])
        return percent(covered, covered + int(line.attrib['missed']))
    raise ValueError('unrecognized coverage XML')


def lcov(path):
    total = hit = 0
    record = None
    for line in path.read_text(encoding='utf-8').splitlines():
        if line.startswith('SF:') and record is None and line[3:]:
            record = {}
        elif line.startswith(('LF:', 'LH:')):
            if record is None or line[:2] in record:
                raise ValueError('invalid LCOV record')
            record[line[:2]] = int(line[3:])
        elif line == 'end_of_record':
            if record is None or not 0 <= record['LH'] <= record['LF']:
                raise ValueError('invalid LCOV counts')
            total += record['LF']
            hit += record['LH']
            record = None
        elif line.startswith('SF:'):
            raise ValueError('invalid LCOV source')
    if record is not None:
        raise ValueError('unterminated LCOV record')
    return percent(hit, total)


def go_total(text):
    value, = re.findall(r'^total:\s+\(statements\)\s+(\d+(?:\.\d+)?)%\s*$', text, re.M)
    return percent(float(value), 100)


def measure(language, root, files, run, artifacts):
    """Use the least-covered module; a large module cannot hide an untested one."""
    if language == 'python':
        scope = 'scripts' if (root / 'scripts').is_dir() else '.'
        run(['coverage', 'run', '--source=' + scope, '-m', 'unittest', 'discover', '-s', 'tests'], root)
        run(['coverage', 'xml', '--include', scope + '/*' if scope != '.' else '*', '-o', 'coverage.xml'], root)
        artifact = root / 'coverage.xml'
        if not artifact.is_file():
            raise ValueError('missing coverage.xml')
        return xml_coverage(artifact, language)
    if language == 'go':
        totals = []
        for path in files:
            if Path(path).name == 'go.mod':
                module = (root / path).parent
                run(['go', 'test', '-coverprofile=coverage.out', './...'], module)
                result = run(['go', 'tool', 'cover', '-func=coverage.out'], module)
                totals.append(go_total(result.stdout))
        return min(totals)
    if language == 'javascript':
        return min(lcov(p) for p in artifacts[language])
    return min(xml_coverage(p, language) for p in artifacts[language])


def reports(repo):
    """Only standard test outputs are imported; source detection never walks untracked files."""
    patterns = {'javascript': ('lcov.info', 'coverage/lcov.info', '*/coverage/lcov.info'),
                'kotlin': ('jacoco*.xml', 'kover*.xml', '**/build/reports/jacoco/**/jacoco*.xml',
                           '**/build/reports/kover/**/*.xml')}
    return {lang: sorted({p for pattern in choices for p in repo.glob(pattern)
                          if p.is_file() and p.resolve().is_relative_to(repo)})
            for lang, choices in patterns.items()}
