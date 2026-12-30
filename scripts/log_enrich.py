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
_REDACTED = "<redacted>"
_PEM_BEGIN = re.compile(r"-----BEGIN [^-\r\n]+-----", re.I)
_PEM_END = re.compile(r"-----END [^-\r\n]+-----", re.I)
_THINK_BEGIN = re.compile(r"<think>", re.I)
_THINK_END = re.compile(r"</think>", re.I)
_QUOTED = r'''(?:"(?:[^"\\]|\\.)*(?:"|\\?\Z)|'(?:[^'\\]|\\.)*(?:'|\\?\Z))'''
# Match the value before the single-line redactor can orphan a continuation.
# Header folding (indented lines) and shell continuations may occur together.
_AUTH_HDR = re.compile(
    r'''\b(?:authorization\b["']?[ \t]*[:=]|bearer\s+)\s*'''
    r'''(?:(?:basic|bearer)[ \t]+)?''' + _QUOTED + r'''?'''
    r'''(?:[^\r\n]*(?:\\[ \t]*(?:\r?\n)+|(?:\r?\n)+[ \t]+))*[^\r\n]*''', re.I | re.S)
# Assignment operators shared by the line, quoted and block-scalar forms (#45 review-2 F13).
_ASSIGN_OP = (r'''(?:^[ \t]*(?:(?:export|set)\s+)?[\w]+[ \t]*=|'''
              r'''\b[A-Z_][A-Z_0-9]*\s*=|(?i:\b[\w-]*(?:gh_token|gh_projects_token|'''
              r'''anthropic\w*|openai\w*|api[_-]?key|token|secret|password|passwd|auth)'''
              r'''\b["']?\s*[:=]))''')
# A quoted value is ONE value even across newlines. A terminated quote pair consumes only
# the value; an unterminated quote consumes the remainder - a leaked second line is worse
# than omission.
_ASSIGN_QUOTED = re.compile(_ASSIGN_OP + r"[ \t]*" + _QUOTED, re.S | re.M)
# YAML-style block scalars (token: | / token: >) continue on every indented line below.
_ASSIGN_BLOCK = re.compile(_ASSIGN_OP + r'''[ \t]*[|>][^\r\n]*(?:\r?\n[ \t]+[^\r\n]*)*''', re.M)
# Line form, plus backslash continuations (GH_TOKEN=abc\<newline>def is one value).
_ASSIGN = re.compile(_ASSIGN_OP + r'''(?:[^\r\n]*\\[ \t]*\r?\n)*[^\r\n]*''', re.M)
_PREFIXED = re.compile(r"\b(gh[pousr]_|github_pat_|oauth_|xox[baprs]-|sk-[a-z]*-?|AKIA|glpat-|AIza)"
                       r"[A-Za-z0-9_\-]{6,}")
_LONG = re.compile(r"[A-Za-z0-9_+/-]{20,}")


def _remove_blocks(text, opening, closing, replacement):
    """Remove whole private blocks, including the tail after a missing terminator."""
    parts, start = [], 0
    while match := opening.search(text, start):
        parts.extend((text[start:match.start()], replacement))
        end = closing.search(text, match.end())
        if not end:
            return "".join(parts)
        start = end.end()
    parts.append(text[start:])
    return "".join(parts)


def strip_credentials(value):
    out = _remove_blocks(str(value or ""), _PEM_BEGIN, _PEM_END, _REDACTED)
    for rx in (_AUTH_HDR, _ASSIGN_QUOTED, _ASSIGN_BLOCK, _ASSIGN, _PREFIXED):
        out = rx.sub(_REDACTED, out)
    return out


def _redact(value):
    out = strip_credentials(value)

    def replace(match):
        before = match.string[:match.start()]
        if re.fullmatch(r"[0-9a-f]{40}", match[0]):
            if re.search(r"(?:head:|commit:|@)\s*$", before, re.I):
                return match[0]
        elif before == "push:" and re.fullmatch(
                r"push:factory-[\w.-]+-\d+(?:@[0-9a-f]{7,40})?", match.string):
            # push:<branch>(@<sha>): the branch name is verified Git identity, not a secret.
            return match[0]
        return _REDACTED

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
_ANSI = re.compile(r"\x1b\[[\d;]*m")
_TOOL_LABEL = re.compile(r"^\s*(?:📖|✍️?|🔧|🔎|⚙️?|✗)\s+(Read|Write|Patch|Grep|Find|Proc|Delegate)\b")
_TOOL_NAMES = {"Read": "read_file", "Write": "write_file", "Patch": "patch",
               "Grep": "search_files", "Find": "search_files", "Proc": "process_manage",
               "Delegate": "delegate_task"}
_SEPARATOR = re.compile(r"^\s*[─═]{8,}\s*$")  # ASCII dashes also occur inside unittest output
_SHELL_MARK = re.compile(r"[^\w\s]*\s*\$")
_THINK = re.compile(r"^\s*∴\s*Thought for\s+(\d+)s")
_MESSAGES = re.compile(r"^\s*Messages:\s*(\d{1,12})\s*\((\d{1,12})\s*user[^)]*?(\d{1,12})\s*tool calls?\)\s*$", re.I)
_TOOLNAME = re.compile(r"\b(read_file|write_file|patch|search_files|terminal|execute_code|"
                       r"browser_exec|browser_vault|vision_analyze|delegate_task|skill_view|"
                       r"skill_manage|memory|web_search|web_extract|process_manage|todo_list)\s*\(")


def _duration_seconds(raw):
    """'9m 9s' / '1h 2m 3s' / '45s' -> float seconds; anything unparsable -> None."""
    if not re.fullmatch(r"(?:\d{1,9}\s*[hms]\s*){1,3}", str(raw or "")):
        return None
    parts = re.findall(r"(\d{1,9})\s*([hms])", raw)
    total = 0.0
    for n, unit in parts:
        total += int(n) * {"h": 3600, "m": 60, "s": 1}[unit]
    return total


def _command(line):
    """Hermes shell marker, command and optional trailing elapsed time."""
    text = line.lstrip()
    marker = _SHELL_MARK.match(text)
    if not marker:
        return None
    command = text[marker.end():].strip()
    pieces = command.rsplit(None, 1)
    if len(pieces) == 2 and re.fullmatch(r"\d+(?:\.\d+)?s", pieces[1]):
        return pieces[0]
    return command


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
    match = re.search(
        r"(?m)^Resume this session with:[ \t]*\r?\n"
        r"(?:[ \t]+hermes --resume (?P<sid>[-.\w]+)[ \t]*\r?\n)?"
        r"\s*Session:[ \t]*(?P<session>[-.\w]+)[ \t]*\r?\n"
        r"[ \t]*Duration:[^\n]+\n[ \t]*Messages:[^\n]+\s*\Z", tail)
    if not match or (match["sid"] and match["sid"] != match["session"]):
        return None
    last = match.start()
    # A worker can quote the footer parser or a previous session in a code block.
    if len(re.findall(r"(?m)^ {0,3}(?:`{3,}|~{3,})", tail[:last])) % 2:
        return None
    rows = match[0].strip().splitlines()
    messages = _MESSAGES.fullmatch(rows[-1])
    seconds = _duration_seconds(rows[-2].strip().removeprefix("Duration:").strip())
    if not messages or seconds is None:
        return None
    return len(text) - len(tail) + last, int(messages[3]), seconds


def _narrative(block):
    """Public status/answer blocks only, never prompts, reasoning traces or tool output."""
    if any(_command(line) is not None or _TOOLNAME.search(line) or re.match(
            r"^\s*(?:Query:|System:|User:|Prompt:|Tool(?: output| result)?:|Output:|Result:|"
            r"Thinking:|Reasoning:|<think>|\[tool)", line, re.I) for line in block):
        return ""
    return "\n".join(block).strip().removeprefix("☤ Hermes\n").strip()


def _confirmed_actions(command, result):
    """Labels and gates come only from the scanner's confirmed writes and reads."""
    preview = (re.search(r"(?:^|\s)--dry-run\b", command) or
               (re.match(r"git (?:-C \S+ )?push\b", command) and
                re.search(r"\s-[a-zA-Z]*n[a-zA-Z]*(?:\s|$)", command)))
    if preview or re.search(
            r"(?im)\[rejected\]|\[remote rejected\]|\[blocked:|^(?:fatal:|error:|FAILED\b)", result):
        return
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


def _result_actions(block):
    """Pair a command with its own result, never with prose or the next tool."""
    command, output = "", []
    for line in [*block, "$ end"]:
        cmd = _command(line)
        if cmd is None:
            output.append(line.strip())
            continue
        yield from _confirmed_actions(command, "\n".join(output))
        command = "" if "[BLOCKED:" in line or "✗" in line else cmd
        output = []


def _observed_tools(lines):
    commands = []
    tools = ["terminal"] if any(_command(line) is not None for line in lines) else []
    for line in lines:
        label = _TOOL_LABEL.match(line)
        if label:
            tools.append(_TOOL_NAMES[label[1]])
            continue
        cmd = _command(line)
        if cmd is None:
            tools.extend(name for name in _TOOLNAME.findall(line) if name not in tools)
        elif cmd:
            commands.append(cmd)
    return commands, tools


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
    public = _ANSI.sub("", text[:cut])
    public = _remove_blocks(public, _THINK_BEGIN, _THINK_END, "")
    # Strip whole credentials first. A header or assignment can itself contain
    # action-shaped text that would lose the credential context during parsing.
    # Hermes places its reasoning marker *after* the entire private block.
    # Drop it before looking for commands or prose. Color codes and empty
    # spacer rows must not obscure the prompt, tool or answer boundaries.
    blocks = []
    for block in _blocks(strip_credentials(public).splitlines()):
        if not any(line.strip() for line in block) or any(
                _THINK.match(line) or re.match(r"^\s*(?:Query:|Prompt:|User:|System:|"
                                               r"Reasoning:|Thinking:|⏳ Waiting for background)", line, re.I)
                for line in block):
            continue
        blocks.append(block)
    lines = [line for block in blocks for line in block]

    commands, tools = _observed_tools(lines)
    actions = [action for block in blocks for action in _result_actions(block)]

    # A transcript can quote any number of older reports. Only the scanner's
    # authenticated, attempt-bound PR snapshot attributes findings and votes.

    replies = [b for b in blocks if b[0].strip() == "☤ Hermes"]
    narrative = replies or blocks
    summary = _narrative(narrative[0]) if len(narrative) > 1 else ""
    answer = _narrative(narrative[-1]) if narrative else ""
    if not summary and tools:
        summary = f"{calls} tool calls. Observed tools: {', '.join(sorted(set(tools)))}."
    out = fields(summary, commands, tools, answer, actions, calls)
    out.update(finished=True, duration_s=seconds, tool_calls=calls)
    return out
