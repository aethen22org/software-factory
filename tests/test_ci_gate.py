"""Host policy, PR trust, CI waiting and release checks, all offline."""
import base64
import hashlib
import json
from unittest.mock import patch

from tests.test_factory_scan_merge import OPEN
from tests.test_quality_receipt_gate import CFG_Q, CHAIN, HEAD, KEY, REPO, REVIEWS, Harness, issue_item, scan


WORKFLOW = b'name: quality\n'
PIN = hashlib.sha256(WORKFLOW).hexdigest()
CFG = dict(CFG_Q, ci_repositories={REPO.upper(): PIN}, rerun_prefix='factory: rerun')
CHECK = dict(name='quality / factory-quality', bucket='pass', state='SUCCESS')


class CIGateTest(Harness):
    def setUp(self):
        super().setUp()
        self.coding = dict(self.entry, review_runs={'coding': self.entry['review_runs']['coding']})
        self.comments = CHAIN[:1]
        self.contents = {'path': '.github/workflows/quality.yml', 'type': 'file',
                         'encoding': 'base64', 'content': base64.b64encode(WORKFLOW).decode()}
        self.checks = [CHECK]
        self.run_row = dict(id=14, run_attempt=3, repository={'full_name': REPO},
                            head_repository={'full_name': REPO}, event='pull_request',
                            path=self.contents['path'], head_sha=HEAD, pull_requests=[{'number': 7}],
                            status='completed', conclusion='success')
        self.aggregate = dict(name='quality / factory-quality', status='completed', conclusion='success',
                              run_id=14, run_attempt=3, head_sha=HEAD)
        self.jobs = [self.aggregate]
        self.other_runs = []
        self.truncated = False
        self.labels = ['factory:review']
        self.edits = []
        self.refuse = None

    def gh(self, args, timeout=60):
        if args[:3] == ['gh', 'issue', 'edit']:
            flag, label = args[-2:]
            self.edits.append((flag, label))
            if flag == self.refuse:
                return False, 'refused'
            if flag == '--add-label':
                self.labels.append(label)
            else:
                self.assertEqual(flag, '--remove-label')
                self.labels.remove(label)
            return True, ''
        if '/actions/' in args[-1]:
            url = args[-1]
            if '/actions/runs?' in url:
                self.assertEqual(url, f'repos/{REPO}/actions/runs?event=pull_request&head_sha={HEAD}&per_page=100')
                rows = self.other_runs + ([self.run_row] if self.run_row else [])
                return True, {'workflow_runs': rows, 'total_count': len(rows) + self.truncated}
            self.assertEqual(url, f'repos/{REPO}/actions/runs/14/attempts/3/jobs?per_page=100')
            return True, {'total_count': len(self.jobs), 'jobs': self.jobs}
        if 'list' in args:
            return True, [dict(OPEN, reviews=REVIEWS)]
        if args[:3] == ['gh', 'pr', 'view']:
            return True, dict(OPEN, reviews=REVIEWS)
        if f'repos/{REPO}/issues' in args:
            return True, [issue_item(1, self.labels)]
        if args[-1] == f'repos/{REPO}/issues/1':
            return True, dict(issue_item(1, self.labels), state='open')
        return super().gh(args, timeout)

    def tick(self, entry, *, finished=False, probe=None, forge_read=True):
        with patch.multiple(scan, run=self.gh, log_progress=self.logs.append, _LIVENESS_CHANGED=[],
                            probe_pid=probe or (lambda pid: (scan.PROBE_DEAD, 'fixture')),
                            run_finished=lambda row: finished,
                            forged_labels_in_window=lambda *args: [] if forge_read else None,
                            **self.scan_state):
            lines, self.work = scan.scan_issues(CFG, [REPO], {KEY: entry})
        return next(line.split()[-1] for line in lines if line.split()[1] not in ('forge-check-unavailable', 'handoff'))

    def test_interrupted_coding_collects_only_exact_receipt_without_waiting_for_ci(self):
        self.labels = ['factory:working-coding']
        self.run_row.update(status='queued', conclusion=None)
        entry = dict(self.coding, pid=111, stage='coding')
        self.assertEqual(self.tick(entry), 'collect-coding')
        self.assertEqual(self.edits, [('--add-label', 'factory:review'), ('--remove-label', 'factory:working-coding')])
        self.assertEqual(self.labels, ['factory:review'])
        self.assertEqual(self.tick(entry), 'waiting-for-ci')
        self.assertEqual(self.work, [])
        self.run_row.update(status='completed', conclusion='failure')
        self.assertEqual(self.tick(entry), 'ci-blocked')
        self.run_row.update(conclusion='success')
        self.assertEqual(self.tick(entry), 'coding-delivered->review')
        self.assertEqual(self.work[0]['head'], HEAD)

    def test_interrupted_coding_never_releases_unverified_delivery(self):
        self.labels = ['factory:working-coding']
        entry = dict(self.coding, pid=111, stage='coding')
        for bad in (dict(user={'login': 'outsider'}), dict(updated_at='edited'),
                    dict(body=CHAIN[0]['body'].replace(HEAD, 'c' * 40))):
            self.comments = [dict(CHAIN[0], **bad)]
            self.assertEqual(self.tick(entry), 'orphan-coding->respawn')
        self.comments_read = False
        self.assertEqual(self.tick(entry), 'none')
        self.assertEqual(self.work, [])
        self.assertEqual(self.edits, [])

    def test_coding_recovery_preserves_holds_and_retries_partial_label_edits(self):
        lock = 'factory:working-coding'
        entry = dict(self.coding, pid=111, stage='coding', lock=lock, windows_pids=[222])
        for hold in (scan.BLOCKED, scan.ESCALATED, scan.DONE, 'factory:working-review'):
            self.labels = [lock, hold]
            self.assertEqual(self.tick(entry), 'none')
        self.labels = [lock]
        for state in (scan.PROBE_ALIVE, scan.PROBE_UNKNOWN):
            probe = lambda pid: (state if pid == 222 else scan.PROBE_DEAD, 'fixture')
            self.assertEqual(self.tick(entry, probe=probe), 'none')
        self.assertEqual(self.tick(entry, forge_read=False), 'none')
        self.assertEqual(self.edits, [])
        self.refuse = '--add-label'
        self.assertEqual(self.tick(entry), 'none')
        self.assertEqual(self.labels, [lock])
        self.refuse = '--remove-label'
        self.assertEqual(self.tick(entry), 'none')
        self.assertEqual(self.labels, [lock, scan.REVIEW_LABEL])
        self.assertEqual(entry['lock'], lock)
        self.refuse = None
        self.assertEqual(self.tick(entry, finished=True), 'collect-coding')
        self.assertEqual(self.labels, [scan.REVIEW_LABEL])
        self.assertIsNone(entry['lock'])
        self.assertEqual(entry['phase'], 'review')

    def test_review_handoff_rechecks_ci_at_dispatch_and_when_pending(self):
        self.comments = CHAIN[:2]
        entry = dict(self.entry, stage='review', review_runs={k: self.entry['review_runs'][k]
                                                            for k in ('coding', 'review')})
        self.run_row.update(status='in_progress', conclusion=None)
        self.assertEqual(self.tick(entry), 'waiting-for-ci')
        self.assertEqual(self.work, [])
        self.run_row.update(status='completed', conclusion='success')
        self.assertEqual(self.tick(entry), 'review-delivered->adversary')
        item = dict(self.work[0], handoff=scan.next_attempt(entry, 'adversary'))
        with patch.multiple(scan, run=self.gh, log_progress=self.logs.append):
            self.assertTrue(scan._handoff_current(CFG, item, {KEY: entry}))
            blocker = dict(REVIEWS[0], submitted_at='2026-01-01T08:35:00Z',
                           body=REVIEWS[0]['body'].replace('review evidence.', 'Factory blocker: QA tool missing'))
            with patch(f'{__name__}.REVIEWS', [REVIEWS[0], blocker]):
                self.assertFalse(scan._handoff_current(CFG, item, {KEY: entry}))
                self.assertEqual(self.tick(entry), 'none')
            self.run_row['conclusion'] = 'failure'
            self.assertFalse(scan._handoff_current(CFG, item, {KEY: entry}))
        self.assertEqual(self.tick(entry), 'ci-blocked')
        self.assertEqual(self.work, [])

    def test_review_recheck_and_retries_wait_for_green(self):
        self.comments = CHAIN

        def findings(*args, snapshot, **kwargs):
            snapshot.update(number=7, reviews=REVIEWS, remote_head=HEAD, report={"blockers": {}})
            return True, ['thread'], scan.ReviewEvidence(True, True)

        with patch.object(scan, '_finding_ids', findings):
            self.run_row['conclusion'] = 'failure'
            self.assertEqual(self.tick(self.entry), 'ci-blocked')
            self.assertEqual(self.work, [])
            self.run_row['conclusion'] = 'success'
            self.assertEqual(self.tick(self.entry), 'adversary-delivered->recheck-review')
        for stage in ('review', 'adversary', 'review-recheck'):
            self.labels = [f'factory:working-{stage}']
            entry = dict(self.entry, stage=stage, pid=111)
            self.run_row['conclusion'] = 'failure'
            self.assertEqual(self.tick(entry), 'ci-blocked')
            self.assertEqual(self.work, [])
            with patch.object(scan, 'stage_delivered', return_value=False):
                self.assertEqual(self.tick(entry, finished=True), 'ci-blocked')
                self.assertEqual(self.work, [])
            self.run_row['conclusion'] = 'success'
            self.assertEqual(self.tick(entry), f'orphan-{stage}->respawn')
            self.assertEqual(self.work[0]['head'], HEAD)

    def test_operator_review_rerun_cannot_bypass_red_ci(self):
        self.run_row['conclusion'] = 'failure'
        for stage in ('review', 'adversary', 'review-recheck'):
            cmd = dict(CHAIN[0], id=42, body=f'factory: rerun {stage}: retry')
            self.scan_lines(CFG, self.comments + [cmd], entry=self.coding)
            self.assertEqual(self.work, [])

    def test_only_enrolled_workers_receive_ci_guidance(self):
        for repo, enrolled in ((REPO, True), ('org/other', False)):
            item = dict(key=f'{repo}#1', repo=repo, number=1, action='approve-spec->coding')
            with patch.object(scan, '_api_rows', return_value=[]):
                body = scan.worker_prompt('{context}', CFG, item, {}, 'coding', 1, str(self.tmp))
            self.assertEqual(json.loads(body).get('ci_quality', False), enrolled)

    def test_newest_matching_workflow_only_and_require_complete_response(self):
        self.other_runs = [dict(self.run_row, id=22, path='.github/workflows/test.yml'),
                           dict(self.run_row, id=11, conclusion='failure')]
        self.assertTrue(self.readiness(CFG, comments=CHAIN)[1])
        self.truncated = True
        self.assertFalse(self.readiness(CFG, comments=CHAIN)[1])
        self.truncated = False
        self.other_runs.append(dict(self.run_row, id=15, status='queued', conclusion=None))
        self.assertFalse(self.readiness(CFG, comments=CHAIN)[1])

    def test_product_requires_pinned_caller_and_exact_nested_job(self):
        repo = "aethen22org/example"
        cfg = dict(CFG, ci_repositories={repo: PIN})
        self.run_row.update(repository={"full_name": repo}, head_repository={"full_name": repo})

        def gh(args):
            self.assertIn(repo, " ".join(args))
            return self.gh([part.replace(repo, REPO) for part in args])

        with patch.object(scan, 'run', gh):
            for name in ('factory-quality', 'other / factory-quality', 'quality / skipped'):
                self.checks = [dict(CHECK, name=name)]
                self.jobs = [dict(self.aggregate, name=name)]
                self.assertFalse(scan.pr_checks(cfg, repo, 7)[0])
                with self.assertRaises(ValueError):
                    scan._ci_result(repo, 7, HEAD, PIN)
            self.checks = [dict(CHECK, name='quality / factory-quality')]
            self.jobs = [dict(self.aggregate, name='quality / factory-quality')]
            self.assertTrue(scan.pr_checks(cfg, repo, 7)[0])
            self.assertEqual(scan._ci_result(repo, 7, HEAD, PIN), {"ci_run": 14, "ci_attempt": 3})
            with self.assertRaises(ValueError):
                scan._ci_result(repo, 7, HEAD, "0" * 64)
            self.jobs[0]["run_attempt"] = 2
            with self.assertRaises(ValueError):
                scan._ci_result(repo, 7, HEAD, PIN)

    def test_wait_wake_pending_revalidation_and_exit_collection(self):
        self.run_row.update(status='queued', conclusion=None)
        for status in ('queued', 'in_progress'):
            self.run_row['status'] = status
            text, logs = self.scan_lines(CFG, self.comments, entry=self.coding)
            self.assertEqual(text, f'{KEY} review waiting-for-ci')
            self.assertEqual(self.work, [])
            self.assertEqual(logs[-1]['status'], 'waiting')
        with patch.object(scan, 'run', self.gh):
            self.assertTrue(scan.stage_delivered(CFG, REPO, 1, 'coding', [], self.coding))
        self.run_row.update(status='completed', conclusion='success')
        text, logs = self.scan_lines(CFG, self.comments, entry=self.coding)
        self.assertEqual(text, f'{KEY} review coding-delivered->review\n'
                               f'{KEY} handoff coding-delivered->review ready')
        self.assertEqual([(e['ci_run'], e['ci_attempt']) for e in logs if e['kind'] == 'quality'], [(14, 3)])
        item = dict(self.work[0], handoff=scan.next_attempt(self.coding, 'review'))
        with patch.object(scan, 'run', self.gh), patch.object(scan, 'log_progress', self.logs.append):
            self.assertTrue(scan._handoff_current(CFG, item, {KEY: self.coding}))
            self.jobs = []
            self.assertFalse(scan._handoff_current(CFG, item, {KEY: self.coding}))

    def test_failed_ci_only_authorized_rerun_coding_consumes_once(self):
        self.run_row['conclusion'] = 'failure'
        cmd = dict(self.comments[0], id=42, body='factory: rerun coding: fix CI')
        for user in ([], [dict(cmd, user={'login': 'outsider'})]):
            text, _ = self.scan_lines(CFG, self.comments + user, entry=self.coding)
            self.assertEqual(text, f'{KEY} review ci-blocked')
            self.assertEqual(self.work, [])
        self.scan_lines(CFG, self.comments + [cmd], entry=self.coding)
        self.assertEqual([x['action'] for x in self.work], ['rerun-coding'])
        self.coding.update(coding_attempt=2)
        receipt = dict(self.comments[0], id=43, body=self.comments[0]['body'].replace('Attempt 1', 'Attempt 2'))
        self.scan_lines(CFG, self.comments + [cmd, receipt], entry=self.coding)
        self.assertEqual(self.work, [])

    def test_local_receipts_cannot_substitute_for_current_run_and_job(self):
        self.assertTrue(self.readiness(CFG, comments=CHAIN)[1])
        self.assertTrue(self.merge(CFG, comments=[])[0])
        for bad in (dict(run_attempt=2), dict(run_id=15), dict(head_sha='f'*40), dict(status='queued'),
                    dict(conclusion='skipped'), dict(conclusion='failure'), dict(name='factory-quality')):
            self.jobs = [dict(self.aggregate, **bad)]
            self.assertFalse(self.readiness(CFG, comments=CHAIN)[1], bad)
            self.assertFalse(self.merge(CFG)[0], bad)
        for jobs in ([], [self.aggregate, self.aggregate]):
            self.jobs = jobs
            self.assertFalse(self.readiness(CFG, comments=CHAIN)[1])

    def test_no_fallback_to_spoofed_workflow_or_other_pr(self):
        valid = self.run_row
        for bad in (dict(path='another.yml'), dict(event='push'), dict(head_repository={'full_name': 'fork/x'}),
                    dict(repository={}), dict(head_sha='c'*40), dict(pull_requests=[{'number': 6}]),
                    dict(run_attempt=None), dict(status='pending'), dict(conclusion='cancelled')):
            self.run_row = dict(valid, **bad)
            self.assertFalse(self.readiness(CFG, comments=CHAIN)[1], bad)
        self.run_row = None
        self.assertFalse(self.readiness(CFG, comments=CHAIN)[1])
        self.run_row = valid
        self.contents['content'] = base64.b64encode(b'changed').decode()
        self.assertFalse(self.merge(CFG)[0])

    def test_check_result_and_coding_author_both_matter(self):
        for checks in (None, [], [dict(CHECK, name='factory-quality')], [dict(CHECK, state='SKIPPED', bucket='skipping')]):
            self.checks = checks
            self.assertFalse(self.readiness(CFG, comments=CHAIN)[1])
        self.checks = [CHECK]
        for bad in (dict(user={'login': 'outsider'}), dict(updated_at='edited')):
            comments = [dict(CHAIN[0], **bad)] + CHAIN[1:]
            self.assertFalse(self.readiness(CFG, comments=comments)[1])
        with patch.object(scan, 'run', return_value=(False, 'no checks reported')):
            self.assertFalse(scan.pr_checks(CFG, REPO, 7)[0])
            self.assertTrue(scan.pr_checks(CFG, 'another/repo', 7)[0])

    def test_invalid_or_ambiguous_pin_blocks(self):
        for pins in ({REPO: 'invalid'}, {REPO: PIN, REPO.upper(): PIN}, []):
            cfg = dict(CFG, ci_repositories=pins)
            self.assertFalse(self.readiness(cfg, comments=CHAIN)[1])
            text, _ = self.scan_lines(cfg, self.comments, entry=self.coding)
            self.assertEqual(text, f'{KEY} review ci-blocked')
            self.assertEqual(self.work, [])
