"""Read coverage from native tools. Invalid/empty denominators are not zero coverage."""
import hashlib
import re
from pathlib import Path, PurePosixPath
from xml.etree import ElementTree

from quality_policy import EXTENSIONS, MANIFESTS

IMPORT_DIR = 'coverage-import'
PYTHON_XML = 'coverage.xml'


def percent(hit, total):
    if not 0 <= hit <= total or total <= 0:
        raise ValueError('invalid coverage totals')
    return 100 * hit / total


def _xml(path):
    # JaCoCo exports a public DTD reference. Remove only that exact declaration;
    # do not accept internal subsets, entity definitions or alternate encodings.
    if path.stat().st_size > 64 * 1024 * 1024:
        raise ValueError('oversize coverage XML')
    data = path.read_text(encoding='utf-8-sig')
    data = data.replace('<!DOCTYPE report PUBLIC "-//JACOCO//DTD Report 1.1//EN" "report.dtd">', '')
    if '<!ENTITY' in data.upper() or '<!DOCTYPE' in data.upper() or '\x00' in data:
        raise ValueError('unsafe XML')
    try:
        return ElementTree.fromstring(data)
    except ElementTree.ParseError as exc:
        raise ValueError('invalid coverage XML') from exc


def xml_coverage(path, language):
    root = _xml(path)
    if language == 'python' and root.tag == 'coverage':
        return percent(int(root.attrib['lines-covered']), int(root.attrib['lines-valid']))
    if language == 'kotlin' and root.tag == 'report':
        line, = root.findall("./counter[@type='LINE']")
        covered = int(line.attrib['covered'])
        return percent(covered, covered + int(line.attrib['missed']))
    raise ValueError('unrecognized coverage XML')


def _lcov_count(record, line):
    if record is None or line[:2] in record:
        raise ValueError('invalid LCOV record')
    record[line[:2]] = int(line[3:])


def lcov(path):
    total = hit = 0
    record = None
    for line in path.read_text(encoding='utf-8').splitlines():
        if line.startswith('SF:') and record is None and line[3:]:
            record = {}
        elif line.startswith(('LF:', 'LH:')):
            _lcov_count(record, line)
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


def python_report(path, root):
    """The build directory is not Sonar's checkout. Rebase coverage.py's source roots."""
    if path.resolve() != path.absolute():
        raise ValueError('unsafe coverage output')
    report = _xml(path)
    sources = report.findall('./sources/source')
    for source in sources:
        folder = (root / (source.text or '.')).resolve()
        source.text = folder.relative_to(root.resolve()).as_posix()
    if sources:
        ElementTree.ElementTree(report).write(path, encoding='utf-8', xml_declaration=True)
    return xml_coverage(path, 'python')


def python_hits(path, tracked):
    """Resolve coverage.py's rebased class names and check the claimed lines against this tree."""
    report = _xml(path)
    roots = [PurePosixPath(s.text or '.') for s in report.findall('./sources/source')]
    measured = {}
    for cls in report.findall('./packages/package/classes/class'):
        name = cls.attrib['filename'].replace('\\', '/')
        matches = {(base / name).as_posix() for base in roots} & tracked
        if len(matches) != 1 or not name.endswith('.py'):
            raise RuntimeError('unmapped Python coverage source')
        source = matches.pop()
        length = len((path.parent / source).read_bytes().splitlines())
        for line in cls.findall('./lines/line'):
            number, count = int(line.attrib['number']), int(line.attrib['hits'])
            if not 1 <= number <= length or count < 0 or (source, number) in measured:
                raise RuntimeError('invalid Python coverage line')
            measured[source, number] = count > 0
    if (not measured or len(measured) != int(report.attrib['lines-valid'])
            or sum(measured.values()) != int(report.attrib['lines-covered'])):
        raise RuntimeError('missing or inconsistent Python coverage lines')
    return {path for (path, _), covered in measured.items() if covered}


def go_report(tree, profile, tracked):
    """Rebase only the analysis copy from Go import paths to tracked Sonar paths."""
    folder = PurePosixPath(profile).parent
    manifest = (tree / folder / 'go.mod').read_text(encoding='utf-8')
    module, = re.findall(r'^module\s+(\S+)', manifest, re.M)
    lines = (tree / profile).read_text(encoding='utf-8').splitlines()
    if not lines or lines[0] not in ('mode: set', 'mode: count', 'mode: atomic'):
        raise RuntimeError('invalid Go coverage header')
    hits = set()
    normalized = [lines[0]]
    for line in lines[1:]:
        block = re.fullmatch(r'(.+\.go):(\d+)\.\d+,(\d+)\.\d+ (\d+) (\d+)', line)
        if not block or not block[1].startswith(module + '/') or block[1].endswith('_test.go'):
            raise RuntimeError('invalid Go coverage block')
        source = (folder / block[1].removeprefix(module + '/')).as_posix()
        if source not in tracked or not 1 <= int(block[2]) <= int(block[3]) <= len((tree / source).read_bytes().splitlines()):
            raise RuntimeError('unmapped Go coverage source')
        normalized.append(source + line[block.end(1):])
        if int(block[4]) and int(block[5]):
            hits.add(source)
    if not hits:
        raise RuntimeError('missing Go coverage hits')
    (tree / profile).write_text('\n'.join(normalized) + '\n', encoding='utf-8', newline='\n')
    return hits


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
        for source in package.findall('sourcefile') + package.findall('sourceFile'):
            name = str(source.attrib.get('name') or '')
            if name:
                names.append((folder + '/' + name).strip('/'))
    return names


def _verified_report(repo, path, head, tracked):
    """A trusted build writes the SHA and exact output digest, never just a timestamp."""
    stamp = path.with_name(path.name + '.factory')
    for candidate in (path, stamp):
        if (candidate.relative_to(repo).as_posix() in tracked or not candidate.is_file()
                or candidate.resolve() != candidate):
            raise ValueError('missing or unsafe build evidence')
    data = path.read_bytes()
    if stamp.read_text(encoding='ascii').strip() != f'{head} {hashlib.sha256(data).hexdigest()}':
        raise ValueError('coverage artifact does not match this head and build')
    return data


def _source(language, name, module, tracked):
    name = name.replace('\\', '/')
    allowed = ('.js', '.ts', '.tsx') if language == 'javascript' else ('.kt', '.kts')
    if name.endswith(allowed) and not Path(name).anchor and '..' not in Path(name).parts:
        relative = (module / name).as_posix()
        if relative in tracked:
            return relative
        matches = [p for p in tracked if Path(p).is_relative_to(module) and p.endswith('/' + name)]
        if len(matches) == 1:
            return matches[0]
    raise ValueError('coverage artifact describes ambiguous sources or sources outside this head')


def _module_sources(language, tracked):
    """Assign source files to their nearest tracked manifest, not a workspace parent."""
    modules = {}
    for path in tracked:
        source = PurePosixPath(path)
        if EXTENSIONS.get(source.suffix.lower()) != language or source.name.endswith('.gradle.kts'):
            continue
        for folder in source.parents:
            if any((folder / name).as_posix() in tracked for name in MANIFESTS[language]):
                modules[path] = folder
                break
    return modules


def _report_module(relative, language):
    if language == 'javascript' and relative.parent.name == 'coverage':
        return relative.parents[1]
    if 'build' in relative.parts:
        return Path(*relative.parts[:relative.parts.index('build')])
    return Path('.')


def _import_report(path, repo, root, language, owners, tracked, head):
    relative = path.relative_to(repo)
    if ',' in str(relative) or '\n' in str(relative):
        raise ValueError('ambiguous coverage path')
    dest = root / IMPORT_DIR / language / relative
    data = _verified_report(repo, path, head, tracked)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with dest.open('xb') as output:
        output.write(data)
    names = artifact_sources(dest, language)
    if not names:
        raise ValueError('coverage artifact names no sources')
    module = _report_module(relative, language)
    sources = {n: _source(language, n, module, tracked) for n in names}
    # An aggregate percentage spanning multiple packages cannot prove
    # the minimum for each. Only verified source records count, never
    # the name of the directory containing the report.
    measured = {owners.get(source) for source in sources.values()}
    if None in measured or len(measured) != 1:
        raise ValueError('coverage report must measure one tracked module')
    if language == 'javascript':
        # LCOV source paths are relative to the build module, Sonar's are repo-relative.
        lines = dest.read_text(encoding='utf-8').splitlines()
        dest.write_text(''.join(('SF:' + sources[s[3:]] if s.startswith('SF:') else s) + '\n'
                                for s in lines), encoding='utf-8')
    return dest, measured


def import_reports(repo, root, files, head):
    """Import distinct module outputs into a private destination and verify those exact bytes."""
    patterns = {'javascript': ('lcov.info', '**/coverage/lcov.info'),
                'kotlin': ('jacoco*.xml', 'kover*.xml', '**/build/reports/jacoco/**/*.xml',
                           '**/build/reports/kover/**/*.xml')}
    tracked = set(files)
    imported = {}
    for language, choices in patterns.items():
        owners = _module_sources(language, tracked)
        missing = set(owners.values())
        for path in sorted({p for pattern in choices for p in repo.glob(pattern)}):
            dest, measured = _import_report(path, repo, root, language, owners, tracked, head)
            missing.difference_update(measured)
            imported.setdefault(language, []).append(dest.relative_to(root).as_posix())
        # With no reports at all measure() records the existing per-language
        # blocker. Reject partial coverage before a subset can yield a minimum.
        if missing and language in imported:
            raise ValueError(f'missing {language} module coverage: {min(missing)}')
    return imported


def measure(language, root, files, run, artifacts):
    """Use the least-covered module; a large module cannot hide an untested one.

    Returns the percentage plus the report paths to hand to Sonar, so Sonar analyzes the
    same verified artifact the measurement used.
    """
    if language == 'python':
        scope = 'scripts' if (root / 'scripts').is_dir() else '.'
        project = ['-t', '.'] if (root / 'tests/__init__.py').is_file() else []
        run(['coverage', 'run', '--source=' + scope, '-m', 'unittest', 'discover', '-s', 'tests', *project], root)
        run(['coverage', 'xml', '--omit=tests/*', '-o', PYTHON_XML], root)
        artifact = root / PYTHON_XML
        if not artifact.is_file():
            raise ValueError('missing coverage.xml')
        return python_report(artifact, root), [PYTHON_XML]
    if language == 'go':
        return _measure_go(root, files, run)
    if language not in artifacts:
        raise FileNotFoundError(f'no {language} coverage report produced for this head')
    if language == 'javascript':
        return min(lcov(root / p) for p in artifacts[language]), artifacts[language]
    return min(xml_coverage(root / p, language) for p in artifacts[language]), artifacts[language]


def _measure_go(root, files, run):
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
