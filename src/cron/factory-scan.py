"""Hermes monitor adapter."""
import asyncio
from factory_entry import launch

if __name__ == "__main__":
    raise SystemExit(asyncio.run(launch("factory-scan")))
