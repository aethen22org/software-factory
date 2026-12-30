"""Scanner evidence is not inferred from the languages requested on the command line."""
import re
from pathlib import Path

from quality_policy import EXTENSIONS

FRAMEWORKS = {'terraform': 'terraform', 'dockerfile': 'dockerfile', 'kubernetes': 'yaml',
              'cloudformation': 'yaml', 'azure-arm': 'yaml', 'ansible': 'yaml', 'yaml': 'yaml',
              'helm': 'yaml'}
PLANS = ('plan.json', 'tfplan.json', 'terraform-plan.json')
LOCKS = {'python': ('pipfile.lock', 'poetry.lock', 'pdm.lock', 'uv.lock', 'pylock.toml'),
         'javascript': ('package-lock.json', 'yarn.lock', 'pnpm-lock.yaml', 'bun.lock'),
         'go': ('go.mod',),
         'kotlin': ('gradle.lockfile', 'buildscript-gradle.lockfile', 'pom.xml', 'verification-metadata.xml')}
PIN = re.compile(r'([A-Za-z0-9._-]+)\s*==\s*(\d+(?:\.\d+)*)')


def requirements_file(path):
    name = Path(path).name.lower()
    return name.startswith('requirements') and name.endswith('.txt')


def manifest_language(name):
    name = name.lower()
    if requirements_file(name):
        return 'python'
    return next((lang for lang, locks in LOCKS.items() if name in locks), None)


def osv_evidence(root, manifest, text):
    # v2.8.1 filters clean sources from results (even with --all-packages for
    # dependency-free Go). One explicit -L invocation must acknowledge this path.
    paths = re.findall(r'^Scanned (.+) file and found \d+ packages?\s*$', text, re.M)
    if (len(paths) != 1 or (root / paths[0]).resolve() != (root / manifest).resolve()
            or re.search(r'(?im)^(?:error|failed|skipped|could not|unable to)\b', text)):
        raise RuntimeError('OSV did not confirm the requested manifest')


def _package(name, version):
    return re.sub(r'[-_.]+', '-', name.lower()), version


def check_pins(tool, root, manifest, data):
    """Cross-check simple unconditional release pins, not markers or version ranges."""
    path = root / manifest
    lines = path.read_text(encoding='utf-8-sig').splitlines()
    pins = {_package(*match.groups()) for line in lines
            if (match := PIN.fullmatch(line.partition('#')[0].strip()))}
    if not pins:
        return
    if tool == 'osv':
        # Only --all-packages includes clean direct pins. Resolved dependencies
        # can appear under a second source with the same path and type 'unknown'.
        packages = (row['package'] for result in data['results']
                    if result['source']['type'] == 'lockfile'
                    and (root / result['source']['path']).resolve() == path.resolve()
                    for row in result['packages'] if row['package']['ecosystem'] == 'PyPI')
    else:
        packages = data['dependencies']
    if not pins <= {_package(dep['name'], dep['version']) for dep in packages}:
        raise RuntimeError('incomplete pinned dependency inventory')


def sca_languages(manifests, files):
    """An unrelated module's lock cannot qualify an unlocked package."""
    langs = {manifest_language(Path(p).name) for p in manifests} - {None}
    for path in map(Path, files):
        if path.name == 'package.json':
            lang = 'javascript'
        elif path.name in ('build.gradle', 'build.gradle.kts'):
            lang = 'kotlin'
        elif path.name == 'pyproject.toml':
            lang = 'python'
        else:
            continue
        if not any(manifest_language(Path(p).name) == lang and
                   (Path(p).parent == path.parent or (lang == 'kotlin' and
                    Path(p) == path.parent / 'gradle/verification-metadata.xml')) for p in manifests):
            langs.discard(lang)
    return langs


def _tracked(root, raw, files):
    """Handle absolute Windows paths without suffix guesses."""
    name = raw.replace('\\', '/')
    path = Path(name)
    if path.is_absolute() and path.is_relative_to(root):
        path = path.relative_to(root)
    else:
        path = Path(name.lstrip('/'))
    return path.as_posix() if path.as_posix() in files else None


def _language(path):
    if path:
        return 'dockerfile' if Path(path).name == 'Dockerfile' else EXTENSIONS.get(Path(path).suffix.lower())
    return None


def _trivy_plan(root, files, data, manifest):
    for row in data['Results']:
        if row['Type'].lower() != 'terraformplan' or not row.get('Misconfigurations'):
            continue
        # The root module is reported as "." for single-file scans.
        target = row['Target']
        path = _tracked(root, data['ArtifactName'] if target == '.' else target, files)
        if path == manifest or target.lstrip('/') == Path(manifest).name:
            return
    raise RuntimeError('trivy did not inspect the requested plan')


def _trivy_sources(root, files, data):
    modules = {Path(p).parent: p for p in files if p.endswith('.tf')}
    seen = set()
    for row in data['Results']:
        checks = row.get('Misconfigurations')
        if not checks:
            continue
        kind, raw = row['Type'].lower(), row['Target']
        if kind == 'yaml' and not any(check['ID'] == 'FACTORY-YAML-001' for check in checks):
            continue
        path = _tracked(root, raw, files)
        if path and FRAMEWORKS.get(kind) == _language(path):
            seen.add(path)
        elif kind == 'terraform' and Path(raw) in modules:
            # Clean checks may be grouped under the module directory.
            seen.add(modules[Path(raw)])
    return seen


def inspected(tool, root, files, data, manifest):
    """Return languages backed by actual scan paths. Plans never qualify source scans."""
    if tool == 'trivy' and manifest:
        _trivy_plan(root, files, data, manifest)
        return set()
    if tool == 'trivy':
        seen = _trivy_sources(root, files, data)
    elif tool == 'semgrep':
        seen = {_tracked(root, name, files) for name in data['paths']['scanned']}
    elif tool == 'bandit':
        seen = {_tracked(root, name, files) for name in data['metrics']}
        return {'python'} if any(_language(p) == 'python' for p in seen) else set()
    elif tool in ('golangci', 'govulncheck') and Path(manifest).name == 'go.mod':
        return {'go'}
    elif tool == 'tflint':
        return {'terraform'}
    elif tool == 'pip-audit' and manifest:
        return {'python'}
    else:
        return set()
    langs = {_language(path) for path in seen} - {None}
    missing = {_language(p) for p in files if p not in seen}
    return langs - (missing & {'shell', 'yaml'})
