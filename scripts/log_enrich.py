#!/usr/bin/env python3
"""Shared job-log enrichment (#45 S2): caps, redaction and transcript extraction.

Used by factory-log.py (worker self-report and --transcript) and by factory-scan.py's
log_progress(), so a stage event carries the same additive fields whichever path wrote it:
  thought / commands / tools / answers / actions / tool_calls

Two rules hold everywhere:
  - additive: a field is omitted when there is nothing to report, so existing callers and
    daily-review.py stay byte-compatible with the old schema.
  - sanitized: every string goes through sanitize() before it reaches disk. The job log is
    local, but daily-review echoes it into reports, so a token must never ride along.

Extraction is tolerant by contract: an unreadable, truncated or footer-less transcript yields
an empty dict, never an exception. Only whole values are capped, never sliced mid-token.
"""
import os
import re

THOUGHT_LIMIT = 1200
COMMAND_LIMIT = 200
COMMANDS_MAX = 40
TOOL_LIMIT = 60
TOOLS_MAX = 20
ANSWER_LIMIT = 3000
ACTION_LIMIT = 120
ACTIONS_MAX = 40

FIELD_KEYS = ("thought", "commands", "tools", "answers", "actions", "tool_calls")

# --- redaction ---------------------------------------------------------------------------
# Named credential shapes first, then a high-entropy sweep. A 40-char lowercase hex string is
# left alone on purpose: that is the git sha class the pipeline records in actions/head receipts.
_ASSIGN = re.compile(r"(?i)\b(github_pat_)?(gh_token|gh_projects_token|anthropic(_api_key)?|"
                     r"openai(_api_key)?|api_key|token|secret|password|passwd|auth)\b\s*[:=]\s*\S+")
_AUTH_HDR = re.compile(r"(?i)\bauthorization\b\s*[:=]\s*\S+")
_BEARER = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=\-]{4,}")
_PEM = re.compile(r"-----BEGIN[A-Z0-9 ]+-----[^\n]*|-----END[A-Z0-9 ]+-----")
_PREFIXED = re.compile(r"\b(gh[pousr]_|github_pat_|oauth_|xox[baprs]-|sk-[a-z]*-?|AKIA|glpat-|AIza)"
                       r"[A-Za-z0-9_\-]{6,}")
_LONG = re.compile(r"[A-Za-z0-9_\-]{20,}")
_SHA = re.compile(r"[0-9a-f]{40}")


def _entropy(run):
    """A 20+ char run that is not a git sha and mixes letters with digits looks like a secret."""
    if _SHA.fullmatch(run):
        return False
    letters = any(c.isalpha() for c in run)
    digits = any(c.isdigit() for c in run)
    return letters and digits


def sanitize(text, limit):
    """Redact credentials, collapse to one line and cap. Never raises."""
    out = str(text or "")
    for rx in (_PEM, _AUTH_HDR, _BEARER, _PREFIXED, _ASSIGN):
        out = rx.sub("<redacted>", out)
    out = _LONG.sub(lambda m: "<redacted>" if _entropy(m.group(0)) else m.group(0), out)
    out = re.sub(r"\s+", " ", out).strip()
    return out[:limit]


def _items(value):
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        raw = [str(v) for v in value]
    else:
        raw = re.split(r"[,\n]", str(value))
    return [r for r in raw if r and str(r).strip()]


def clean_list(value, limit_each, max_items, sort=False):
    """Deduplicated, ordered, sanitized entries. Empty input -> empty list."""
    seen = []
    for item in _items(value):
        text = sanitize(item, limit_each)
        if text and text not in seen:
            seen.append(text)
        if len(seen) >= max_items:
            break
    return sorted(seen) if sort else seen


def fields(thought=None, commands=None, tools=None, answers=None, actions=None, tool_calls=None):
    """The additive event fields; a key is omitted when it has nothing to say."""
    out = {}
    text = sanitize(thought, THOUGHT_LIMIT)
    if text:
        out["thought"] = text
    cmds = clean_list(commands, COMMAND_LIMIT, COMMANDS_MAX)
    if cmds:
        out["commands"] = cmds
    names = clean_list(tools, TOOL_LIMIT, TOOLS_MAX, sort=True)
    if names:
        out["tools"] = names
    ans = sanitize(answers, ANSWER_LIMIT)
    if ans:
        out["answers"] = ans
    acts = clean_list(actions, ACTION_LIMIT, ACTIONS_MAX)
    if acts:
        out["actions"] = acts
    if isinstance(tool_calls, int) and tool_calls > 0:
        out["tool_calls"] = tool_calls
    return out


# --- transcript extraction ---------------------------------------------------------------
# Hermes writes the worker's run output: narrative blocks separated by box-drawing rules,
# shell lines as "💻 $ cmd  1.3s" (a blocked one as "✗ $ ... [BLOCKED: ...]"), a "∴ Thought
# for Ns" marker, and a footer with Duration / Messages (N tool calls). run_finished() in
# factory-scan.py reads the same tail window for the footer test.
_SEPARATOR = re.compile(r"^\s*[─═\-]{8,}\s*$")
_COMMAND = re.compile(r"^\s*[^\w\s]*\s*\$?\s*(.+?)\s*(?:\d+(?:\.\d+)?s)?\s*$")
_THINK = re.compile(r"^\s*∴\s*Thought for\s+(\d+)s")
_DURATION = re.compile(r"^\s*Duration:\s*(.+?)\s*$")
_MESSAGES = re.compile(r"^\s*Messages:\s*(\d+)\s*\((\d+)\s*user[^)]*?(\d+)\s*tool calls?\)", re.I)
_TOOLNAME = re.compile(r"\b(read_file|write_file|patch|search_files|terminal|execute_code|"
                       r"browser_exec|browser_vault|vision_analyze|delegate_task|skill_view|"
                       r"skill_manage|memory|web_search|web_extract|process_manage|todo_list)\s*\(")
_REPORT = re.compile(r"^\s*(?:#{1,3}\s*)?\**\s*Factory\s+(\w+):\s*N=([0-9a-f]{7,40})")
_VERDICT = re.compile(r"^\s*Factory verdict:\s*([A-Za-z0-9_-]+)\s+(\S+)")
_FINDINGS = re.compile(r"^\s*Factory findings:\s*(.+)$")
_HEAD = re.compile(r"^\s*Factory head:\s*([0-9a-f]{40})")
_PR_URL = re.compile(r"(?:/pull/|PR\s*#)(\d+)")


def _duration_seconds(raw):
    """'9m 9s' / '1h 2m 3s' / '45s' -> float seconds; anything unparsable -> None."""
    parts = re.findall(r"(\d+)\s*([hms])", str(raw or ""))
    if not parts:
        return None
    total = 0.0
    for n, unit in parts:
        total += int(n) * {"h": 3600, "m": 60, "s": 1}[unit]
    return total


def _is_tool_line(line):
    return bool(re.match(r"^\s*[^\w\s]*\s*\$", line))


def _blocks(lines):
    """Narrative blocks between the rules; a block holding a shell line is a tool block."""
    blocks, cur = [], []
    for line in lines:
        if _SEPARATOR.match(line):
            if cur:
                blocks.append(cur)
            cur = []
        else:
            cur.append(line)
    if cur:
        blocks.append(cur)
    return blocks


def extract_transcript(path):
    """-> dict of enrichment fields from a worker run output. Never raises."""
    if not path or not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except (OSError, UnicodeError):
        return {}
    all_lines = text.splitlines()
    footer = any(s in line for line in all_lines for s in ("Resume this session", "Session:"))
    # The footer is Hermes' own summary, not the agent's answer: cut it before block parsing.
    cut = next((i for i, line in enumerate(all_lines)
                if line.strip().startswith("Resume this session")), len(all_lines))
    lines = all_lines[:cut]

    commands, tools, actions = [], [], []
    if "💻" in text or re.search(r"^\s*[^\w\s]*\s*\$", text, re.M):
        tools.append("terminal")
    for line in lines:
        if _THINK.match(line):
            continue
        if _is_tool_line(line):
            cmd = _COMMAND.match(line)
            if cmd and cmd.group(1).strip():
                commands.append(cmd.group(1).strip())
        for name in _TOOLNAME.findall(line):
            if name not in tools:
                tools.append(name)
        verdict = _VERDICT.match(line)
        if verdict:
            actions.append(f"verdict:{verdict.group(1)} {verdict.group(2)}")
        findings = _FINDINGS.match(line)
        if findings and findings.group(1).strip():
            actions.append(f"findings:{findings.group(1).strip()[:80]}")
        head = _HEAD.match(line)
        if head:
            actions.append(f"head:{head.group(1)}")
        report = _REPORT.match(line)
        if report:
            actions.append(f"{report.group(1)}:{report.group(2)}")
        pr = _PR_URL.search(line)
        if pr:
            actions.append(f"pr:{pr.group(1)}")

    blocks = _blocks(lines)
    # thought: the reasoning the worker wrote before its first tool call.
    narr = []
    for block in blocks:
        if any(_is_tool_line(line) for line in block):
            break
        body = " ".join(l.strip() for l in block if l.strip() and not _THINK.match(l))
        if body:
            narr.append(body)
    thought = " ".join(narr[:3])

    # answers: the closing narrative block (the agent's own final reply).
    answer = ""
    for block in reversed(blocks):
        if any(_is_tool_line(line) for line in block):
            continue
        body = " ".join(l.strip() for l in block if l.strip())
        if body and not body.startswith("Query:"):
            answer = body
            break

    out = {}
    if thought:
        out["thought"] = sanitize(thought, THOUGHT_LIMIT)
    if commands:
        out["commands"] = clean_list(commands, COMMAND_LIMIT, COMMANDS_MAX)
    if tools:
        out["tools"] = sorted(set(tools))[:TOOLS_MAX]
    if answer:
        out["answers"] = sanitize(answer, ANSWER_LIMIT)
    if actions:
        out["actions"] = clean_list(actions, ACTION_LIMIT, ACTIONS_MAX)

    messages = next((m for m in (_MESSAGES.match(line) for line in all_lines) if m), None)
    if messages:
        out["tool_calls"] = int(messages.group(3))
    dur = next((m for m in (_DURATION.match(line) for line in all_lines) if m), None)
    secs = _duration_seconds(dur.group(1)) if dur else None
    if secs:
        out["duration_s"] = round(secs, 1)
    out["finished"] = footer
    return out
