"""Pure policy shared by offline analysis and the two GitHub evidence gates."""
import re
from pathlib import PurePosixPath
from urllib.parse import urlsplit

LANGUAGES = {'python', 'javascript', 'kotlin', 'go', 'terraform', 'dockerfile', 'shell', 'yaml'}
IAC = {'terraform', 'dockerfile', 'shell', 'yaml'}
TOOLS = {'sonar', 'semgrep', 'bandit', 'osv', 'pip-audit', 'govulncheck', 'golangci',
         'tflint', 'trivy'}
VERSIONS = {'go', 'sonar-scanner', 'golangci-lint', 'govulncheck', 'tflint', 'tflint-aws',
            'tflint-opa', 'trivy', 'osv-scanner', 'sonarqube', 'coverage', 'bandit', 'pip', 'pip-audit', 'zizmor',
            'semgrep', 'semgrep-rules'}
LIMITS = {'coverage_min': (80, 100),
          'duplication_max': (0, 3), 'max_issues': (0, 0)}
KEYS = set(LIMITS) | {'ratings', 'receipt_required', 'languages', 'tools', 'iac_no_coverage',
                      'exceptions_path', 'sonar_url', 'sonar_token_env', 'tool_versions'}


def require(condition, key):
    if not condition:
        raise ValueError(f'invalid quality.{key}')


def _mapping(values, keys, label):
    require(isinstance(values, dict), label)
    for key in sorted(keys):
        require(key in values, key)
    for key in sorted(set(values) - keys):
        raise ValueError(f'unknown or missing {label}.{key}')
    return values


def _names(raw, key):
    if isinstance(raw, str) and raw.startswith('[') and raw.endswith(']'):
        raw = [v.strip().strip('"\'') for v in raw[1:-1].split(',')]
    require(isinstance(raw, list) and all(isinstance(s, str) and s for s in raw)
            and len(set(raw)) == len(raw) > 0, key)
    return raw


def _validate_versions(pins):
    for key, value in _mapping(pins, VERSIONS, 'quality.tool_versions').items():
        pattern = {'sonarqube': 'library/sonarqube:community', 'semgrep-rules': '[a-f0-9]{40}',
                   'sonar-scanner': r'\d+(?:\.\d+){3}'}.get(key, r'\d+\.\d+\.\d+')
        require(isinstance(value, str) and re.fullmatch(pattern, value), f'tool_versions.{key}')


def policy(cfg):
    """Validate at point of use; neither discovery nor digest generation runs tools."""
    q = dict(_mapping(cfg.get('quality'), KEYS, 'quality'))
    for key, (low, high) in LIMITS.items():
        value = q.get(key)
        require(type(value) is int and low <= value <= high, key)
    require(q['ratings'] == 'A', 'ratings')
    require(q['receipt_required'] in ('true', True), 'receipt_required')
    for key, allowed in [('languages', LANGUAGES), ('iac_no_coverage', IAC)]:
        q[key] = _names(q[key], key)
        require(set(q[key]) == allowed, key)
    tools = _mapping(q['tools'], LANGUAGES, 'quality.tools')
    q['tools'] = {lang: _names(items, f'tools.{lang}') for lang, items in tools.items()}
    for lang, items in q['tools'].items():
        require(set(items) <= TOOLS and (lang == 'shell' or 'sonar' in items), f'tools.{lang}')
    _validate_versions(q['tool_versions'])
    path = q['exceptions_path']
    require(isinstance(path, str) and re.fullmatch(r'[\w./-]+', path) and not path.startswith('/')
            and '..' not in path.split('/'), 'exceptions_path')
    token = q['sonar_token_env']
    require(isinstance(token, str) and re.fullmatch(r'[A-Z_][A-Z_0-9]*', token), 'sonar_token_env')
    url = q['sonar_url']
    require(isinstance(url, str), 'sonar_url')
    if url:
        parts = urlsplit(url)
        require(parts.hostname and not (parts.username or parts.password or parts.query or parts.fragment)
                and (parts.scheme == 'https' or (parts.scheme == 'http' and parts.hostname in
                     ('127.0.0.1', 'localhost', '::1'))), 'sonar_url')
    return q


EXTENSIONS = {'.py': 'python', '.js': 'javascript', '.ts': 'javascript', '.tsx': 'javascript',
              '.kt': 'kotlin', '.kts': 'kotlin', '.go': 'go', '.tf': 'terraform', '.sh': 'shell',
              '.yaml': 'yaml', '.yml': 'yaml'}
MANIFESTS = {'javascript': ('package.json',), 'go': ('go.mod',),
             'kotlin': ('build.gradle', 'build.gradle.kts')}


def detect_languages(files, *, tracked=None):
    """Resolve manifests up the directory chain, including unchanged monorepo roots."""
    paths = set(files)
    tree = paths if tracked is None else set(tracked)
    found = set()
    for path in paths:
        p = PurePosixPath(path)
        lang = 'dockerfile' if p.name == 'Dockerfile' else EXTENSIONS.get(p.suffix.lower())
        if lang and (lang not in MANIFESTS or any(str(parent / name) in tree
                    for parent in p.parents for name in MANIFESTS[lang])):
            found.add(lang)
    return found


def required_tools(q, languages):
    return {tool for lang in languages if lang in LANGUAGES for tool in q['tools'][lang]}


def _values(line, label):
    require(line.startswith(label + ': '), label)
    content = line[len(label) + 2:]
    return [] if content == 'none' else content.split(',')


def _fields(line, label):
    parts = _values(line, label)
    fields = {}
    for part in parts:
        key, value = part.split('=', 1)
        fields[key] = value
    require(len(fields) == len(parts), label)
    return fields


def _validate_coverage(coverage, languages, q):
    if coverage.get('iac') == 'exempt' and languages & IAC:
        coverage.pop('iac')
    require(not (languages - IAC) - coverage.keys() and coverage.keys() <= languages, 'Coverage')
    for lang, value in coverage.items():
        if lang in IAC:
            require(value == 'exempt', 'Coverage')
        else:
            require(re.fullmatch(r'\d{1,3}(?:\.\d+)?', value)
                    and q['coverage_min'] <= float(value) <= 100, 'Coverage')


def validate_evidence(lines, languages, q, passed_jobs, local=False):
    """One receipt, no inferred tools, no rounded-up coverage and no duplicate fields."""
    names = _values(lines[2], 'Languages')
    require(set(names) == languages and len(names) == len(languages), 'Languages')
    coverage = _fields(lines[3], 'Coverage')
    _validate_coverage(coverage, languages, q)
    tools = _fields(lines[4], 'Tools')
    # The receipt names configured scanners plus Sonar's aggregate verdict when local.
    need = required_tools(q, languages)
    require(need <= set(tools) and set(tools) <= need | {'sonar'}, 'Tools')
    for tool, value in tools.items():
        if value == 'ci':
            require(tool == 'sonar' and tool in passed_jobs, 'Tools')
        else:
            require(value == 'local(0)', tool)
    if 'sonar' in need:
        # Shell-only trees have no Sonar analyzer; the mode check only applies when required.
        require((bool(q['sonar_url']) and local) == (tools['sonar'] == 'local(0)'), 'Tools')
    else:
        require('sonar' not in tools, 'Tools')
    count = re.fullmatch(r'Exceptions: (\d{1,9})', lines[5])
    require(count, 'Exceptions')
    return {'languages': len(names), 'tools': len(tools), 'exceptions': int(count[1])}
