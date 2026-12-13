"""Exercise scheduling with disposable Git workspaces and real check processes."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import helpers  # Isolate Honey and load this checkout before importing the coordinator.
from honey import run, run_records, runbook


class AdaptiveSchedule(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        env = patch.dict(os.environ, HOME=str(self.root), HONEY_HOME=str(self.root / 'honey'),
                         GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull, HONEY_NO_AUTOUPDATE='1',
                         PYTHONDONTWRITEBYTECODE='1', CODEX_THREAD_ID='')
        env.start()
        self.addCleanup(env.stop)
        (self.repo / 'tests').mkdir()
        (self.repo / 'tests/check.py').write_text(
            'import sys\nfrom pathlib import Path\n'
            'names = sys.argv[1:] or ["data"]\n'
            'raise SystemExit(int(any(Path(name).read_text() != name for name in names)))\n')
        for args in (['init', '-q', '-b', 'main'], ['add', 'tests'],
                     ['-c', 'user.name=test', '-c', 'user.email=test@example.invalid', 'commit', '-qm', 'fixture']):
            subprocess.run(['git', *args], cwd=self.repo, check=True, capture_output=True)
        self.parser = run.parser()

    def call(self, *args, argv=()):
        options = self.parser.parse_args(args)
        options.argv = list(argv)
        return run.operate(options, str(self.repo))

    def start(self, steps, *options):
        path = self.root / 'plan.json'
        path.write_text(json.dumps(dict(goal='Export reports', steps=steps)))
        return self.call('start', '--plan', str(path), *options)

    def claim(self, worker='lead', *options):
        return self.call('claim', '--worker', worker, *options)

    def check(self, job, *names, failed=False, check=None):
        result = self.call('check', '--claim', job['claim'], '--check', check or job['checks'][0],
                           argv=[sys.executable, 'tests/check.py', *names])
        self.assertIs(result['failed'], failed)
        return result['next']

    def test_automatic_outputs_finish_with_one_integration(self):
        for size in range(2, 10):
            names = [f'ask-{i}' for i in range(1, size + 1)]
            goal = 'Add reports\n' + '\n'.join(f'{i}. Add part {i}' for i in range(1, size + 1))
            nxt = self.call('start', '--goal', goal)['next']
            trace = []
            while nxt['action'] == 'claim' and len(trace) < 3 * size:
                job = self.claim()
                name = job['step']
                self.assertEqual(nxt['batch'], [name])
                self.assertEqual(nxt['step'], name)
                trace.append(name)
                if name != 'integrate' and job['attempt'] == 1:
                    (self.repo / name).write_text(name)
                nxt = self.check(job, *(names if name == 'integrate' else [name]))
            self.assertEqual(nxt['action'], 'finish', trace)
            self.assertEqual(trace, names + names[:-1] + ['integrate'])
            final = self.call('finish')
            self.assertEqual(final['state'], 'complete')
            self.assertEqual(sum(s.get('refreshes', 0) for s in final['steps']), size - 1)
            self.assertEqual(self.call('lessons')['history'][-1]['rework'], 0)
            for name in names:
                (self.repo / name).unlink()

    def test_shared_input_invalidates_consumers_and_dependents_only(self):
        shared = self.repo / 'contract'
        shared.write_text('v1')
        self.start([dict(id='one', writes=['one'], inputs=['contract']),
                    dict(id='two', writes=['two'], inputs=['contract']),
                    dict(id='other', writes=['other']),
                    dict(id='child', writes=['child'], needs=['two'])], '--attempts', '1')
        for name in ('one', 'two', 'other', 'child', 'integrate'):
            job = self.claim()
            self.assertEqual(job['step'], name)
            (self.repo / name).write_text(name)
            self.check(job, name)
        shared.write_text('v2')
        status = self.call('status')
        self.assertEqual([s['state'] for s in status['steps']], ['stale', 'stale', 'passed', 'stale', 'stale'])
        self.assertEqual(status['next']['ready'], ['one', 'two'])
        for name in ('one', 'two', 'child', 'integrate'):
            job = self.claim()
            self.assertEqual(job['step'], name)
            self.check(job, name)
        self.assertEqual(self.call('finish')['state'], 'complete')

    def test_refreshes_do_not_spend_retries_but_actual_failures_stop(self):
        data = self.repo / 'data'
        data.write_text('data')
        self.start([dict(id='part', writes=['data'], inputs=['contract'])])
        self.check(self.claim(), 'data')
        for i in range(4):
            (self.repo / 'contract').write_text(f'v{i}')
            self.check(self.claim(), 'data')
        for i in range(3):
            data.write_text(f'broken-{i}')
            nxt = self.check(self.claim(), 'data', failed=True)
            if i < 2:
                self.assertEqual(nxt['action'], 'retry')
                self.call('retry', '--step', 'part')
        self.assertEqual(nxt['action'], 'decision')
        self.assertEqual((nxt['attempt'], nxt['refreshes'], nxt['failures']), (8, 5, 3))
        with self.assertRaisesRegex(ValueError, 'attempt'):
            self.call('retry', '--step', 'part')

    def test_input_cycle_stops_both_explicit_claim_and_dispatch(self):
        data = self.repo / 'data'
        (self.repo / 'report').write_text('report')
        self.start([dict(id='part', writes=['report'], inputs=['data'])], '--attempts', '1')
        for value in ('a', 'b', 'c'):
            data.write_text(value)
            self.check(self.claim(), 'report')
        data.write_text('b')
        nxt = self.call('next')
        self.assertEqual((nxt['action'], nxt['batch']), ('decision', []))
        self.assertIn('cycle', nxt['reason'])
        with self.assertRaisesRegex(ValueError, 'cycle'):
            self.claim('lead', '--step', 'part')
        with self.assertRaisesRegex(ValueError, 'batch'):
            self.call('dispatch', '--worker', 'one', '--revision', str(nxt['revision']), '--run-id', nxt['run_id'])

    def test_queued_refresh_rechecks_its_input_after_another_worker_saves(self):
        data = self.repo / 'data'
        (self.repo / 'report').write_text('report')
        self.start([dict(id='part', writes=['report'], inputs=['data']),
                    dict(id='other', writes=['other'])], '--workers', '2')
        other = self.claim('peer', '--step', 'other')
        for value in ('a', 'b', 'c'):
            data.write_text(value)
            self.check(self.claim(), 'report')
        data.write_text('b')
        self.call('renew', '--claim', other['claim'])
        self.assertIn('cycle', self.call('next')['blocked']['part'])
        data.write_text('d')
        self.assertEqual(self.call('next')['batch'], ['part'])
        self.check(self.claim(), 'report')

    def test_resume_rechecks_passed_work_with_a_finite_run_budget(self):
        (self.repo / 'report').write_text('report')
        self.start([dict(id='part', writes=['report'])], '--attempts', '1')
        for _ in range(5):
            self.check(self.claim(), 'report')
            nxt = self.check(self.claim(), 'report')
            self.assertEqual(nxt['action'], 'finish')
            self.call('pause')
            nxt = self.call('resume')['next']
        self.assertEqual(nxt['action'], 'decision')
        self.assertIn('refresh budget', nxt['reason'])
        with self.assertRaisesRegex(ValueError, 'outstanding'):
            self.call('finish')

    def test_expired_and_revoked_claims_are_bounded_without_proof_credit(self):
        self.start([dict(id='report')], '--lease', '5', '--attempts', '2')
        old = self.claim()
        with patch('time.time', return_value=old['expires'] + 1):
            new = self.claim('new')
        with self.assertRaisesRegex(ValueError, 'stale'):
            self.call('renew', '--claim', old['claim'])
        self.call('pause')
        nxt = self.call('resume')['next']
        with self.assertRaisesRegex(ValueError, 'stale'):
            self.call('renew', '--claim', new['claim'])
        self.assertEqual(nxt['action'], 'decision')
        item = self.call('status')['steps'][0]
        self.assertEqual(item['abandoned'], 2)
        self.assertEqual(item.get('refreshes', 0), 0)

    def test_batch_prefers_untouched_work_and_explains_limits(self):
        data = self.repo / 'data'
        data.write_text('data')
        self.start([dict(id='old', writes=['data']),
                    dict(id='api', writes=['src']),
                    dict(id='reader', writes=[], inputs=['src/model']),
                    dict(id='docs', writes=['docs']),
                    dict(id='child', writes=['web'], needs=['api'])], '--workers', '3')
        self.check(self.claim(), 'data')
        data.write_text('changed')
        nxt = self.call('next')
        self.assertEqual(nxt['ready'], ['api', 'reader', 'docs', 'old'])
        self.assertEqual(nxt['batch'], ['api', 'docs', 'old'])
        reasons = nxt['concurrency']['limited_by']
        self.assertIn('src/model', reasons['reader'])
        self.assertIn('api', reasons['child'])
        jobs = self.call('dispatch', '--worker', 'one', '--worker', 'two',
                         '--revision', str(nxt['revision']), '--run-id', nxt['run_id'])['assignments']
        self.assertEqual([j['step'] for j in jobs], ['api', 'docs'])
        with self.assertRaisesRegex(ValueError, 'overlap'):
            self.claim('reader', '--step', 'reader')
        with self.assertRaisesRegex(ValueError, 'prerequisite'):
            self.claim('child', '--step', 'child')
        view = self.call('handoff')
        facts = view['handoff']
        self.assertEqual(facts['owners'], {'api': 'one', 'docs': 'two'})
        self.assertEqual(facts['stale']['old']['paths'], ['data'])
        self.assertEqual(facts['decisive_check'], 'tests')
        self.assertIn('reader', facts['blockers'])
        self.assertTrue(all(j['claim'] not in json.dumps(facts) for j in jobs))

    def test_handoff_after_failure_identifies_the_decisive_check(self):
        (self.repo / 'broken').write_text('wrong')
        self.start([dict(id='one', checks=['lint', 'unit'])])
        job = self.claim()
        nxt = self.check(job, 'broken', failed=True, check='unit')
        self.assertEqual(nxt['decisive_check'], 'unit')
        view = self.call('handoff')
        facts = view['handoff']
        self.assertEqual(facts['last_failure']['check'], 'unit')
        self.assertEqual(facts['last_failure']['exit_code'], 1)
        self.assertEqual(facts['changes'][-1]['event'], 'failed')
        self.assertIn('retry', facts['action'])
        self.call('retry', '--step', 'one', '--recovery', 'fix-test')
        self.check(self.claim(), 'broken', failed=True, check='unit')
        repeated = self.call('handoff')
        self.assertEqual(repeated['next']['action'], 'decision')
        self.assertEqual(repeated['handoff']['last_failure']['reported_change'], 'fix-test')

    def test_recovery_source_is_bounded_and_contains_only_run_identity_and_time(self):
        data = self.repo / 'data'
        self.start([dict(id='part', writes=['data'])])
        data.write_text('broken')
        self.check(self.claim(), failed=True)
        self.call('retry', '--step', 'part', '--recovery', 'fix-implementation')
        data.write_text('data')
        self.check(self.claim())
        self.check(self.claim())
        self.call('finish')
        record = runbook.read(str(self.repo))
        lesson = next(row for row in record['lessons'] if row['step'] == 'part')
        source = lesson['recovery_source']
        self.assertEqual(source, dict(run_id=record['run_id'], at=lesson['last']))
        for invalid in (None, dict(source, at=True), dict(source, at=10**12 + 1), dict(source, run_id='bad'),
                        dict(source, extra='unexpected'), dict(run_id=record['run_id'])):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                lesson['recovery_source'] = invalid
                run_records.learning(record)

    def test_validated_counters_and_optional_evidence(self):
        self.start([dict(id='report')])
        (self.repo / 'data').write_text('data')
        self.check(self.claim())
        data = runbook.read(str(self.repo))
        item = data['steps'][0]
        proof = item['results']['tests']
        proof.update(quality='command', test_count=None, outcome='succeeded', learnable=False)
        runbook.validate(data, data['workspace'])
        proof['learnable'] = 1
        with self.assertRaises(ValueError):
            runbook.validate(data, data['workspace'])
        del proof['learnable']
        with self.assertRaises(ValueError):
            runbook.validate(data, data['workspace'])
        for invalid in (dict(refreshes=True), dict(refreshes=1), dict(refresh_inputs=['invalid']),
                        dict(failures=-1), dict(abandoned=2), dict(attempt=4),
                        dict(attempt=0, state='stale', refresh_inputs=[None]),
                        dict(attempt=3, refreshes=2, refresh_inputs=['f' * 64] * 2)):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                run_records.attempts(dict(item, **invalid), 3)


if __name__ == '__main__':
    unittest.main()
