#!/usr/bin/env python3
"""Host-only launcher for one disposable GitHub Actions runner at a time."""
import argparse
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import time

import factory_config

ROOT = Path(__file__).resolve().parents[1]
REPO = "aethen22org/software-factory"
WORKFLOW = ".github/workflows/quality.yml"
LANES = ("factory-ci", "factory-sonar")
COMPOSE = ["docker", "compose", "-f", str(ROOT / "docker" / "compose.yml")]


def run(argv, *, capture=False, data=None):
    """Execute local CLI arguments directly. Only the API transport carries secret responses."""
    return subprocess.run(argv, text=True, capture_output=capture, input=data, check=True).stdout


def api(path, method="GET", body=None, *, missing_ok=False):
    args = ["gh", "api", "--method", method, f"repos/{REPO}{path}"]
    if body is not None:
        args += ["--input", "-"]
    try:
        result = run(args, capture=True, data=json.dumps(body) if body is not None else None)
    except subprocess.CalledProcessError as exc:
        status = re.search(r"HTTP [0-9]{3}", exc.stderr or "")
        if missing_ok and status and status[0] == "HTTP 404":
            return None  # GitHub automatically removes an ephemeral runner after a job.
        reason = status[0] if status else "gh failed"
        raise RuntimeError(f"GitHub {method} {path}: {reason}. Check gh authentication and admin access.") from None
    return json.loads(result) if result else None


def preflight():
    if os.getenv("GITHUB_ACTIONS") or os.getenv("FACTORY_STAGE_WORKER"):
        raise RuntimeError("Run on the trusted operator host only.")
    repo = api("")
    if (repo["full_name"] != REPO or not repo["private"] or not repo["permissions"]["admin"]
            or not api("/actions/permissions")["enabled"]):
        raise RuntimeError("Expected a private repository with Actions enabled and repository admin access.")
    api("/actions/runners?per_page=1")
    run([*COMPOSE, "config", "--quiet"])
    for query in (["info"], ["image", "inspect", "software-factory-ci:local"]):
        os_field = ".OSType" if query[0] == "info" else ".Os"
        result = run(["docker", *query, "--format", "{{" + os_field + "}}"], capture=True)
        if result.strip() != "linux":
            raise RuntimeError("A Linux Docker engine and runner image are required.")
    print(f"Ready: {REPO}, Linux Docker, local runner image and Compose", flush=True)


def queued_lane(pin, preferred=None):
    """Labels route jobs, they do not authorize a workflow. Check before registering."""
    jobs = []
    for state in ("queued", "in_progress"):
        data = api(f"/actions/runs?status={state}&per_page=100")
        if data["total_count"] > len(data["workflow_runs"]):
            raise RuntimeError("Too many active workflows to verify the queue")
        for run in data["workflow_runs"]:
            path = f"/actions/runs/{int(run['id'])}/attempts/{int(run['run_attempt'])}/jobs?per_page=100"
            page = api(path)
            if page["total_count"] > len(page["jobs"]):
                raise RuntimeError("Incomplete job list")
            for job in page["jobs"]:
                if job["status"] != "queued":
                    continue
                labels = {label.lower() for label in job["labels"]}
                if labels - {"self-hosted", "linux", "x64", *LANES}:
                    continue
                head = run["head_sha"]
                lane = labels.intersection(LANES)
                if (len(lane) != 1 or not pin
                        or run["path"] != WORKFLOW or run["event"] != "pull_request"
                        or run["repository"]["full_name"] != REPO or run["head_repository"]["full_name"] != REPO
                        or not re.fullmatch("[0-9a-f]{40}", head) or head != job["head_sha"]):
                    raise RuntimeError("Unexpected queued runner job. Check GitHub Actions before registering.")
                jobs.append((head, lane.pop()))
    if not jobs:
        return None
    pulls = api("/pulls?state=open&base=main&per_page=100")
    for head in {sha for sha, _ in jobs}:
        if not any(p["head"]["sha"] == head and p["head"]["repo"]["full_name"] == REPO for p in pulls):
            raise RuntimeError("Queued revision is no longer an open same-repository PR")
        factory_config.verify_ci_workflow(api(f"/contents/{WORKFLOW}?ref={head}"), pin)
    return next((lane for _, lane in jobs if not preferred or lane == preferred), None)


def register(project, label):
    return api("/actions/runners/generate-jitconfig", "POST", {
        "name": project, "runner_group_id": 1,
        "labels": ["self-hosted", "linux", "x64", label], "work_folder": "_work",
    })


def listen(compose, lane, jit, smoke):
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
    with subprocess.Popen(args, stdin=subprocess.PIPE) as proc:
        try:
            proc.stdin.write(jit["encoded_jit_config"].encode("ascii") + b"\n")
            proc.stdin.close()
            if smoke:
                for _ in range(30):
                    if proc.poll() is not None:
                        break
                    if api(f"/actions/runners/{jit['runner']['id']}")["status"] == "online":
                        print("GitHub confirmed disposable runner online", flush=True)
                        return
                    time.sleep(2)
                raise RuntimeError("Smoke runner did not come online")
            if proc.wait():
                raise RuntimeError("Runner exited unsuccessfully")
        finally:
            if proc.poll() is None:
                proc.terminate()


def launch(lane, pin=None):
    project = "factory-" + secrets.token_hex(8)
    compose = [*COMPOSE, "-p", project]
    jit = None
    print(f"Starting {lane} ({project})", flush=True)
    try:
        run([*compose, "up", "-d", "--wait", "--wait-timeout", "240", lane])
        # Image pulls and a Sonar cold start can outlast the queued job.
        if not queued_lane(pin, lane) and pin:
            print("No matching job remains queued.")
            return
        jit = register(project, lane if pin else project)
        listen(compose, lane, jit, smoke=not pin)
    finally:
        try:
            run([*compose, "down", "--volumes"])
        finally:
            if jit:
                api(f"/actions/runners/{int(jit['runner']['id'])}", "DELETE", missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="preflight only, no registration")
    mode.add_argument("--smoke", nargs="?", choices=LANES, const="factory-ci",
                      help="start lane, register, confirm online, then remove")
    mode.add_argument("--once", choices=LANES, help="serve one queued job on the named lane")
    mode.add_argument("--watch", action="store_true", help="serve queued jobs serially until stopped")
    args = parser.parse_args()
    preflight()
    if args.check:
        return
    with factory_config.file_lock(ROOT / "state" / "runner-manager.lock"):
        if args.smoke:
            launch(args.smoke)
            return
        pin = factory_config.ci_workflow_pin(factory_config.parse_config(ROOT / "config.yaml"), REPO)
        if not pin:
            raise RuntimeError("Repository has no approved workflow")
        while True:
            lane = queued_lane(pin, args.once)
            if args.once and not lane:
                raise RuntimeError(f"No verified {args.once} job queued")
            if lane:
                launch(lane, pin)
            if args.once:
                return
            time.sleep(30 if not lane else 2)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
    except (OSError, RuntimeError, subprocess.SubprocessError, KeyError, TypeError, ValueError) as exc:
        sys.exit(f"Runner manager stopped: {exc}")
