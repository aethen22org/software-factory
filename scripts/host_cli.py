"""Shell-free host commands for the disposable runner and the isolated review pilot."""
import asyncio
from contextlib import asynccontextmanager
import os
from pathlib import Path
import re
import shutil


class CommandFailed(RuntimeError):
    """Keep stderr, which can include GitHub responses, out of exception text."""

    def __init__(self, tool, status, stderr):
        super().__init__(f"{tool} exited with status {status}")
        match = re.search(rb"HTTP \d{3}", stderr or b"")
        self.http_status = match[0].decode("ascii") if match else None


def _executable(tool):
    # Never resolve a program from a checkout or an implicit current-directory search.
    search = [p for p in os.get_exec_path() if Path(p).is_absolute() and Path(p).resolve() != Path.cwd()]
    binary = tool + (".exe" if os.name == "nt" else "")
    path = shutil.which(binary, path=os.pathsep.join(search))
    if not path or not Path(path).is_absolute() or Path(path).parent.resolve() == Path.cwd():
        raise RuntimeError(f"Cannot find {binary} on the host PATH")
    return path


async def _start(args, **streams):
    match args:
        case ["gh", "api", *rest]:
            return await asyncio.create_subprocess_exec(_executable("gh"), "api", *rest, **streams)
        case ["docker", "compose", *rest]:
            return await asyncio.create_subprocess_exec(_executable("docker"), "compose", *rest, **streams)
        case ["docker", "info", *rest]:
            return await asyncio.create_subprocess_exec(_executable("docker"), "info", *rest, **streams)
        case ["docker", "image", "inspect", *rest]:
            return await asyncio.create_subprocess_exec(_executable("docker"), "image", "inspect", *rest, **streams)
        case ["docker", "build", *rest]:
            return await asyncio.create_subprocess_exec(_executable("docker"), "build", *rest, **streams)
        case ["docker", "run", *rest]:
            return await asyncio.create_subprocess_exec(_executable("docker"), "run", *rest, **streams)
        case _:
            raise ValueError("Unsupported host command")


@asynccontextmanager
async def process(args, *, stdin=None, stdout=None, stderr=None):
    """Own and reap one direct child, including on cancellation or protocol failure."""
    proc = await _start(args, stdin=stdin, stdout=stdout, stderr=stderr, limit=128000)
    try:
        yield proc
    finally:
        if proc.returncode is None:
            try:
                proc.terminate()
            except ProcessLookupError:
                pass  # the child exited between observation and termination
            await proc.communicate()


async def _run(args, capture, data):
    output = asyncio.subprocess.PIPE if capture else None
    stdin = asyncio.subprocess.PIPE if data is not None else asyncio.subprocess.DEVNULL
    async with process(args, stdin=stdin, stdout=output, stderr=output) as proc:
        out, err = await proc.communicate(data.encode() if data is not None else None)
        if proc.returncode:
            raise CommandFailed(args[0], proc.returncode, err)
        return out.decode() if out is not None else None


def run(args, *, capture=False, data=None):
    return asyncio.run(_run(args, capture, data))
