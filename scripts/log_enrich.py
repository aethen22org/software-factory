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

List convention (#45 review-2 F26): a CLI flag value splits on commas and newlines; a
literal comma is written as ``\\,``. A Python list is one entry per element, never split.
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
# Redact whole values before tokenising lists, cutting blocks or capping fields. An
# unterminated PEM consumes the remainder; leaking a fragment is worse than omission.
_PEM = re.compile(r"-----BEGIN [^-\r\n]+-----.*?(?:-----END [^-\r\n]+-----|\Z)", re.S | re.I)
_AUTH_HDR = re.compile(r'''(?i)\b(?:authorization\b["']?\s*[:=]|bearer\s+)[^\r\n]*''')
# Assignment operators shared by the line, quoted and block-scalar forms (#45 review-2 F13).
_ASSIGN_OP = (r'''(?:^[ \t]*(?:(?:export|set)\s+)?[\w]+[ \t]*=|'''
              r'''\b[A-Z_][A-Z_0-9]*\s*=|(?i:\b[\w-]*(?:gh_token|gh_projects_token|'''
              r'''anthropic\w*|openai\w*|api[_-]?key|token|secret|password|passwd|auth)'''
              r'''\b["']?\s*[:=]))''')
# A quoted value is ONE value even across newlines. A terminated quote pair consumes only
# the value; an unterminated quote consumes the remainder - a leaked second line is worse
# than omission.
_ASSIGN_QUOTED = re.compile(
    _ASSIGN_OP + r'''[ \t]*(?:"(?:[^"\\]|\\.)*(?:"|\\?\Z)|'(?:[^'\\]|\\.)*(?:'|\\?\Z))''',
    re.S | re.M)
# YAML-style block scalars (token: | / token: >) continue on every indented line below.
_ASSIGN_BLOCK = re.compile(_ASSIGN_OP + r'''[ \t]*[|>][^\r\n]*(?:\r?\n[ \t]+[^\r\n]*)*''', re.M)
# Line form, plus backslash continuations (GH_TOKEN=abc\<newline>def is one value).
_ASSIGN = re.compile(_ASSIGN_OP + r'''(?:[^\r\n]*\\[ \t]*\r?\n)*[^\r\n]*''', re.M)
_PREFIXED = re.compile(r"\b(gh[pousr]_|github_pat_|oauth_|xox[baprs]-|sk-[a-z]*-?|AKIA|glpat-|AIza)"
                       r"[A-Za-z0-9_\-]{6,}")
_LONG = re.compile(r"[A-Za-z0-9_+/-]{20,}")


def _strip_credentials(value):
    out = str(value or "")
    for rx in (_PEM, _AUTH_HDR, _ASSIGN_QUOTED, _ASSIGN_BLOCK, _ASSIGN, _PREFIXED):
        out = rx.sub("<redacted>", out)
    return out


def _redact(value):
    out = _strip_credentials(value)

    def replace(match):
        before = match.string[:match.start()]
        if re.fullmatch(r"[0-9a-f]{40}", match[0]):
            if re.search(r"(?:head:|commit:|@)\s*$", before, re.I):
                return match[0]
        elif before == "push:" and re.fullmatch(
                r"push:factory-[\w.-]+-\d+(?:@[0-9a-f]{7,40})?", match.string):
            # push:<branch>(@<sha>): the branch name is verified Git identity, not a secret.
            return match[0]
        return "<redacted>"

    return _LONG.sub(replace, out)


def sanitize(text, limit):
    """Redact credentials, collapse to one line and cap. Never raises."""
    out = _redact(text)
    out = re.sub(r"\s+", " ", out).strip()
    return out[:limit]


def cli_values(rows):
    """CLI list semantics (#45 review-2 F26): split each appended value on commas and
    newlines; ``\\,`` is a literal comma. Programmatic callers pass a list of whole
    entries, which is never split.

    F13 and F26 meet here: a credential assignment can span the newlines that splitting
    walks over, so each appended value is redacted WHOLE before it is split. Splitting
    first would hand a later line of a quoted secret to a fresh entry with no assignment
    prefix, and the fragment would survive."""
    out = []
    for row in rows if isinstance(rows, (list, tuple)) else [rows]:
        whole = _redact(str(row or ""))
        for piece in re.split(r"(?<!\\)[,\n]", whole):
            if piece.strip():
                out.append(piece.replace("\\,", ","))
    return out


def _items(value):
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        # One entry per element, redacted on its own: an identity marker such as
        # ``push:<branch>`` only reads as a prefix of ITS own entry, never of a joined blob.
        raw = [_redact(str(v)) for v in value]
    else:
        raw = re.split(r"[,\n]", _redact(value))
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
_COMMAND = re.compile(r"^\s*[^\w\s]*\s*\$\s*(.+?)(?:\s+\d+(?:\.\d+)?s)?\s*$")
_THINK = re.compile(r"^\s*∴\s*Thought for\s+(\d+)s")
_DURATION = re.compile(r"^\s*Duration:\s*(.+?)\s*$")
_MESSAGES = re.compile(r"^\s*Messages:\s*(\d+)\s*\((\d+)\s*user[^)]*?(\d+)\s*tool calls?\)\s*$", re.I)
_TOOLNAME = re.compile(r"\b(read_file|write_file|patch|search_files|terminal|execute_code|"
                       r"browser_exec|browser_vault|vision_analyze|delegate_task|skill_view|"
                       r"skill_manage|memory|web_search|web_extract|process_manage|todo_list)\s*\(")
_REPORT = re.compile(r"^\s*(?:#{1,3}\s*)?\**\s*Factory\s+([\w-]+):\s*N=([0-9a-f]{7,40})")
_VERDICT = re.compile(r"^\s*Factory verdict:\s*([A-Za-z0-9_-]+)\s+(\S+)")
_FINDINGS = re.compile(r"^\s*Factory findings:\s*(.+)$")
_HEAD = re.compile(r"^\s*Factory head:\s*([0-9a-f]{40})")
_PR_URL = re.compile(r"(?:/pull/|PR\s*#)(\d+)")


def _duration_seconds(raw):
    """'9m 9s' / '1h 2m 3s' / '45s' -> float seconds; anything unparsable -> None."""
    if not re.fullmatch(r"(?:\d{1,9}\s*[hms]\s*){1,3}", str(raw or "")):
        return None
    parts = re.findall(r"(\d+)\s*([hms])", raw)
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


def footer(text):
    """Only a complete final session summary, never a marker echoed by a tool."""
    tail = text[-2500:]
    matches = list(re.finditer(r"(?m)^[ \t]*Resume this session(?: with)?:?[ \t]*\r?$", tail))
    if not matches:
        return None
    last = matches[-1].start()
    rows = [line.strip() for line in tail[last:].splitlines() if line.strip()
            and not _SEPARATOR.fullmatch(line)]
    if len(rows) < 4 or not re.fullmatch(r"Session:\s*[-.\w]+", rows[-3]):
        return None
    messages = _MESSAGES.fullmatch(rows[-1])
    duration = _DURATION.fullmatch(rows[-2])
    seconds = _duration_seconds(duration[1]) if duration else None
    if not messages or seconds is None:
        return None
    return len(text) - len(tail) + last, int(messages[3]), seconds


def _narrative(block):
    """Public status/answer blocks only, never prompts, reasoning traces or tool output."""
    if any(_is_tool_line(line) or _TOOLNAME.search(line) or re.match(
            r"^\s*(?:Query:|System:|User:|Prompt:|Tool(?: output| result)?:|Output:|Result:|"
            r"Thinking:|Reasoning:|<think>|\[tool)", line, re.I) for line in block):
        return ""
    return "\n".join(line for line in block if not _THINK.match(line)).strip()


def _result_actions(block):
    """Pair a command with its own result, never with prose or the next tool.
    Labels and gates come from the scanner's confirmed writes/reads, not shell flags."""
    command, output = "", []
    for line in [*block, "$ end"]:
        cmd = _COMMAND.match(line)
        if not cmd:
            output.append(line.strip())
            continue
        result = "\n".join(output)
        if not re.search(r"(?im)\[rejected\]|\[remote rejected\]|\[blocked:|^(?:fatal:|error:|FAILED\b)", result):
            if re.match(r"git (?:-C \S+ )?commit\b", command):
                commit = re.search(r"(?m)^\[[^\]\n]+ ([0-9a-f]{7,40})\]", result)
                if commit:
                    yield f"commit:{commit[1]}"
            elif re.match(r"git (?:-C \S+ )?push\b", command):
                for push in re.finditer(r"(?m)^[0-9a-f]+\.\.([0-9a-f]{7,40})\s+\S+ -> ([\w./-]+)$", result):
                    yield f"push:{push[2]}@{push[1]}"
            elif re.match(r"(?:(?:python[\d.]*|py) -m (?:unittest|pytest)|pytest|npm test)\b", command):
                tested = re.search(r"(?im)^(\d+)/(\d+) tests? passed\b", result)
                ran = re.search(r"(?m)^Ran (\d{1,9}) tests? in [\d.]+s\s+OK(?: \(skipped=(\d{1,9})\))?$", result)
                if tested:
                    yield f"tests:{tested[1]}/{tested[2]}"
                elif ran:
                    yield f"tests:{int(ran[1]) - int(ran[2] or 0)}/{ran[1]}"
        command = "" if "[BLOCKED:" in line or "✗" in line else cmd[1].strip()
        output = []


def extract_transcript(path):
    """-> dict of enrichment fields from a worker run output. Never raises."""
    if not path or not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except (OSError, UnicodeError):
        return {}
    end = footer(text)
    if not end:
        return {}
    cut, calls, seconds = end
    public = re.sub(r"<think>.*?(?:</think>|\Z)", "", text[:cut], flags=re.I | re.S)
    # Strip whole credentials first. A header or assignment can itself contain
    # action-shaped text that would lose the credential context during parsing.
    blocks = [b for b in _blocks(_strip_credentials(public).splitlines())
              if not any(re.match(r"^\s*(?:Query|Prompt|User|System):", s, re.I) for s in b)]
    lines = [line for block in blocks for line in block]

    commands, tools = [], []
    actions = [action for block in blocks for action in _result_actions(block)]
    if any(_is_tool_line(line) for line in lines):
        tools.append("terminal")
    for line in lines:
        if _THINK.match(line):
            continue
        if _is_tool_line(line):
            cmd = _COMMAND.match(line)
            if cmd and cmd.group(1).strip():
                commands.append(cmd.group(1).strip())
            continue  # attempts are not evidence of a write, even if they contain report text
        for name in _TOOLNAME.findall(line):
            if name not in tools:
                tools.append(name)
        verdict = _VERDICT.match(line)
        if verdict:
            actions.append(f"verdict:{verdict.group(1)} {verdict.group(2)}")
        findings = _FINDINGS.match(line)
        if findings and findings.group(1).strip():
            actions.append(f"findings:{findings.group(1).strip()}")
        head = _HEAD.match(line)
        if head:
            actions.append(f"head:{head.group(1)}")
        report = _REPORT.match(line)
        if report:
            actions.append(f"{report.group(1)}:{report.group(2)}")
        pr = _PR_URL.search(line)
        if pr:
            actions.append(f"pr:{pr.group(1)}")

    summary = _narrative(blocks[0]) if len(blocks) > 1 else ""
    answer = _narrative(blocks[-1]) if blocks else ""
    out = fields(summary, commands, tools, answer, actions, calls)
    out.update(finished=True, duration_s=seconds, tool_calls=calls)
    return out
