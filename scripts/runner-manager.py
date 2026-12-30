#!/usr/bin/env python3
"""Host-only launcher for one disposable GitHub Actions runner at a time."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import re
import secrets
import sys
import time

import factory_config
import host_cli

ROOT = Path(__file__).resolve().parents[1]
REPO = "aethen22org/software-factory"
WORKFLOW = ".github/workflows/quality.yml"
LANES = ("factory-ci", "factory-sonar")
COMPOSE = ["docker", "compose", "-f", str(ROOT / "docker" / "compose.yml")]


def api(repo, path, method="GET", body=None, *, missing_ok=False):
    args = ["gh", "api", "--method", method, f"repos/{repo}{path}"]
    if body is not None:
        args += ["--input", "-"]
    try:
        result = host_cli.run(args, capture=True, data=json.dumps(body) if body is not None else None)
    except host_cli.CommandFailed as exc:
        status = exc.http_status
        if missing_ok and status == "HTTP 404":
            return None  # GitHub automatically removes an ephemeral runner after a job.
        reason = status or "gh failed"
        raise RuntimeError(f"GitHub {method} {path}: {reason}. Check gh authentication and admin access.") from None
    return json.loads(result) if result else None


def preflight(repo):
    if os.getenv("GITHUB_ACTIONS") or os.getenv("FACTORY_STAGE_WORKER"):
        raise RuntimeError("Run on the trusted operator host only.")
    if not re.fullmatch(r"aethen22org/[a-z0-9][a-z0-9_.-]*", repo):
        raise RuntimeError("Only same-organization repositories are supported")
    pin = factory_config.ci_workflow_pin(factory_config.parse_config(ROOT / "config.yaml"), repo)
    if not pin:
        raise RuntimeError("Repository has no approved workflow")
    info = api(repo, "")
    if (info["full_name"].lower() != repo or not info["private"] or not info["permissions"]["admin"]
            or not api(repo, "/actions/permissions")["enabled"]):
        raise RuntimeError("Expected a private repository with Actions enabled and repository admin access.")
    api(repo, "/actions/runners?per_page=1")
    host_cli.run([*COMPOSE, "config", "--quiet"])
    for query in (["info"], ["image", "inspect", "software-factory-ci:local"]):
        os_field = ".OSType" if query[0] == "info" else ".Os"
        result = host_cli.run(["docker", *query, "--format", "{{" + os_field + "}}"], capture=True)
        if result.strip() != "linux":
            raise RuntimeError("A Linux Docker engine and runner image are required.")
    print(f"Ready: {repo}, Linux Docker, local runner image and Compose", flush=True)
    return pin


def _queued_jobs(repo, record, pin):
    path = f"/actions/runs/{int(record['id'])}/attempts/{int(record['run_attempt'])}/jobs?per_page=100"
    page = api(repo, path)
    if page["total_count"] != len(page["jobs"]):
        raise RuntimeError("Incomplete job list")
    for job in page["jobs"]:
        if job["status"] != "queued":
            continue
        labels = {label.lower() for label in job["labels"]}
        if labels - {"self-hosted", "linux", "x64", *LANES}:
            continue
        head = record["head_sha"]
        lane = labels.intersection(LANES)
        if (len(lane) != 1 or not pin or record["path"] != WORKFLOW or record["event"] != "pull_request"
                or record["repository"]["full_name"].lower() != repo
                or record["head_repository"]["full_name"].lower() != repo
                or not re.fullmatch("[0-9a-f]{40}", head) or head != job["head_sha"]):
            raise RuntimeError("Unexpected queued runner job. Check GitHub Actions before registering.")
        yield head, lane.pop()


def queued_lane(repo, pin, preferred=None):
    """Labels route jobs. Only an approved workflow can trigger registration."""
    jobs = []
    for state in ("queued", "in_progress"):
        data = api(repo, f"/actions/runs?status={state}&per_page=100")
        if data["total_count"] != len(data["workflow_runs"]):
            raise RuntimeError("Too many active workflows to verify the queue")
        for record in data["workflow_runs"]:
            jobs.extend(_queued_jobs(repo, record, pin))
    if not jobs:
        return None
    pulls = api(repo, "/pulls?state=open&base=main&per_page=100")
    for head in {sha for sha, _ in jobs}:
        if not any(p["head"]["sha"] == head and p["head"]["repo"]["full_name"].lower() == repo for p in pulls):
            raise RuntimeError("Queued revision is no longer an open same-repository PR")
        factory_config.verify_ci_workflow(api(repo, f"/contents/{WORKFLOW}?ref={head}"), pin)
    return next((lane for _, lane in jobs if not preferred or lane == preferred), None)


def register(repo, project, label):
    return api(repo, "/actions/runners/generate-jitconfig", "POST", {
        "name": project, "runner_group_id": 1,
        "labels": ["self-hosted", "linux", "x64", label], "work_folder": "_work",
    })


async def listen(repo, compose, lane, jit, smoke):
    # The listener consumes and clears ACTIONS_RUNNER_INPUT_* before spawning
    # the worker. Never put JIT credentials in argv, Docker config or host files.
    command = "unset ACTIONS_RUNNER_PRINT_LOG_TO_STDOUT; "
    command += "read -r ACTIONS_RUNNER_INPUT_JITCONFIG; export ACTIONS_RUNNER_INPUT_JITCONFIG; "
    if lane == "factory-sonar":
        # Fresh, private Community Build only. quality_sonar.bootstrap immediately
        # replaces this factory default with a random password and mints a token.
        command += "export SONAR_BOOTSTRAP_PASSWORD=admin; "
    command += "exec ./bin/Runner.Listener run"
    args = [*compose, "exec", "-T", lane, "bash", "-ec", command]
    async with host_cli.process(args, stdin=asyncio.subprocess.PIPE) as proc:
        proc.stdin.write(jit["encoded_jit_config"].encode("ascii") + b"\n")
        await proc.stdin.drain()
        proc.stdin.close()
        if smoke:
            for _ in range(30):
                if proc.returncode is not None:
                    break
                record = await asyncio.to_thread(api, repo, f"/actions/runners/{jit['runner']['id']}")
                if record["status"] == "online":
                    print("GitHub confirmed disposable runner online", flush=True)
                    return
                await asyncio.sleep(2)
            raise RuntimeError("Smoke runner did not come online")
        if await proc.wait():
            raise RuntimeError("Runner exited unsuccessfully")


def launch(repo, lane, pin=None):
    project = "factory-" + secrets.token_hex(8)
    compose = [*COMPOSE, "-p", project]
    jit = None
    print(f"Starting {lane} ({project})", flush=True)
    try:
        host_cli.run([*compose, "up", "-d", "--wait", "--wait-timeout", "240", lane])
        # Image pulls and a Sonar cold start can outlast the queued job.
        if not queued_lane(repo, pin, lane) and pin:
            print("No matching job remains queued.")
            return
        jit = register(repo, project, lane if pin else project)
        asyncio.run(listen(repo, compose, lane, jit, smoke=not pin))
    finally:
        try:
            host_cli.run([*compose, "down", "--volumes"])
        finally:
            if jit:
                api(repo, f"/actions/runners/{int(jit['runner']['id'])}", "DELETE", missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="preflight only, no registration")
    mode.add_argument("--smoke", nargs="?", choices=LANES, const="factory-ci",
                      help="start lane, register, confirm online, then remove")
    mode.add_argument("--once", choices=LANES, help="serve one queued job on the named lane")
    mode.add_argument("--watch", action="store_true", help="serve queued jobs serially until stopped")
    parser.add_argument("--repo", default=REPO, type=str.lower, help="Enrolled private owner/repo")
    args = parser.parse_args()
    repo = args.repo
    pin = preflight(repo)
    if args.check:
        return
    with factory_config.file_lock(ROOT / "state" / "runner-manager.lock"):
        if args.smoke:
            launch(repo, args.smoke)
            return
        while True:
            lane = queued_lane(repo, pin, args.once)
            if args.once and not lane:
                raise RuntimeError(f"No verified {args.once} job queued")
            if lane:
                launch(repo, lane, pin)
            if args.once:
                return
            time.sleep(30 if not lane else 2)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
    except (OSError, RuntimeError, KeyError, TypeError, ValueError) as exc:
        sys.exit(f"Runner manager stopped: {exc}")
