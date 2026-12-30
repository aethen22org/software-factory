"""An expired or incomplete exception never hides a finding."""
import hashlib
import json
import re
from datetime import date, datetime, timezone


REGISTRY = '```factory-exceptions'


def _valid(row, today):
    if not isinstance(row, dict):
        raise ValueError('invalid exception entry')
    if (type(row.get('reason')) is not str or not row['reason'].strip()
            or type(row.get('expires')) is not str):
        return False
    keys = ('id', 'tool', 'rule', 'path', 'hash', 'reason', 'expires')
    if (set(row) != set(keys)
            or not all(type(row[key]) is str and row[key].strip() for key in keys)
            or not re.fullmatch('[a-f0-9]{64}', row['hash'])):
        raise ValueError('invalid exception identity')
    if date.fromisoformat(row['expires']) <= today:
        return False
    return True


def registry(text):
    if text.count(REGISTRY) != 1:
        raise ValueError('expected one exception registry')
    body, sep, _ = text.split(REGISTRY)[1].partition('\n```')
    if not sep:
        raise ValueError('unterminated exception registry')
    rows = json.loads(body)
    if not isinstance(rows, list):
        raise ValueError('expected exception list')
    today = datetime.now(timezone.utc).date()
    entries = {}
    for row in rows:
        if not _valid(row, today):
            continue
        identity = tuple(row[k] for k in ('tool', 'rule', 'path', 'hash'))
        if identity in entries or row['id'] in entries.values():
            raise ValueError('ambiguous exception')
        entries[identity] = row['id']
    return entries


def finding(tool, rule, path, detail, entries):
    if not all(isinstance(v, str) and v for v in (rule, path)):
        raise ValueError('missing finding identity')
    encoded = json.dumps([tool, rule, path, detail], ensure_ascii=False, sort_keys=True,
                         separators=(',', ':')).encode('utf-8')
    digest = hashlib.sha256(encoded).hexdigest()
    return {'tool': tool, 'rule': rule, 'path': path, 'hash': digest,
            'exception': entries.get((tool, rule, path, digest))}
