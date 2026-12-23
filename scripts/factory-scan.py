#!/usr/bin/env python3
"""Software Factory tick scan: deterministic, no LLM.

Runs every tick from Hermes cron (script + monitor). It is allowed to WRITE GitHub labels
because stage detection must not depend on an agent round-trip:

  - new issue opened by the gate owner        -> factory:queued            (kick-off waits for accept phrase)
  - new issue opened by someone else          -> factory:waiting-acceptance
  - gate signals (approve/revise/abort) counted ONLY from labels whose labeling actor is the
    gate owner, or comments authored by the gate owner, matched exactly
  - items carrying a working label are skipped unless the run is stale

Output is a sorted digest with no timestamps, so `monitor` can skip the agent run when
nothing changed. GitHub labels are the authoritative state; ledger.json is a cache.
"""
import hashlib
import json
import os
import subprocess
import sys
from datetime import datetime, timezone

CONFIG = os.environ.get("FACTORY_CONFIG", r"C:\github\software-factory\config.yaml")
LEDGER = os.environ.get("FACTORY_LEDGER", r"C:\github\software-factory\state\ledger.json")
PROGRESS = os.environ.get("FACTORY_PROGRESS", r"C:\github\software-factory\logs\progress.jsonl")

QUEUED = "factory:queued"
WAIT_ACCEPT = "factory:waiting-acceptance"
DONE = "factory:done"
BLOCKED = "factory:blocked"
ESCALATED = "factory:escalated"
BOT_MARKER = "<!-- factory-bot -->"     # comments the pipeline posts must carry this

ALL_FACTORY_PREFIX = "factory:"


def _projects_token():
    """Projects GraphQL needs read:project, which gh's OAuth token cannot grant.
    The fine-grained PAT lives in Hermes' .env and is used ONLY for GraphQL, so REST calls
    keep the OAuth token (which can reach private repos the PAT cannot)."""
    if os.environ.get("GH_PROJECTS_TOKEN"):
        return os.environ["GH_PROJECTS_TOKEN"]
    home = os.environ.get("HERMES_HOME") or r"C:\Users\aethe\AppData\Local\hermes"
    envp = os.path.join(home, ".env")
    if not os.path.isfile(envp):
        return None
    for line in open(envp, encoding="utf-8"):
        if line.startswith("GH_PROJECTS_TOKEN=") or line.startswith("GH_TOKEN="):
            return line.split("=", 1)[1].strip()
    return None


def graphql(query, timeout=90):
    """Raw curl for GraphQL, with the projects PAT as a bearer token."""
    tok = _projects_token()
    if not tok:
        return False, "no projects token in .env (GH_PROJECTS_TOKEN)"
    try:
        p = subprocess.run(
            ["curl", "-s", "-X", "POST", "https://api.github.com/graphql",
             "-H", f"Authorization: bearer {tok}",
             "-H", "Content-Type: application/json",
             "--data", json.dumps({"query": query})],
            capture_output=True, text=True, timeout=timeout)
    except Exception as e:                                   # noqa: BLE001
        return False, f"{type(e).__name__}: {e}"
    if p.returncode != 0:
        return False, (p.stderr or p.stdout).strip()[:400]
    try:
        return True, json.loads(p.stdout)
    except json.JSONDecodeError:
        return False, p.stdout[:400]


def run(args, timeout=60):
    """gh CLI call -> (ok, parsed json or text)."""
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    except Exception as e:                                   # noqa: BLE001
        return False, f"{type(e).__name__}: {e}"
    if p.returncode != 0:
        return False, (p.stderr or p.stdout).strip()[:400]
    body = p.stdout.strip()
    if not body:
        return True, None
    try:
        return True, json.loads(body)
    except json.JSONDecodeError:
        return True, body


def load_config():
    """Stdlib-only YAML subset: nested maps of scalars, comments ignored.
    yaml is not guaranteed in the interpreter that runs cron scripts, so no imports."""
    root = {}
    stack = [(-1, root)]                     # (indent of keys living in this dict, dict)
    for raw in open(CONFIG, encoding="utf-8"):
        line = raw.rstrip()
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        while len(stack) > 1 and indent <= stack[-1][0]:
            stack.pop()
        key, _, val = stripped.partition(":")
        val = val.strip()
        if " #" in val:                       # drop trailing inline comment
            val = val.split(" #", 1)[0].strip()
        cur = stack[-1][1]
        if val == "":
            child = {}
            cur[key] = child
            stack.append((indent, child))
        elif val.isdigit():
            cur[key] = int(val)
        else:
            cur[key] = val.strip('"').strip("'")
    return root


def add_label(repo, num, label):
    """Porcelain, not raw REST: gh issue edit handles label creation."""
    return run(["gh", "issue", "edit", str(num), "--repo", repo, "--add-label", label])


def load_ledger():
    if os.path.exists(LEDGER):
        try:
            return json.load(open(LEDGER, encoding="utf-8"))
        except json.JSONDecodeError:
            return {}
    return {}


def save_ledger(led):
    tmp = LEDGER + ".tmp"
    json.dump(led, open(tmp, "w", encoding="utf-8"), indent=2)
    os.replace(tmp, LEDGER)


def repo_list(cfg):
    owners = cfg.get("owners") or {}
    repos, errs = [], []
    ok, data = run(["gh", "repo", "list", owners.get("personal", "aethen22"),
                    "--json", "nameWithOwner"])
    if ok and isinstance(data, list):
        repos += [r["nameWithOwner"] for r in data]
    else:
        errs.append(f"personal repos: {data}")
    org = owners.get("org")
    if org:
        ok, data = run(["gh", "api", f"orgs/{org}/repos",
                        "--jq", "[.[].full_name]"])
        if ok and isinstance(data, list):
            repos += [r for r in data if r not in repos]
        else:
            errs.append(f"org repos: {data}")
    return sorted(set(repos)), errs


def labels_of(item):
    return [l["name"] for l in item.get("labels", [])]


def same_login(a, b):
    """GitHub logins are case-insensitive on the wire; compare folded."""
    return (a or "").lower() == (b or "").lower()


def phase_from_labels(labels):
    """Label set -> phase. Working labels win, then approvals, then queue markers."""
    f = [l for l in labels if l.startswith(ALL_FACTORY_PREFIX)]
    for l in f:
        if l.startswith("factory:working-"):
            return l[len("factory:working-"):] + "-in-flight"
    if DONE in f or BLOCKED in f:
        return "terminal"
    if ESCALATED in f:
        return "escalated"
    if "factory:review" in f:
        return "review"
    if "factory:ready-to-merge" in f:
        return "await-merge"
    if "factory:coding" in f:
        return "coding"
    if "factory:spec-approval" in f:
        return "await-spec-approval"
    if "factory:spec" in f:
        return "spec"
    if "factory:awaiting-approval" in f:
        return "await-triage-approval"
    if "factory:triage" in f:
        return "triage"
    if WAIT_ACCEPT in f:
        return "await-owner-acceptance"
    if QUEUED in f:
        return "queued"
    return "untracked"


def issue_events_actor_label(repo, num, want_label, gate_owner):
    """Did the gate owner add this label? GitHub exposes actor on issue events."""
    ok, data = run(["gh", "api", f"repos/{repo}/issues/{num}/events", "--jq",
                    '[.[] | select(.event=="labeled" or .event=="unlabeled")]'])
    if not ok or not isinstance(data, list):
        return False
    for ev in data:
        added = (ev.get("event") == "labeled"
                 and (ev.get("label") or {}).get("name") == want_label)
        actor = (ev.get("actor") or {}).get("login") or (ev.get("user") or {}).get("login")
        if added and same_login(actor, gate_owner):
            return True
    return False


def latest_owner_comment(repo, num, gate_owner, limit=1200):
    """Newest comment from the gate owner that is not pipeline-authored. Context only,
    never a command -- plain prose like 'resolve risks' is guidance for the worker."""
    ok, data = run(["gh", "api", "--paginate", f"repos/{repo}/issues/{num}/comments"])
    if not ok or not isinstance(data, list):
        return ""
    for c in reversed(data):
        if not same_login((c.get("user") or {}).get("login"), gate_owner):
            continue
        body = c.get("body") or ""
        if BOT_MARKER in body:
            continue
        return body[:limit]
    return ""


def gate_comment(repo, num, gate_owner, approve_comments, revise_prefix):
    """Latest gate signal authored by the gate owner, matched exactly.

    The factory posts comments with the same account as the owner (gh uses their token),
    so bot comments are marked with BOT_MARKER and never counted as commands. Only the
    first non-empty line of a comment can be a command -- quoting a gate phrase inside a
    longer report must not trigger a stage."""
    ok, data = run(["gh", "api", "--paginate", f"repos/{repo}/issues/{num}/comments"])
    if not ok or not isinstance(data, list):
        return None
    signals = []
    for c in data:
        if not same_login((c.get("user") or {}).get("login"), gate_owner):
            continue                                   # anyone else's comment is data, never a command
        body = c.get("body") or ""
        if BOT_MARKER in body:
            continue                                   # written by the pipeline itself
        first = ""
        for line in body.splitlines():
            if line.strip():
                first = line.strip().lower()
                break
        if not first:
            continue
        if approve_comments.get("kickoff", "").lower() == first:
            signals.append(("kickoff", c.get("id")))
        elif first.startswith(revise_prefix.lower() + ":"):
            notes = body.split("\n", 1)[1].strip() if "\n" in body else first[len(revise_prefix) + 1:]
            signals.append(("revise:" + notes, c.get("id")))
        else:
            for name, text in approve_comments.items():
                if text and first == text.lower():
                    signals.append((name, c.get("id")))
    if not signals:
        return None
    return signals[-1]                                # newest wins


def scan_issues(cfg, repos, led):
    lines, work = [], []
    gate_owner = cfg.get("gate_owner", "aethen22")
    approve = cfg.get("approve_comments", {})
    for repo in repos:
        ok, items = run(["gh", "api", "--paginate", f"repos/{repo}/issues",
                         "--jq", '[.[] | select(.pull_request == null)]'])
        if not ok:
            lines.append(f"SCAN-ERROR {repo} {items}")
            continue
        for it in items:
            num = it["number"]
            key = f"{repo}#{num}"
            labels = labels_of(it)
            author = (it.get("user") or {}).get("login")
            if not labels:
                target = QUEUED if same_login(author, gate_owner) else WAIT_ACCEPT
                ok, err = add_label(repo, num, target)
                if not ok:
                    lines.append(f"SCAN-ERROR {key} label {err}")
                    continue
                labels = [target]
            phase = phase_from_labels(labels)

            # approvals may arrive as labels (actor-verified) or exact comments
            approved = {}
            for stage, lab in cfg.get("approve_labels", {}).items():
                if lab in labels and issue_events_actor_label(repo, num, lab, gate_owner):
                    approved[stage] = True
            sig = gate_comment(repo, num, gate_owner, approve, cfg.get("revise_prefix", ""))

            if phase == "await-owner-acceptance" and sig and sig[0] == "kickoff":
                action = "kickoff->triage"
            elif phase == "queued" and same_login(author, gate_owner):
                action = "start-triage"        # your own issue starts the workflow without a comment
            elif phase == "queued" and sig and sig[0] == "kickoff":
                action = "kickoff->triage"
            elif phase == "await-triage-approval" and approved.get("triage"):
                action = "approve-triage->spec"
            elif phase == "await-spec-approval" and approved.get("spec"):
                action = "approve-spec->coding"
            elif phase == "await-merge" and approved.get("merge"):
                action = "approve-merge->merge"
            elif phase == "await-triage-approval" and sig and sig[0].startswith("revise"):
                action = "revise-triage"
            elif phase == "await-spec-approval" and sig and sig[0].startswith("revise"):
                action = "revise-spec"
            elif sig and sig[0] == "abort":
                action = "abort"
            elif phase == "untracked":
                action = "label-queue"
            else:
                action = "none"

            entry = led.get(key, {})
            # in-flight: verify the worker process is actually alive, not just the label
            if phase.endswith("-in-flight"):
                stage = phase.split("-")[0]
                pid = entry.get("pid")
                dead = False
                if pid:
                    try:
                        os.kill(int(pid), 0)
                    except (OSError, ValueError):
                        dead = True
                started = entry.get("run_started_at")
                if dead:
                    if run_finished(entry):
                        action = f"collect-{stage}"     # worker exited normally; agent reads its output
                    elif int(entry.get("run_attempt", 1)) + 1 > MAX_STAGE_ATTEMPTS:
                        action = f"cap-{stage}->{BLOCKED}"
                    else:
                        action = f"orphan-{stage}->respawn"
                elif not started:
                    action = f"stale-orphan-{stage}"
                else:
                    age = (datetime.now(timezone.utc) -
                           datetime.fromisoformat(started)).total_seconds() / 60
                    limit = int(cfg.get("stale_working_minutes", 40))
                    if age > limit:
                        action = f"stale-{stage}->{BLOCKED}"
            lines.append(f"{key} {phase} {action}")
            if action != "none":
                work.append({"key": key, "repo": repo, "number": num, "phase": phase,
                             "action": action, "approved": approved, "signal": sig})
    return lines, work


PROJECT_STATUS_PHASE = {
    "backlog": "queued",
    "triage": "triage",
    "approved": "approved",
    "building": "coding",
    "review": "review",
    "done": "terminal",
}


def scan_projects(cfg, led):
    """Org Projects v2 through GraphQL. REST needs read:project, which gh's OAuth token
    cannot grant; a fine-grained PAT answers GraphQL fine. Draft cards opened by the gate
    owner are new-repository requests; cards linked to issues follow the issue pipeline."""
    org = (cfg.get("owners") or {}).get("org")
    if not org:
        return [], []
    gate_owner = cfg.get("gate_owner", "aethen22")
    q = (
        '{ organization(login: "%s") { projectsV2(first: 10) { nodes { number title '
        'items(first: 50) { nodes { id type isArchived createdAt creator { login } '
        'content { __typename ... on Issue { title number repository { nameWithOwner } } '
        '... on DraftIssue { title } } '
        'status: fieldValueByName(name: "Status") { __typename '
        '... on ProjectV2ItemFieldSingleSelectValue { name } } '
        'complexity: fieldValueByName(name: "Complexity") { __typename '
        '... on ProjectV2ItemFieldSingleSelectValue { name } } '
        'worktype: fieldValueByName(name: "Work type") { __typename '
        '... on ProjectV2ItemFieldSingleSelectValue { name } } '
        'target: fieldValueByName(name: "Target repo") { __typename '
        '... on ProjectV2ItemFieldTextValue { text } } '
        '} } } } } }' % org
    )
    ok, data = graphql(q, timeout=90)
    if not ok:
        return [f"SCAN-ERROR projects {data}"], []
    nodes = ((data.get("data") or {}).get("organization") or {}).get("projectsV2", {})
    projects = nodes.get("nodes") or []
    if not projects:
        return ["PROJECTS none"], []
    lines, work = [], []
    for prj in projects:
        n = prj.get("number")
        for item in prj.get("items", {}).get("nodes") or []:
            cid = item.get("id")
            key = f"project:{org}/{n}/card/{cid}"
            if item.get("isArchived"):
                lines.append(f"{key} archived none")
                continue
            itype = item.get("type")
            status = ((item.get("status") or {}).get("name") or "Backlog").lower()
            phase = PROJECT_STATUS_PHASE.get(status, "queued")
            creator = (item.get("creator") or {}).get("login")
            title = ((item.get("content") or {}).get("title") or "").strip()
            lines.append(f"{key} {phase} {itype}")
            if itype == "DRAFT_ISSUE" and same_login(creator, gate_owner) and phase == "queued":
                work.append({"key": key, "project": f"{org}/{n}", "card": cid,
                             "title": title, "action": "triage-new-repo"})
    return lines, work


def log_progress(event):
    """Append-only job log, one JSON line per event. Read by scripts/daily-review.py."""
    event.setdefault("ts", datetime.now(timezone.utc).isoformat())
    try:
        with open(PROGRESS, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(event, sort_keys=True) + "\n")
    except OSError:
        pass


def run_finished(entry):
    """A worker that exited normally ends with Hermes' session footer. A worker killed
    mid-tool-call has no footer -- that is a real orphan, not a completed stage."""
    out = (entry.get("run_out") or "").replace("\\", "/")
    if not os.path.isfile(out):
        return False
    try:
        size = os.path.getsize(out)
        with open(out, "r", encoding="utf-8", errors="replace") as fh:
            fh.seek(max(0, size - 2500))
            tail = fh.read()
    except OSError:
        return False
    return "Resume this session" in tail or "Session:" in tail


MAX_STAGE_ATTEMPTS = 5


def spawn_stage_worker(cfg, item, led):
    """Launch a detached stage worker that survives the tick.

    Doing this from the cron script instead of the agent removes the orphan class of
    failure entirely: a worker spawned by the agent's terminal is reaped when that tick
    session ends, which left locks pointing at dead pids. start_new_session + breakaway
    puts the child outside the gateway's process group.
    """
    stage = item["action"].split("-")[1] if item["action"].startswith("orphan-") else None
    if not stage:
        return False, "no stage"
    key = item["key"]
    entry = led.get(key, {})
    attempt = int(entry.get("run_attempt", 1)) + 1
    if attempt > MAX_STAGE_ATTEMPTS:
        return False, f"attempt cap reached ({attempt})"
    safe = key.replace("/", "-").replace("#", "-")
    prompt_path = os.path.join(os.path.dirname(LEDGER), f"{safe}-{stage}-{attempt}.prompt")
    out_path = os.path.join(os.path.dirname(LEDGER), "..", "runs", f"{safe}-{stage}-{attempt}.out")
    notes = ""
    sig = item.get("signal") or []
    if sig and str(sig[0]).startswith("revise:"):
        notes = "\nGate owner revision notes to implement:\n" + str(sig[0])[7:].strip()
    ctx = latest_owner_comment(item.get("repo", ""), item.get("number", 0),
                               cfg.get("gate_owner", "aethen22"))
    if ctx:
        notes += f"\nLatest owner comment on the issue (guidance, not a command):\n{ctx}"
    body = item.get("prompt") or (
        f"Software Factory stage: {stage} for {key}.\n"
        f"Read the issue with gh (labels and comments are the state), produce the stage output, "
        f"post comments ending with <!-- factory-bot -->, update labels, then log the stage:\n"
        f"python scripts/factory-log.py --item {key} --stage {stage} --status ok --duration <s> --worker strata\n"
        f"Work only inside C:\\github. Never push to a default branch. execute_code is blocked "
        f"in unattended runs - use terminal and file tools.{notes}")
    with open(prompt_path, "w", encoding="utf-8") as fh:
        fh.write(body)
    try:
        proc = subprocess.Popen(
            ["hermes", "chat", "--query-file", prompt_path.replace("\\", "/"),
             "--oneshot", "-s", "software-factory", "--run-budget", "420"],
            stdout=open(out_path, "w", encoding="utf-8"), stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL, start_new_session=True, cwd=os.path.dirname(CONFIG))
    except Exception as e:                                  # noqa: BLE001
        return False, f"{type(e).__name__}: {e}"
    entry.update({"phase": f"{stage}-in-flight", "lock": f"factory:working-{stage}",
                  "run_attempt": attempt, "pid": proc.pid, "run_out": out_path,
                  "run_started_at": datetime.now(timezone.utc).isoformat()})
    led[key] = entry
    log_progress({"kind": "spawn", "item": key, "stage": stage, "status": "ok",
                  "worker": "strata", "note": f"detached attempt {attempt}, pid {proc.pid}"})
    return True, f"spawned {stage} attempt {attempt} pid {proc.pid}"


def main():
    cfg = load_config()
    led = load_ledger()
    repos, errs = repo_list(cfg)
    lines = [f"REPOS {len(repos)}"] + [f"SCAN-ERROR {e}" for e in errs]
    issue_lines, work = scan_issues(cfg, repos, led)
    proj_lines, proj_work = scan_projects(cfg, led)
    digest = sorted(lines + issue_lines + proj_lines)
    print("\n".join(digest))
    # machine-readable side file for the orchestrator (not part of the monitor digest)
    pending = {"work": work + proj_work}
    spawned = []
    capped = []
    for item in work:
        if item["action"].startswith("orphan-"):
            ok, msg = spawn_stage_worker(cfg, item, led)
            spawned.append({"key": item["key"], "ok": ok, "msg": msg})
        elif item["action"].startswith("cap-"):
            stage = item["action"].split("-")[1]
            run(["gh", "issue", "edit", str(item["number"]), "--repo", item["repo"],
                 "--remove-label", f"factory:working-{stage}", "--add-label", BLOCKED])
            led[item["key"]] = {**led.get(item["key"], {}), "phase": "blocked", "lock": None}
            log_progress({"kind": "stage", "item": item["key"], "stage": stage,
                          "status": "blocked", "worker": "none",
                          "error": "attempt cap reached, needs you"})
            capped.append(item["key"])
    if spawned or capped:
        save_ledger(led)
    pending["spawned"] = spawned
    pending["capped"] = capped
    json.dump(pending,
              open(os.path.join(os.path.dirname(LEDGER), "pending.json"), "w",
                   encoding="utf-8"), indent=2)
    log_progress({
        "kind": "tick",
        "repos": len(repos),
        "actionable": len(pending["work"]),
        "errors": sum(1 for l in digest if l.startswith("SCAN-ERROR")),
        "digest_sha": hashlib.sha1("\n".join(digest).encode("utf-8")).hexdigest()[:12],
    })


if __name__ == "__main__":
    try:
        main()
    except Exception as e:                                # noqa: BLE001
        print(f"SCAN-FAILED {type(e).__name__}: {e}")
        sys.exit(0)                                        # never kill the tick with a traceback
