"""Receipt identity, landing refusal and byte-stable digest tests (#53)."""
import base64
import importlib.util
import json
import re
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from tests.test_worker_lifecycle import CFG, KEY, REPO, issue_item
from tests.test_quality_gate import CFG as QUALITY, exceptions

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('factory_scan', ROOT / 'scripts/factory-scan.py')
scan = importlib.util.module_from_spec(spec)
spec.loader.exec_module(scan)
CFG_Q = {**CFG, 'owners': {'org': REPO.split('/')[0]}, 'quality': QUALITY}

HEAD = 'b' * 40
BODY = ('Factory quality: ok N=' + HEAD + '\nFactory head: ' + HEAD +
        '\nLanguages: python,go\nCoverage: python=83.0,go=82.5\nTools: sonar=ci,semgrep=local(0),'
        'bandit=local(0),osv=local(0),pip-audit=local(0),golangci=local(0),govulncheck=local(0)\n'
        'Exceptions: 0\nEvidence.\n' + scan.BOT_MARKER)
CHECKS = [{'bucket': 'pass', 'state': 'SUCCESS', 'name': 'sonar'},
          {'bucket': 'pass', 'state': 'SUCCESS', 'name': 'python'}]


def stage_body(kind):
    """The adversary report must also carry the terminal findings/head lines (#43 C1)."""
    lines = [f'Factory {kind}: N={HEAD}', 'Attempt 1: PR #7']
    if kind == 'adversary':
        lines += ['Factory findings:', 'Factory head: ' + HEAD]
    lines += [f'{kind} evidence.', scan.BOT_MARKER]
    return '\n'.join(lines)


def stage_comment(kind, cid, ts):
    return {'id': cid, 'user': {'login': 'Aethen22'}, 'created_at': ts, 'updated_at': ts,
            'body': stage_body(kind)}


def stage_review(kind, ts):
    return {'state': 'COMMENTED', 'user': {'login': 'Aethen22'}, 'commit_id': HEAD,
            'submitted_at': ts, 'body': stage_body(kind)}


# Coding posts quality first, then its distinct success receipt.
CHAIN = [stage_comment('coding', 21, '2026-01-01T08:10:00Z'),
         stage_comment('review', 22, '2026-01-01T08:25:00Z'),
         stage_comment('adversary', 23, '2026-01-01T08:30:00Z')]
REVIEWS = [stage_review('review', '2026-01-01T08:24:00Z'),
           stage_review('adversary', '2026-01-01T08:30:00Z')]
QUALITY_ROW = {'id': 11, 'user': {'login': 'Aethen22'}, 'created_at': '2026-01-01T08:09:00Z',
               'updated_at': '2026-01-01T08:09:00Z', 'body': BODY}
UNSET = object()


def exception_entry(eid, rule='B603', path='scripts/a.py', expires='2027-03-29', hash='a' * 64):
    """A complete registry entry as the analyzed commit would carry it."""
    return {'id': eid, 'tool': 'bandit', 'rule': rule, 'path': path, 'hash': hash,
            'reason': 'Fixed argument vectors without a shell in the control plane.',
            'expires': expires}


def registry_text(rows):
    return '# policy\n\n' + exceptions.REGISTRY + '\n' + json.dumps(list(rows)) + '\n```\n'


class Harness(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='factory-quality53-'))
        self.comments_read = True
        self.original = {name: getattr(scan, name) for name in
                         ('REPO_ROOT', 'STATE', 'RUNS', 'PROGRESS', 'run', 'log_progress')}
        self.logs = []
        self.calls = []
        self.tree = {'truncated': False, 'tree': [{'type': 'blob', 'path': p} for p in
                                                  ('a.py', 'go.mod', 'main.go')]}
        self.files = {'headRefOid': HEAD, 'changedFiles': 2, 'files': [
            {'path': 'go.mod', 'changeType': 'ADD'}, {'path': 'main.go', 'changeType': 'ADD'}]}
        self.checks = CHECKS
        self.job = {'check_runs': [{'name': 'sonar', 'head_sha': HEAD, 'status': 'completed',
                                    'conclusion': 'success'}], 'total_count': 1}
        self.comments = [QUALITY_ROW] + CHAIN
        self.contents = {'encoding': 'base64', 'content': base64.b64encode(registry_text([]).encode()).decode()}
        self.contents_read = True
        self.entry = {'run_started_at': '2026-01-01T08:00:00Z', 'coding_attempt': 1, 'review_attempt': 1,
                      'adversary_attempt': 1, 'pr': 7,
                      'review_runs': {'coding': {'started': '2026-01-01T08:00:00Z', 'pr': 7, 'head': HEAD},
                                      'review': {'started': '2026-01-01T08:20:00Z', 'pr': 7, 'head': HEAD},
                                      'adversary': {'started': '2026-01-01T08:28:00Z', 'pr': 7, 'head': HEAD}}}
        self.scan_state = {'REPO_ROOT': str(self.tmp), 'STATE': str(self.tmp), 'RUNS': str(self.tmp),
                           'PROGRESS': str(self.tmp / 'progress.jsonl')}

    def tearDown(self):
        for name, value in self.original.items():
            setattr(scan, name, value)

    def gh(self, args, timeout=60):
        joined = ' '.join(args)
        self.calls.append(args)
        if '/issues/1/comments' in joined:
            return (True, self.comments) if self.comments_read else (False, 'network unavailable')
        if args[:2] == ['gh', 'api'] and '/contents/' in joined:
            return (True, self.contents) if self.contents_read else (False, 'network unavailable')
        if args[:2] == ['gh', 'api'] and '/git/trees/' in joined:
            return True, self.tree
        if args[:2] == ['gh', 'api'] and 'check-runs' in joined:
            return (True, self.job) if self.job is not None else (False, 'job unreadable')
        if 'pr checks' in joined:
            return (False, 'checks failed') if self.checks is None else (True, self.checks)
        if args[:3] == ['gh', 'pr', 'view'] and 'files' in args[-1]:
            return True, self.files
        return True, []

    def readiness(self, cfg=CFG_Q, comments=UNSET, entry=UNSET):
        snapshot = dict(self.entry, headRefOid=HEAD, number=7, remote_head=HEAD, mergeable='MERGEABLE',
                        mergeStateStatus='CLEAN', state='OPEN', baseRefName='main',
                        isCrossRepository=False, headRefName='factory-software-factory-1', reviews=REVIEWS)
        entry = self.entry if entry is UNSET else entry
        comments = self.comments if comments is UNSET else comments
        with patch.multiple(scan, run=self.gh, log_progress=lambda event: self.logs.append(event),
                            **self.scan_state):
            return scan.ready_to_merge(cfg, REPO, 1, ['factory:review'], entry, pr=7,
                                       comments=comments, snapshot=snapshot,
                                       findings=(True, [], scan.ReviewEvidence(True, True)))

    def merge(self, cfg=CFG_Q, comments=None, chain=CHAIN):
        comments = [QUALITY_ROW] if comments is None else comments
        led = {KEY: dict(self.entry, ready_head=HEAD)}
        item = {'key': KEY, 'repo': REPO, 'number': 1, 'phase': 'await-merge', 'action': 'approve-merge->merge',
                'approval_meta': {'merge': {'actor': 'Aethen22', 'ts': '2026-01-01T08:45:00Z'}},
                'labels': ['factory:review', 'factory:ready-to-merge', scan.APPROVE_MERGE]}
        pr = {'number': 7, 'state': 'OPEN', 'headRefName': 'factory-software-factory-1', 'headRefOid': HEAD,
              'baseRefName': 'main', 'isCrossRepository': False, 'mergeable': 'MERGEABLE',
              'mergeStateStatus': 'CLEAN'}

        def gh(args, timeout=60):
            self.calls.append(args)
            joined = ' '.join(args)
            if args[:2] == ['gh', 'api'] and '/pulls/7/comments' in joined:
                return True, []
            if '/pulls/7/reviews' in joined:
                return True, REVIEWS
            if '/events' in joined:
                return True, [{'event': 'labeled', 'label': {'name': scan.APPROVE_MERGE},
                               'actor': {'login': 'Aethen22'}, 'created_at': '2026-01-01T08:45:00Z'}]
            if '/issues/1/comments' in joined:
                return True, comments + chain
            if '/actions/' in joined:
                return self.gh(args, timeout)
            if args[:2] == ['gh', 'api'] and '/contents/' in joined:
                return (True, self.contents) if self.contents_read else (False, 'network unavailable')
            if args[:2] == ['gh', 'api'] and '/git/trees/' in joined:
                return True, self.tree
            if args[:2] == ['gh', 'api'] and 'check-runs' in joined:
                return (True, self.job) if self.job is not None else (False, 'job unreadable')
            if args[:3] == ['gh', 'pr', 'list']:
                return True, [pr]
            if args[:3] == ['gh', 'pr', 'checks']:
                return (False, 'checks failed') if self.checks is None else (True, self.checks)
            if args[:3] == ['gh', 'pr', 'view'] and args[-1] == 'mergeCommit':
                return True, {'mergeCommit': {'oid': 'a' * 40}}
            if args[:3] == ['gh', 'pr', 'view'] and args[-1] == 'state':
                return True, {'state': 'MERGED'}
            if args[:3] == ['gh', 'pr', 'view'] and 'files' in args[-1]:
                return True, self.files
            if args[:3] == ['gh', 'pr', 'view']:
                return True, pr
            if args[:3] == ['gh', 'pr', 'merge']:
                return True, ''
            if args[:3] == ['gh', 'repo', 'view']:
                return True, {'rebaseMergeAllowed': True, 'defaultBranchRef': {'name': 'main'}}
            return True, []
        self.merge_ledger = led
        with tempfile.TemporaryDirectory() as state, patch.multiple(
                scan, run=gh, log_progress=lambda event: self.logs.append(event),
                resolve_locations=lambda: (cfg, {}), repo_list=lambda config: ([REPO], []),
                gate_comment=lambda *args, **kw: None, issue_events_actor_label=lambda *args, **kw: True,
                add_label=lambda repo, num, label: (True, ''), remove_label=lambda repo, num, label: (True, ''),
                remove_labels=lambda repo, num, labels: (True, ''), graphql=lambda *args, **kw: (False, 'no card'),
                LEDGER=state + '/ledger.json', REPO_ROOT=state, STATE=state, RUNS=state,
                PROGRESS=state + '/progress.jsonl'):
            ok, message = scan.merge_stage(cfg, item, led)
        return ok, message

    def scan_lines(self, cfg, comments=(), entry=UNSET, logs=None, comments_read=True):
        """End-to-end tick path: the digest must come from a real reviewable item (#53 review F18)."""
        collected = [] if logs is None else logs
        pr = dict(number=7, state='OPEN', headRefName='factory-software-factory-1', headRefOid=HEAD,
                  baseRefName='main', isCrossRepository=False, mergeable='MERGEABLE', mergeStateStatus='CLEAN')

        def gh(args, timeout=60):
            joined = ' '.join(args)
            self.calls.append(args)
            if '/issues/1/comments' in joined:
                return (True, comments) if comments_read else (False, 'network unavailable')
            if '/actions/' in joined:
                return self.gh(args, timeout)
            if args[:2] == ['gh', 'api'] and '/contents/' in joined:
                return (True, self.contents) if self.contents_read else (False, 'network unavailable')
            if args[:2] == ['gh', 'api'] and '/pulls/7/comments' in joined:
                return True, []
            if args[:2] == ['gh', 'api'] and '/pulls/7/reviews' in joined:
                return True, REVIEWS
            if args[:2] == ['gh', 'api'] and '/git/trees/' in joined:
                return True, self.tree
            if args[:2] == ['gh', 'api'] and 'check-runs' in joined:
                return (True, self.job) if self.job is not None else (False, 'job unreadable')
            if 'pr checks' in joined:
                return (False, 'checks failed') if self.checks is None else (True, self.checks)
            if args[:3] == ['gh', 'pr', 'view'] and 'files' in args[-1]:
                return True, self.files
            if args[:3] == ['gh', 'pr', 'list']:
                return True, [dict(pr, reviews=[])]
            if args[:3] == ['gh', 'pr', 'view']:
                return True, dict(pr, reviews=REVIEWS)
            if args[:2] == ['gh', 'api'] and '/issues' in joined:
                return True, [{'number': 1, 'pull_request': None, 'labels': [{'name': 'factory:review'}],
                               'user': {'login': 'Aethen22'}, 'title': 'x',
                               'created_at': '2026-01-01T08:00:00Z', 'updated_at': '2026-01-01T08:00:00Z'}]
            return True, []
        entry = dict(self.entry, branch='factory-software-factory-1', spawn_head=HEAD) if entry is UNSET else entry
        with patch.multiple(scan, run=gh, log_progress=lambda event: collected.append(event),
                            scan_projects=lambda config, led: ([], []), collect_summary=lambda *args, **kw: '',
                            repo_list=lambda config: ([REPO], []), _LIVENESS_CHANGED=[], _REWRITE_CHANGED=[],
                            add_label=lambda repo, num, label: (True, ''),
                            remove_labels=lambda repo, num, labels: (True, ''),
                            push_proof=lambda *args, **kw: True, _remote_head=lambda *args, **kw: HEAD,
                            CONFIG=str(self.tmp / 'config.yaml'), save_ledger=lambda ledger: None,
                            **self.scan_state):
            lines, self.work = scan.scan_issues(cfg, [REPO], {KEY: entry})
        return '\n'.join(lines), collected


class ReceiptGateTest(Harness):
    def test_changed_tip_needs_new_coding_delivery_before_review_and_merge(self):
        old = 'a' * 40
        snapshot = dict(number=7, headRefOid=HEAD, headRefName='factory-software-factory-1',
                        isCrossRepository=False, state='OPEN', baseRefName='main',
                        mergeable='MERGEABLE', mergeStateStatus='CLEAN', reviews=REVIEWS)
        prior = [dict(row, body=row['body'].replace(HEAD, old)) for row in self.comments]
        self.assertEqual(scan._next_review(CFG_Q, self.entry, snapshot, prior), 'none')
        with self.assertRaisesRegex(ValueError, 'coding delivery'):
            scan._quality_receipt(CFG_Q, self.entry, 7, HEAD, [QUALITY_ROW] + prior)
        with self.assertRaisesRegex(ValueError, 'window'):
            scan._quality_receipt(CFG_Q, dict(self.entry, review_runs={}), 7, HEAD, self.comments)
        run = dict(self.entry['review_runs']['coding'], head=old)
        scan._record_review_run(self.entry, 'coding', run)
        self.entry.update(rerun_signal_id=72, rerun_attempt=2, rerun_stage='coding', coding_attempt=2)
        coding = dict(CHAIN[0], body=CHAIN[0]['body'].replace('Attempt 1:', 'Attempt 2:'))
        new = [QUALITY_ROW, coding]
        blocked = dict(QUALITY_ROW, body=BODY.replace('ok N=', 'blocked N='))
        with patch.object(scan, 'run', side_effect=lambda argv: (True, [snapshot]) if 'list' in argv
                          else self.gh(argv)), patch.object(scan, 'log_progress', self.logs.append):
            for rows in (prior, [QUALITY_ROW], [blocked, coding], [QUALITY_ROW, CHAIN[0]],
                         [coding, QUALITY_ROW], [QUALITY_ROW, dict(coding, updated_at='edited')]):
                self.assertFalse(scan.rerun_consumed(CFG_Q, REPO, 1, 'coding', [], self.entry, 72, rows))
                self.assertEqual(scan._review_gate(CFG_Q, REPO, 1, [], self.entry, 'review', {}, rows)[0], 'none')
            self.assertTrue(scan.rerun_consumed(CFG_Q, REPO, 1, 'coding', [], self.entry, 72, new))
            self.assertEqual(self.entry['rerun_proof']['head'], HEAD)
            self.assertEqual(scan._review_gate(CFG_Q, REPO, 1, [], self.entry, 'review', {}, new)[0],
                             'coding-delivered->review')
        self.assertFalse(self.readiness(comments=new)[1])
        for kind, at in [('review', '08:20'), ('adversary', '08:28')]:
            scan._record_review_run(self.entry, kind, dict(head=HEAD, pr=7, started=f'2026-01-01T{at}:00Z'))
        chain = [coding] + CHAIN[1:]
        self.assertTrue(self.readiness(comments=[QUALITY_ROW] + chain)[1])
        self.assertFalse(self.merge(comments=[blocked], chain=chain)[0])
        self.assertTrue(self.merge(chain=chain)[0])

    def test_repair_is_not_quality_evidence(self):
        old = 'a' * 40
        self.entry['repair'] = {'pr': 7, 'H': old}
        repair = dict(CHAIN[0], created_at='2026-01-01T07:59:00Z',
                      body=f'Factory repair: H={old} B={"e" * 40} N={HEAD}\nTests passed: yes\n{scan.BOT_MARKER}')
        snapshot = dict(number=7, headRefOid=HEAD, reviews=REVIEWS)
        self.assertEqual(scan._next_review(CFG_Q, self.entry, snapshot, [repair]), 'none')
        self.assertEqual(scan._next_review(CFG_Q, self.entry, snapshot, [repair] + self.comments), '')

    def test_shell_and_empty_tree_round_trip_readiness_and_landing(self):
        for paths, lines in [([], ['Languages: none', 'Coverage: none', 'Tools: none']),
                             (['run.sh'], ['Languages: shell', 'Coverage: shell=exempt',
                                           'Tools: semgrep=local(0),checkov=local(0),trivy=local(0)'])]:
            self.tree['tree'] = [{'path': p, 'type': 'blob'} for p in paths]
            self.files.update(files=[{'path': p} for p in paths], changedFiles=len(paths))
            body = BODY.splitlines()
            body[2:5] = lines
            row = dict(QUALITY_ROW, body='\n'.join(body))
            self.assertTrue(self.readiness(comments=[row] + CHAIN)[1])
            self.assertTrue(self.merge(comments=[row])[0])

    def test_valid_receipt_allows_readiness(self):
        ok, add, reason = self.readiness()
        self.assertIn('MERGEABLE', reason)
        self.assertTrue(ok and add)
        self.assertEqual([l for l in self.logs if l['kind'] == 'quality'],
                         [{'kind': 'quality', 'item': KEY, 'stage': 'review', 'head': HEAD, 'status': 'ok',
                           'worker': 'none', 'languages': 2, 'tools': 7, 'exceptions': 0}])
        self.assertIn('/git/trees/', ' '.join(' '.join(c) for c in self.calls))

    def test_bad_receipt_identity_is_blocked(self):
        for comments in ([], [{'id': 1, 'user': {'login': 'other'}, 'created_at': '2026-01-01T08:35:00Z',
                               'updated_at': '2026-01-01T08:35:00Z', 'body': BODY}],
                         [{'id': 1, 'user': {'login': 'Aethen22'}, 'created_at': '2026-01-01T08:35:00Z',
                           'updated_at': '2026-01-02T08:35:00Z', 'body': BODY}],
                         [{'id': 1, 'user': {'login': 'Aethen22'}, 'created_at': '2026-01-01T08:35:00Z',
                           'updated_at': '2026-01-01T08:35:00Z', 'body': BODY.replace(HEAD, 'c' * 40)}]):
            self.logs.clear()
            ok, add, reason = self.readiness(comments=CHAIN + comments)
            self.assertTrue(ok)
            self.assertFalse(add)
            self.assertIn('quality', reason)
            self.assertEqual([l['status'] for l in self.logs if l['kind'] == 'quality'], ['fail'])

    def test_quoted_receipt_or_bad_language_or_truncated_tree(self):
        quoted = [{'id': 1, 'user': {'login': 'other'}, 'created_at': '2026-01-01T08:35:00Z',
                   'updated_at': '2026-01-01T08:35:00Z', 'body': BODY}]
        ok, add, reason = self.readiness(comments=CHAIN + quoted)
        self.assertFalse(add)
        self.assertIn('quality', reason)
        self.tree['tree'] = [{'type': 'blob', 'path': p} for p in ('go.mod', 'main.go')]
        ok, add, reason = self.readiness()
        self.assertFalse(add)
        self.assertIn('Languages', reason)
        self.tree['truncated'] = True
        ok, add, reason = self.readiness()
        self.assertFalse(add)
        self.assertIn('tree', reason)

    def test_duplicate_receipts_are_not_spliced(self):
        rows = [{'id': 11, 'user': {'login': 'Aethen22'}, 'created_at': '2026-01-01T08:35:00Z',
                 'updated_at': '2026-01-01T08:35:00Z', 'body': BODY},
                {'id': 12, 'user': {'login': 'Aethen22'}, 'created_at': '2026-01-01T08:36:00Z',
                 'updated_at': '2026-01-01T08:36:00Z', 'body': BODY.replace('ok N=', 'fail N=')}]
        ok, add, reason = self.readiness(comments=CHAIN + rows)
        self.assertFalse(add)
        self.assertIn('receipt fail', reason)

    def test_unreadable_window_or_clock_fails_closed(self):
        entry = dict(self.entry)
        entry['review_runs'] = {}
        entry.pop('run_started_at')
        self.comments_read = False
        ok, add, reason = self.readiness(entry=entry, comments=None)
        self.assertFalse(add)
        self.assertIn('window', reason)
        future = datetime.now(timezone.utc) + timedelta(seconds=2)
        entry = dict(self.entry, run_started_at=future.isoformat())
        ok, add, reason = self.readiness(entry=entry, comments=None)
        self.assertFalse(add)
        self.assertIn('quality', reason)

    def test_quality_read_failure_never_grants_label(self):
        ok, add, reason = self.readiness()
        self.assertTrue(ok and add)
        self.comments_read = False
        self.logs.clear()
        ok, add, reason = self.readiness(comments=None)
        # Spec 3: an unreadable read blocks with (True, False, reason); the job log says fail.
        self.assertFalse(add)
        self.assertIn('unreadable', reason)
        self.assertEqual([l['status'] for l in self.logs if l['kind'] == 'quality'], ['fail'])

    def test_legacy_config_skips_quality_gate(self):
        legacy = dict(CFG)
        legacy['gate_owner'] = 'aethen22'
        ok, add, reason = self.readiness(cfg=legacy, comments=None)
        self.assertTrue(ok and add)
        self.assertEqual([l for l in self.logs if l['kind'] == 'quality'], [])

    def test_digest_bytes_stable_with_quality_contract(self):
        outputs = []
        for cfg, expected in ((CFG, []), (CFG_Q, ['fail'])):
            text, logs = self.scan_lines(cfg, CHAIN)
            outputs.append(text)
            self.assertEqual([row['status'] for row in logs if row['kind'] == 'quality'], expected,
                             f'digest={text!r} logs={logs}')
        self.assertTrue(outputs[0], 'an empty digest proves the fake never scanned')
        self.assertEqual(*outputs)
        for text in outputs:
            for token in ('quality', HEAD, 'runs/', 'state/', 'toolset'):
                self.assertNotIn(token, text)

    def test_digest_unchanged_when_receipt_missing_or_present(self):
        receipt = [QUALITY_ROW]
        self.calls.clear()
        missing, missing_logs = self.scan_lines(CFG_Q, CHAIN)
        self.calls.clear()
        present, present_logs = self.scan_lines(CFG_Q, receipt + CHAIN)
        self.assertTrue(missing)
        self.assertEqual(missing, present)
        self.assertEqual([row['status'] for row in missing_logs if row['kind'] == 'quality'], ['fail'])
        self.assertEqual([row['status'] for row in present_logs if row['kind'] == 'quality'], ['ok'],
                         f'quality events={present_logs}')
        reads = [' '.join(c) for c in self.calls]
        for token in ('/git/trees/', 'check-runs'):
            self.assertIn(token, ' '.join(reads))

    def test_coding_handoff_digest_is_independent_of_dispatch_eligibility(self):
        blocked = dict(QUALITY_ROW, body=BODY.replace('ok N=', 'blocked N='))
        action = 'coding-delivered->review'
        for cfg, rows, eligible, statuses in ((CFG, [], True, []), (CFG_Q, [], False, ['fail']),
                                              (CFG_Q, [blocked], False, ['fail']),
                                              (CFG_Q, [QUALITY_ROW], True, ['ok'])):
            entry = dict(self.entry, review_runs={'coding': self.entry['review_runs']['coding']})
            with self.subTest(statuses=statuses, rows=len(rows)):
                text, logs = self.scan_lines(cfg, rows + CHAIN[:1], entry=entry)
                self.assertEqual(text, f'{KEY} review {action}\n{KEY} handoff {action} ready')
                self.assertEqual([i['action'] for i in self.work], [action] if eligible else [])
                self.assertEqual([e['status'] for e in logs if e['kind'] == 'quality'], statuses)

        # A previously valid pending handoff must be re-qualified at launch, not from the digest.
        item = dict(self.work[0], handoff=scan.next_attempt(entry, 'review'))
        from tests.test_factory_scan_merge import OPEN

        def gh(argv, **kwargs):
            if argv[-1] == f'repos/{REPO}/issues/1':
                return True, dict(issue_item(1, ['factory:review']), state='open')
            return (True, [dict(OPEN, reviews=[])]) if 'list' in argv else self.gh(argv, **kwargs)

        with patch.object(scan, 'run', gh), patch.object(scan, 'log_progress', self.logs.append):
            for rows, expected in (([], False), ([blocked], False), ([QUALITY_ROW], True)):
                self.comments = rows + CHAIN[:1]
                self.assertEqual(scan._handoff_current(CFG_Q, item, {KEY: entry}), expected)

    def test_failed_comment_read_logs_quality_failure_through_the_tick(self):
        """READFAIL53: the withheld readiness must still record the failure (#53 review F17)."""
        text, logs = self.scan_lines(CFG_Q, comments=(), comments_read=False)
        self.assertTrue(text)
        events = [row for row in logs if row['kind'] == 'quality']
        self.assertEqual([row['status'] for row in events], ['fail'],
                         f'digest={text!r} logs={logs}')
        self.assertEqual(events[0]['item'], KEY)
        self.assertEqual(events[0]['head'], HEAD)

    def test_ci_receipt_requires_a_completed_job_for_this_head(self):
        """A sonar=ci receipt needs a completed check run for the exact SHA (#53 review F4)."""
        for job in ({'check_runs': [], 'total_count': 0},
                    {'check_runs': [{'name': 'sonar', 'head_sha': 'c' * 40, 'status': 'completed',
                                     'conclusion': 'success'}], 'total_count': 1},
                    {'check_runs': [{'name': 'sonar', 'head_sha': HEAD, 'status': 'completed',
                                     'conclusion': 'failure'}], 'total_count': 1},
                    {'check_runs': [{'name': 'sonar', 'head_sha': HEAD, 'status': 'completed',
                                     'conclusion': 'skipped'}], 'total_count': 1},
                    {'check_runs': [{'name': 'python', 'head_sha': HEAD, 'status': 'completed',
                                     'conclusion': 'success'}], 'total_count': 1},
                    {'check_runs': [{'name': 'sonar', 'head_sha': HEAD, 'status': 'in_progress',
                                     'conclusion': None}], 'total_count': 1},
                    None):
            self.job = job
            self.logs.clear()
            ok, add, reason = self.readiness()
            with self.subTest(job=job):
                self.assertTrue(ok)
                self.assertFalse(add)
                self.assertIn('quality', reason)
                self.assertEqual([l['status'] for l in self.logs if l['kind'] == 'quality'], ['fail'])

    def test_legacy_bucket_status_is_not_a_job(self):
        """gh pr checks rows alone cannot authorize a ci receipt."""
        self.job = None
        ok, add, reason = self.readiness()
        self.assertFalse(add)
        self.assertIn('quality', reason)

    def test_merge_refuses_a_receipt_without_its_job(self):
        self.job = {'check_runs': [], 'total_count': 0}
        ok, message = self.merge()
        self.assertFalse(ok)
        self.assertIn('quality', message)
        self.assertEqual([l['status'] for l in self.logs if l['kind'] == 'quality'], ['fail'])
        self.assertFalse(any('pr merge' in ' '.join(c) for c in self.calls))

    def test_checks_and_merge_require_green_ci_and_current_receipt(self):
        ok, message = self.merge()
        self.assertTrue(ok, message)
        self.assertIn('merged PR #7', message)
        self.logs.clear()
        self.checks = None
        ok, message = self.merge()
        self.assertFalse(ok)
        self.assertIn('quality', message)
        self.assertEqual([l['status'] for l in self.logs if l['kind'] == 'quality'], ['fail'])

    def test_merge_refuses_bad_receipt_without_writes(self):
        bad = [{'id': 11, 'user': {'login': 'Aethen22'}, 'created_at': '2026-01-01T08:35:00Z',
                'updated_at': '2026-01-01T08:35:00Z', 'body': BODY.replace('Exceptions: 0', 'Exceptions: x')}]
        ok, message = self.merge(comments=bad)
        self.assertFalse(ok)
        self.assertIn('quality', message)
        self.assertEqual([l['status'] for l in self.logs if l['kind'] == 'quality'], ['fail'])
        self.assertEqual([l['status'] for l in self.logs if l['kind'] == 'merge'], ['blocked'])
        self.assertFalse(any('pr merge' in ' '.join(c) for c in self.calls))

    def with_registry(self, rows):
        """Put the exception registry in the head tree and serve its contents at that ref."""
        path = QUALITY['exceptions_path']
        if not any(row['path'] == path for row in self.tree['tree']):
            self.tree['tree'].append({'type': 'blob', 'path': path})
            self.files['files'].append({'path': path, 'changeType': 'ADD'})
            self.files['changedFiles'] += 1
        self.contents = {'encoding': 'base64', 'content': base64.b64encode(registry_text(rows).encode()).decode()}

    def test_github_wrapped_registry_at_readiness_and_landing(self):
        self.with_registry([exception_entry('scan-launch')])
        encoded = self.contents['content']
        # Contents API wraps at 60 characters, including a final LF.
        self.contents['content'] = ''.join(encoded[i:i + 60] + '\n' for i in range(0, len(encoded), 60))
        row = dict(QUALITY_ROW, body=BODY.replace('Exceptions: 0', 'Exceptions: 1'))
        ok, add, reason = self.readiness(comments=[row] + CHAIN)
        self.assertTrue(ok and add, reason)
        ok, message = self.merge(comments=[row])
        self.assertTrue(ok, message)
        self.contents['content'] = '!' + self.contents['content']
        ok, add, reason = self.readiness(comments=[row] + CHAIN)
        self.assertFalse(add)
        self.assertIn('exception registry unreadable', reason)

    def test_receipt_cannot_claim_exceptions_the_head_registry_does_not_support(self):
        """EXCEPTIONSCOPE53: the waiver count gets the same head cross-check as every other field."""
        self.with_registry([exception_entry('scan-launch')])
        for count, expected in ((0, True), (1, True), (2, False), (36, False)):
            self.logs.clear()
            row = dict(QUALITY_ROW, body=BODY.replace('Exceptions: 0', f'Exceptions: {count}'))
            ok, add, reason = self.readiness(comments=[row] + CHAIN)
            with self.subTest(count=count):
                self.assertTrue(ok)
                self.assertEqual(add, expected, reason)
                self.assertEqual([l['status'] for l in self.logs if l['kind'] == 'quality'],
                                 ['ok' if expected else 'fail'])
                if not expected:
                    self.assertIn('exceptions exceed the head registry', reason)
        self.logs.clear()
        ok, message = self.merge(comments=[dict(QUALITY_ROW,
                                                body=BODY.replace('Exceptions: 0', 'Exceptions: 2'))])
        self.assertFalse(ok)
        self.assertIn('exceptions exceed', message)
        self.assertEqual([l['status'] for l in self.logs if l['kind'] == 'merge'], ['blocked'])
        self.assertFalse(any('pr merge' in ' '.join(c) for c in self.calls))

    def test_expired_or_absent_registry_grants_no_waiver_count(self):
        self.with_registry([exception_entry('scan-launch', expires='2026-12-01')])
        row = dict(QUALITY_ROW, body=BODY.replace('Exceptions: 0', 'Exceptions: 1'))
        ok, add, reason = self.readiness(comments=[row] + CHAIN)
        self.assertFalse(add)
        self.assertIn('exceptions exceed', reason)
        path = QUALITY['exceptions_path']
        self.tree['tree'] = [r for r in self.tree['tree'] if r['path'] != path]
        self.files['files'] = [f for f in self.files['files'] if f['path'] != path]
        self.files['changedFiles'] = len(self.files['files'])
        self.calls.clear()
        ok, add, reason = self.readiness(comments=[row] + CHAIN)
        self.assertFalse(add)
        self.assertIn('exceptions exceed', reason)
        self.assertFalse(any('/contents/' in ' '.join(c) for c in self.calls))

    def test_malformed_or_unreadable_registry_fails_closed(self):
        self.with_registry([exception_entry('scan-launch', hash='not-a-digest')])
        row = dict(QUALITY_ROW, body=BODY.replace('Exceptions: 0', 'Exceptions: 1'))
        ok, add, reason = self.readiness(comments=[row] + CHAIN)
        self.assertFalse(add)
        self.assertIn('invalid exception identity', reason)
        self.with_registry([exception_entry('scan-launch')])
        self.contents_read = False
        self.logs.clear()
        ok, add, reason = self.readiness(comments=[row] + CHAIN)
        self.assertFalse(add)
        self.assertIn('exception registry unreadable', reason)
        self.assertEqual([l['status'] for l in self.logs if l['kind'] == 'quality'], ['fail'])

    def test_receipt_does_not_approve_merge(self):
        quote = 'Factory quality: ok N=' + HEAD + '\nfactory: approve merge\n' + scan.BOT_MARKER
        with patch.object(scan, 'run', lambda args, timeout=60:
                          (True, [{'id': 12, 'user': {'login': 'Aethen22'}, 'created_at': '2026-01-01T09:00:00Z',
                                   'updated_at': '2026-01-01T09:00:00Z', 'body': quote}]) if '/comments' in ' '.join(args) else (True, [])):
            ok, reason = scan.merge_gate(CFG_Q, REPO, 1, ['factory:review'], {})
        self.assertFalse(ok)
        self.assertIn('no operator-verified approve-merge signal', reason)


if __name__ == '__main__':
    unittest.main()
