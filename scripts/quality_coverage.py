"""Read coverage from native tools. Invalid/empty denominators are not zero coverage."""
import re
import shutil
from pathlib import Path
from xml.etree import ElementTree

IMPORT_DIR = 'coverage-import'


def percent(hit, total):
    if not 0 <= hit <= total or total <= 0:
        raise ValueError('invalid coverage totals')
    return 100 * hit / total


def _xml(path):
    data = path.read_bytes()
    if b'<!ENTITY' in data.upper() or b'\x00' in data:
        raise ValueError('unsafe XML')
    return ElementTree.fromstring(data)


def xml_coverage(path, language):
    root = _xml(path)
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


def artifact_sources(path, language):
    """Source names an imported report claims to have measured."""
    if language == 'javascript':
        return [line[3:] for line in path.read_text(encoding='utf-8').splitlines()
                if line.startswith('SF:') and line[3:]]
    root = _xml(path)
    names = []
    for package in root.findall('.//package'):
        folder = str(package.attrib.get('name') or '')
        for source in package.findall('sourceFile'):
            name = str(source.attrib.get('name') or '')
            if name:
                names.append((folder + '/' + name).strip('/'))
    return names


def import_reports(repo, root, files, head_time):
    """Bind caller build reports to this head, then place them inside the snapshot tree."""
    patterns = {'javascript': ('lcov.info', 'coverage/lcov.info', '*/coverage/lcov.info'),
                'kotlin': ('jacoco*.xml', 'kover*.xml', '**/build/reports/jacoco/**/jacoco*.xml',
                           '**/build/reports/kover/**/*.xml')}
    tracked = set(files)
    imported = {}
    for language, choices in patterns.items():
        found = []
        for pattern in choices:
            for path in repo.glob(pattern):
                if not path.is_file() or not path.resolve().is_relative_to(repo):
                    continue
                if path.stat().st_mtime < head_time:
                    raise ValueError('coverage artifact predates this head')
                names = artifact_sources(path, language)
                if not names:
                    raise ValueError('coverage artifact names no sources')
                for name in names:
                    if name not in tracked and not any(p.endswith('/' + name) for p in tracked):
                        raise ValueError('coverage artifact describes sources outside this head')
                dest = root / IMPORT_DIR / language / path.name
                dest.parent.mkdir(parents=True)
                shutil.copyfile(path, dest)
                found.append(f'{IMPORT_DIR}/{language}/{path.name}')
        if found:
            imported[language] = sorted(set(found))
    return imported


def measure(language, root, files, run, artifacts):
    """Use the least-covered module; a large module cannot hide an untested one.

    Returns the percentage plus the report paths to hand to Sonar, so Sonar analyzes the
    same verified artifact the measurement used.
    """
    if language == 'python':
        scope = 'scripts' if (root / 'scripts').is_dir() else '.'
        run(['coverage', 'run', '--source=' + scope, '-m', 'unittest', 'discover', '-s', 'tests'], root)
        run(['coverage', 'xml', '--include', scope + '/*' if scope != '.' else '*', '-o', 'coverage.xml'], root)
        artifact = root / 'coverage.xml'
        if not artifact.is_file():
            raise ValueError('missing coverage.xml')
        return xml_coverage(artifact, language), ['coverage.xml']
    if language == 'go':
        totals, paths = [], []
        for path in files:
            if Path(path).name == 'go.mod':
                module = (root / path).parent
                run(['go', 'test', '-coverprofile=coverage.out', './...'], module)
                result = run(['go', 'tool', 'cover', '-func=coverage.out'], module)
                totals.append(go_total(result.stdout))
                paths.append((module / 'coverage.out').relative_to(root).as_posix())
        if not totals:
            raise ValueError('no Go module measured')
        return min(totals), paths
    if language not in artifacts:
        raise FileNotFoundError(f'no {language} coverage report produced for this head')
    if language == 'javascript':
        return min(lcov(p) for p in artifacts[language]), artifacts[language]
    return min(xml_coverage(p, language) for p in artifacts[language]), artifacts[language]
