"""One restricted environment for external scanners and a project's own tests.

A worker's environment carries the factory's tokens and live locations. Nothing here may
reach a scanner, a build or a repository's test suite: only the OS/toolchain variables below
travel, plus the explicitly forwarded tool settings.
"""
import os
import re
from pathlib import Path

ALLOWED = {'PATH', 'PATHEXT', 'SYSTEMROOT', 'COMSPEC', 'HOME', 'USERPROFILE', 'TMP', 'TEMP',
           'TMPDIR', 'LOCALAPPDATA', 'APPDATA', 'LANG', 'GOPATH', 'GOCACHE', 'GOMODCACHE',
           'GOPROXY', 'JAVA_HOME', 'VIRTUAL_ENV', 'SSL_CERT_FILE', 'REQUESTS_CA_BUNDLE'}
# Tool settings the pinned adapters need. Credentials are never forwarded implicitly:
# a Sonar token arrives through build(extra=...), never from os.environ.
FORWARDED = ('FACTORY_SEMGREP_RULES', 'TFLINT_PLUGIN_DIR', 'TRIVY_CACHE_DIR', 'GOVULNDB')


def sonar_command(options, cwd):
    """Resolve the noarch distribution's Windows launcher, never a project-local command."""
    if os.name != 'nt':
        return ['sonar-scanner', *options]
    for folder in os.environ.get('PATH', '').split(os.pathsep):
        path = Path(folder.strip('"')) / 'sonar-scanner.bat'
        if not path.is_absolute() or not path.is_file() or path.resolve().parent == cwd.resolve():
            continue
        # Windows executes a batch launcher via cmd even when shell=False.
        if any(re.search(r'[&|<>^%!"\r\n]', str(s)) for s in (path, cwd, *options)):
            raise ValueError('unsafe Sonar launcher argument')
        return [str(path.resolve()), *options]
    raise FileNotFoundError('sonar-scanner.bat not on the toolchain PATH')


def build(extra=None):
    env = {k: v for k, v in os.environ.items() if k.upper() in ALLOWED}
    env.update(GIT_TERMINAL_PROMPT='0', GOTOOLCHAIN='local', PYTHONUTF8='1',
               PIP_NO_INPUT='1', SEMGREP_SEND_METRICS='off')
    if os.environ.get('GIT_ALLOW_PROTOCOL') == 'file':
        env['GIT_ALLOW_PROTOCOL'] = 'file'
    for name in FORWARDED:
        value = os.environ.get(name)
        if value:
            env[name] = value
    for name, value in (extra or {}).items():
        if re.fullmatch('[A-Z_][A-Z_0-9]*', str(name)) and value:
            env[str(name)] = str(value)
    return env
