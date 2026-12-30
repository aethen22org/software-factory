"""Hermes runs Python or Bash entry files. Keep the process exit code and streams."""
import asyncio
import os
from pathlib import Path
import sys


async def launch(command):
    home = Path(__file__).resolve().parents[1]
    binary = home / "runtime" / "software-factory" / "bin" / ("factory.exe" if os.name == "nt" else "factory")
    if command == "factory-scan":
        child = await asyncio.create_subprocess_exec(binary, "factory-scan", *sys.argv[1:])
    elif command == "daily-review-job":
        child = await asyncio.create_subprocess_exec(binary, "daily-review-job", *sys.argv[1:])
    else:
        raise ValueError("unknown cron entry")
    return await child.wait()
