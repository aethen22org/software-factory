#!/usr/bin/env python3
"""Cron entry point. Grant cleanup only to this daily process, never the profile."""
import os
import runpy
from pathlib import Path


if __name__ == "__main__":
    if Path(__file__).with_name("factory_watch.py").is_file():
        import factory_watch
        factory_watch.touch()
    os.environ["FACTORY_DAILY"] = "1"
    runpy.run_path(str(Path(__file__).with_name("daily-review.py")), run_name="__main__")
