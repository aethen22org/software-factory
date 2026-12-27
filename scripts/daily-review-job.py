#!/usr/bin/env python3
"""Cron entry point. Grant cleanup only to this daily process, never the profile."""
import os
import runpy
from pathlib import Path


if __name__ == "__main__":
    os.environ["FACTORY_DAILY"] = "1"
    runpy.run_path(str(Path(__file__).with_name("daily-review.py")), run_name="__main__")
