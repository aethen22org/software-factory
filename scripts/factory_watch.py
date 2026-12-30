"""Lease one host-side runner manager to the installed Hermes factory jobs."""
import asyncio
import json
import os
from pathlib import Path
import sys
import time

import factory_config
import runtime_surface

REPO = "aethen22org/software-factory"
SCRIPTS = Path(__file__).resolve().parent
MANAGER = "runner-manager.py"
JOBS = {
    "factory-scan.py": ("software-factory-tick", "monitor_script"),
    "daily-review-job.py": ("software-factory-daily-review", "script"),
}
HEARTBEAT_SECONDS = 150


def compose_file():
    return SCRIPTS.parent / "runtime" / "software-factory" / "runner-compose.yml"


def state_file(name):
    return Path(factory_config.state_path(SCRIPTS / MANAGER)) / name


def _enabled(script):
    name, field = JOBS[script]
    jobs = runtime_surface._load_store(SCRIPTS.parent, "live_jobs")["jobs"]
    matches = [job for job in jobs if isinstance(job, dict) and job.get("name") == name]
    return (len(matches) == 1 and matches[0].get(field) == script
            and matches[0].get("enabled") is True and matches[0].get("state") != "paused")


def _installed_pin(script):
    if script not in JOBS or os.getenv("GITHUB_ACTIONS") or os.getenv("FACTORY_STAGE_WORKER"):
        return None
    home = Path(factory_config.default_hermes_home()).absolute()
    if SCRIPTS != home / "scripts" or (home / ".git").exists():
        return None
    marker = SCRIPTS / factory_config.MARKER_NAME
    files = (marker, SCRIPTS / script, SCRIPTS / MANAGER, compose_file())
    if any(not path.is_file() or runtime_surface.redirected(path) for path in files):
        return None
    cfg = factory_config.parse_config(marker)
    if factory_config.is_factory_config(cfg) and _enabled(script):
        return factory_config.ci_workflow_pin(cfg, REPO)
    return None


def active_pin():
    """Recheck the live source job and installed pin before accepting more work."""
    try:
        beat = json.loads(state_file("runner-manager.heartbeat").read_text(encoding="utf-8"))
        if 0 <= time.time() - beat["at"] <= HEARTBEAT_SECONDS:
            return _installed_pin(beat["script"])
    except (OSError, KeyError, TypeError, ValueError):
        return None
    return None


async def _start_posix():
    # The manager forks before polling. Reap only the short-lived session leader.
    null = asyncio.subprocess.DEVNULL
    leader = await asyncio.create_subprocess_exec(
        sys.executable, "-E", "-s", "-B", MANAGER, "--factory", cwd=SCRIPTS,
        start_new_session=True, stdin=null, stdout=null, stderr=null)
    await leader.wait()


def _start():
    # No shell, inherited monitor pipes, or user-supplied arguments.
    if os.name == "nt":
        import _winapi
        process, thread, _, _ = _winapi.CreateProcess(
            sys.executable, "python.exe -E -s -B runner-manager.py --factory",
            None, None, False, _winapi.DETACHED_PROCESS, None, str(SCRIPTS), None)
        _winapi.CloseHandle(thread)
        _winapi.CloseHandle(process)
    else:
        asyncio.run(_start_posix())


def touch():
    """Renew even while busy. A stopped manager can be relaunched on the next tick."""
    if len(sys.argv) != 1:
        return
    caller = Path(sys.argv[0]).absolute()
    try:
        if caller.parent != SCRIPTS or not _installed_pin(caller.name):
            return
        beat = state_file("runner-manager.heartbeat")
        beat.parent.mkdir(parents=True, exist_ok=True)
        factory_config.save_json(beat, {"at": time.time(), "script": caller.name})
        with factory_config.file_lock(state_file("runner-manager.lock")):
            _start()
    except (OSError, TypeError, ValueError):
        return  # Lock contention or a local outage must never disrupt the monitor.
