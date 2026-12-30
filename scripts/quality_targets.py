"""Scanner evidence is not inferred from the languages requested on the command line."""
import re
from pathlib import Path

from quality_policy import EXTENSIONS

FRAMEWORKS = {'terraform': 'terraform', 'dockerfile': 'dockerfile', 'kubernetes': 'yaml',
              'openshift': 'yaml', 'github_actions': 'yaml', 'serverless': 'yaml',
              'cloudformation': 'yaml', 'azurearm': 'yaml', 'azure-arm': 'yaml', 'azure_resource_manager': 'yaml',
              'ansible': 'yaml', 'helm': 'yaml', 'kustomize': 'yaml', 'argo_workflows': 'yaml'}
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
    """Handle Checkov's leading slash and absolute Windows paths without suffix guesses."""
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


def _iac_targets(tool, data):
    if tool == 'checkov':
        for report in data if isinstance(data, list) else [data]:
            kind = report['check_type'].lower()
            for key in ('passed_checks', 'failed_checks'):
                for row in report['results'][key]:
                    if not row.get('check_id'):
                        raise ValueError('missing Checkov check identity')
                    yield kind, row['file_path']
    else:
        for row in data['Results']:
            if row.get('Misconfigurations'):
                yield row['Type'].lower(), row['Target']


def inspected(tool, root, files, data, manifest):
    """Return languages backed by actual scan paths. Plans never qualify source scans."""
    langs = set()
    if tool == 'semgrep':
        for name in data['paths']['scanned']:
            langs.add(_language(_tracked(root, name, files)))
    elif tool == 'bandit':
        for name in data['metrics']:
            if _language(_tracked(root, name, files)) == 'python':
                langs.add('python')
    elif tool in ('checkov', 'trivy'):
        plan_type = 'terraform_plan' if tool == 'checkov' else 'terraformplan'
        # A Kubernetes result cannot prove CI workflow coverage. The pinned
        # Checkov runner reports github_actions paths for individual checks.
        workflows = set()
        if tool == 'checkov' and not manifest:
            workflows = {p for p in files if Path(p).parent.as_posix() == '.github/workflows'
                         and _language(p) == 'yaml'}
        found = False
        for kind, raw in _iac_targets(tool, data):
            path = _tracked(root, raw, files)
            if manifest:
                # A single-file invocation may report a basename relative to its own root.
                if tool == 'trivy' and raw == '.':
                    # The target is the plan root module. Only the exact artifact
                    # path proves that Trivy scanned this particular plan.
                    path = _tracked(root, data['ArtifactName'], files)
                if kind == plan_type and (path == manifest or raw.lstrip('/') == Path(manifest).name):
                    found = True
            elif kind == 'github_actions':
                if path in workflows:
                    workflows.remove(path)
                    langs.add('yaml')
            elif path and kind in FRAMEWORKS and FRAMEWORKS[kind] == _language(path):
                langs.add(FRAMEWORKS[kind])
            elif (tool == 'trivy' and kind == 'terraform'
                  and any(p.endswith('.tf') and Path(p).parent == Path(raw) for p in files)):
                # Clean Terraform checks can be grouped under the module directory.
                langs.add('terraform')
        if manifest and not found:
            raise RuntimeError(f'{tool} did not inspect the requested plan')
        if workflows:
            raise RuntimeError('Checkov did not inspect every tracked GitHub Actions workflow')
    elif tool in ('golangci', 'govulncheck') and Path(manifest).name == 'go.mod':
        langs.add('go')
    elif tool == 'tflint':
        langs.add('terraform')
    elif tool == 'pip-audit' and manifest:
        langs.add('python')
    return langs - {None}
