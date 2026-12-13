"""Exercise conversation -> session -> run without a live host."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from helpers import REPO
from honey import intent, local, runbook, scope, tasks
from honey.rsi import store


class Requirements(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name, 'repo').resolve()
        self.repo.mkdir()
        env = patch.dict(os.environ, HONEY_HOME=str(self.repo.parent / 'state'),
                         GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1', HONEY_NO_AUTOUPDATE='1')
        env.start()
        subprocess.run(['git', 'init', '-q'], cwd=self.repo, check=True)
        subprocess.run(['git', '-c', 'user.name=Fixture', '-c', 'user.email=test@example.invalid',
                        'commit', '--allow-empty', '-qm', 'initial'], cwd=self.repo, check=True)
        self.addCleanup(env.stop)
        self.ctx = SimpleNamespace(payload={'cwd': str(self.repo)}, state={})
        self.file = local.session_file('codex', 'test')

    def say(self, text):
        tasks.advance(self.ctx, text)
        store.write_json(self.file, self.ctx.state)
        return self.ctx.state['task']

    def cli(self, *args, cwd=None, code=0):
        cmd = [sys.executable, str(Path(REPO, 'bin/honey')), 'run', args[0], '--json', *args[1:]]
        r = subprocess.run(cmd, cwd=cwd or self.repo, text=True, capture_output=True, timeout=25)
        self.assertEqual(r.returncode, code, (r.stderr, r.stdout[:450]))
        self.assertNotIn('Traceback', r.stderr)
        return json.loads(r.stdout) if not code else r.stderr

    def test_status_is_not_a_proposal(self):
        t = self.say('Fix the parser.')
        t['constraints'] = ['Keep the API.']
        for status in ('Could you update me on the export?', 'Please update me on the current status.',
                       'Can you update me on everything I asked for?', 'Any progress?', 'Are we done?'):
            self.assertIs(t, self.say(status))
            self.assertIs(t, self.say('Continue.'))
        self.assertNotEqual(t['id'], self.say('Can you update the API?')['id'])

    def test_confirmations_keep_proposed_work_without_authority(self):
        for confirmation in ('Go ahead.', 'Please do it.', 'Yes, go ahead.', 'Do it.', "Let’s do it.", 'Go for it.'):
            t = self.say('Can you fix the parser and push?')
            t['constraints'] = ['Keep callers.']
            answer = self.say(confirmation)
            self.assertEqual((answer['request'], answer['constraints'], answer['mode'], answer['approved_actions']),
                             (t['request'], ['Keep callers.'], 'execute', []))

    def test_added_system_operation_keeps_its_special_checks(self):
        for prompt, operation in [('Also uninstall Demo.app.', 'uninstall'),
                                  ('Also disable the preview at startup.', 'startup')]:
            self.say('Fix CSV export.')
            task = self.say(prompt)
            self.assertEqual(task['operation'], operation)
            self.assertEqual(task['requirements'][-1]['checks'], tasks.CHECKS[operation])
            self.cli('start', '--from-task', '--session', 'test', code=2)

    def test_mixed_status_lists_are_actions(self):
        for prefix in ('1)', '-', '•', '*', '1.'):
            q = f"What's the status? Then do the following:\n{prefix} Fix export\n{prefix} Add regression tests"
            self.assertFalse(intent.status_check(q))
            self.assertEqual(runbook.asks(q), ['Fix export', 'Add regression tests'])
            t = self.say(q)
            self.assertEqual([r['title'] for r in t['requirements']], runbook.asks(q))
            self.assertEqual(len(set(t['checks'])), 2)
            self.assertEqual(self.say('Continue.')['id'], t['id'])

    def test_also_keeps_pending_work_and_no_stale_or_shared_credit(self):
        first = self.say('Fix the CSV export.')
        first['evidence'] = {'verification': {'marker': 'prior-work'}}
        key = runbook.task_key('codex', 'test', first)
        second = self.say('Also fix the JSON export.')
        self.assertNotEqual(key, runbook.task_key('codex', 'test', second))
        self.assertEqual([r['title'] for r in second['requirements']], ['Fix the CSV export.', 'Also fix the JSON export.'])
        self.assertEqual(tasks.missing(self.ctx.state), ['verification', 'ask-2'])
        self.assertFalse(second['evidence'])
        self.assertEqual(len(scope.handoff(self.ctx.state)['requirements']), 2)

    def test_long_list_preserved_and_overflow_visible(self):
        titles = ['Add report number ' + str(i) + ' with all fields and the optional separator parameter for the new export.' for i in range(4)]
        goal = 'Finish reporting\n' + '\n'.join(f'{i}. {title}' for i, title in enumerate(titles, 1))
        self.say(goal)
        run = self.cli('start', '--from-task', '--session', 'test')
        self.assertEqual([s['title'] for s in run['steps'][:-1]], titles)
        self.cli('cancel')
        self.say('Fix export. ' + 'word ' * 500)
        self.assertIn('scope-incomplete', tasks.missing(self.ctx.state))
        self.assertIn('incomplete', self.cli('start', '--from-task', '--session', 'test', code=2))

    def verify(self, step):
        job = self.cli('claim', '--worker', 'owner', '--step', step)
        return self.cli('check', '--claim', job['claim'], '--check', job['checks'][0],
                        '--', sys.executable, 'tests/test_export.py')

    def amended(self, view):
        return self.cli('amend', '--from-task', '--run-id', view['run_id'], '--revision', str(view['revision']))

    def test_late_obligation_reopens_an_integrated_run_and_retains_csv(self):
        (self.repo / 'tests').mkdir()
        (self.repo / 'tests/test_export.py').write_text('assert 2 + 2 == 4\n')
        self.say('Fix CSV export.')
        self.cli('start', '--from-task', '--session', 'test')
        self.verify('implement')
        before = self.verify('integrate')
        self.say('Also fix JSON export.')
        self.assertIn('origin task', self.cli('finish', code=2))
        self.assertEqual(self.cli('next')['action'], 'amend')
        self.cli('amend', '--from-task', '--run-id', before['run_id'], '--revision', '1', code=2)
        updated = self.amended(before)
        self.assertEqual(updated['steps'][0]['results'], before['steps'][0]['results'])
        self.assertEqual(updated['steps'][-1]['needs'], ['implement', 'ask-2'])
        self.assertEqual(updated['next']['step'], 'ask-2')
        self.assertNotIn('binding', updated)
        self.verify('ask-2')
        self.verify('integrate')
        self.assertEqual(self.cli('finish')['state'], 'complete')

    def test_amend_revokes_old_claim_and_rejects_substitution(self):
        self.say('Fix CSV export.')
        self.cli('start', '--from-task', '--session', 'test')
        job = self.cli('claim', '--worker', 'writer')
        self.say('Also fix JSON export.')
        step = self.amended(job)
        self.cli('renew', '--claim', job['claim'], code=2)
        self.say('Fix a different issue.')
        self.cli('amend', '--from-task', '--run-id', step['run_id'], '--revision', str(step['revision']), code=2)
        self.assertEqual(self.cli('next')['action'], 'decision')

    def test_publication_veto_and_incomplete_list(self):
        from honey import automatic
        self.say('Fix CSV export.')
        run = self.cli('start', '--from-task', '--session', 'test', '--base', 'main')
        self.say("Don't open a PR yet.")
        automatic._capture(self.ctx, "Don't open a PR yet.")
        store.write_json(self.file, self.ctx.state)
        self.assertIn('delivery', self.cli('amend', '--from-task', '--run-id', run['run_id'],
                                         '--revision', str(run['revision']), code=2))
        self.cli('cancel')
        self.cli('start', '--from-task', '--session', 'test', '--base', 'main', code=2)
        self.say('\n'.join('- Fix bug %s' % i for i in range(10)))
        self.assertIn('scope-incomplete', tasks.missing(self.ctx.state))

    def task(self, action, *args, code=0):
        cmd = [sys.executable, str(Path(REPO, 'bin/honey')), 'task', action, '--json', '--session', 'test', *args]
        r = subprocess.run(cmd, cwd=self.repo, text=True, capture_output=True, timeout=25)
        self.assertEqual(r.returncode, code, (r.stderr, r.stdout[:450]))
        self.assertNotIn('Traceback', r.stderr)
        return json.loads(r.stdout) if not code else r.stderr

    def test_versioned_correction_and_checkpoint_are_selective(self):
        (self.repo / 'tests').mkdir()
        (self.repo / 'tests/test_export.py').write_text('assert 2 + 2 == 4\n')
        self.say('Fix CSV export.')
        self.say('Also fix JSON export.')
        self.cli('start', '--from-task', '--session', 'test')
        self.verify('ask-1')
        done = self.verify('ask-2')
        args = ('--task-id', self.ctx.state['task']['id'], '--requirement', 'ask-2', '--request', 'Keep JSON field order', '--revision', '2')
        changed = self.task('amend', *args)['task']
        self.task('amend', *args, code=2)
        self.assertEqual([r['revision'] for r in changed['requirements']], [1, 2])
        updated = self.amended(done)
        self.assertEqual(updated['steps'][0]['results'], done['steps'][0]['results'])
        self.assertEqual(updated['steps'][1]['state'], 'stale')
        self.assertEqual(updated['steps'][1]['title'], 'Keep JSON field order')
        self.task('checkpoint', '--name', 'revised')
        self.task('resume', '--session', 'other', '--name', 'revised')
        restored = local.read_session(local.session_file('codex', 'other'))['task']
        self.assertEqual(restored['requirements'], changed['requirements'])
        self.assertEqual(restored['evidence'], {})
        self.assertEqual(restored['approved_actions'], [])

    def test_replacement_is_fenced_and_paraphrases_preserve_work(self):
        for prefix in ('Also', 'Additionally,', 'In addition,'):
            first = self.say('Fix the CSV export.')
            next_task = self.say(prefix + ' fix the JSON export.')
            self.assertEqual(first['id'], next_task['id'])
            self.assertEqual(len(next_task['requirements']), 2)
        with patch('time.time_ns', return_value=1797185770885908400):
            old = self.say('Fix export.')
            replacement = self.say('Fix unrelated command.')
        self.assertNotEqual(old['id'], replacement['id'])
        self.assertEqual(scope.handoff(self.ctx.state)['task_id'], replacement['id'])
        self.task('amend', '--task-id', old['id'], '--revision', '1', '--requirement', 'ask-1',
                  '--request', 'Fix a typo', code=2)
        self.assertEqual(tasks.command_kind('honey run amend --from-task --run-id x --revision 1'), 'state')

    def test_inline_actions_keep_their_own_checks(self):
        task = self.say('Repair CSV export, preserve the optional separator, update the guide and open a draft PR against staging.')
        self.assertEqual(len(task['requirements']), 4)
        self.assertEqual(len(set(task['checks'])), 4)
        task = self.say('Fix the separator for "apples, oranges and pears".')
        self.assertEqual(len(task['requirements']), 1)

    def test_task_set_cannot_collapse_multiple_checks(self):
        self.say('Fix CSV export.')
        self.say('Also fix JSON export.')
        saved = self.task('set', '--mode', 'execute', '--operation', 'code', '--check', 'tests')['task']
        self.assertEqual(saved['checks'], ['tests', 'ask-2'])
        self.assertEqual(saved['requirements'][1]['title'], 'Also fix JSON export.')
        self.task('set', '--mode', 'execute', '--check', 'ask-2', code=2)

    def test_metadata_does_not_replace_scope_and_constraints_revoke_old_results(self):
        from honey import automatic
        t = self.say('Fix CSV export.')
        key = runbook.task_key('codex', 'test', t)
        tasks.record_tool(self.ctx, dict(kind='edit', path='parser.py', completed=True))
        self.assertEqual(key, runbook.task_key('codex', 'test', t))
        self.assertIs(t, self.say('Keep the optional separator.'))
        t['evidence']['verification'] = {'success': True}
        automatic._capture(self.ctx, 'Keep the optional separator.')
        self.assertFalse(t['evidence'])
        self.assertNotEqual(key, runbook.task_key('codex', 'test', t))
        self.assertEqual(t['scope_revision'], 2)

    def test_nested_caller_and_replaced_run(self):
        subprocess.run(['git', 'init', '-q'], cwd=self.repo, check=True)
        sub = self.repo / 'api'
        sub.mkdir()
        a = self.cli('start', '--goal', 'Fix reports', '--target', 'report.py', cwd=sub)
        self.assertEqual(a['steps'][0]['writes'], ['api/report.py'])
        self.assertEqual(self.cli('next')['run_id'], a['run_id'])
        self.cli('start', '--goal', 'Overlap', code=2)
        self.cli('cancel')
        b = self.cli('start', '--goal', 'Write guide')
        for op in ('dispatch', 'claim'):
            self.cli(op, '--worker', 'late', '--revision', str(a['revision']), code=2)
            self.cli(op, '--worker', 'late', '--revision', str(b['revision']), '--run-id', a['run_id'], code=2)
        valid = self.cli('dispatch', '--worker', 'writer', '--run-id', b['run_id'], '--revision', str(b['revision']))
        self.assertEqual(valid['assignments'][0]['owner'], 'writer')


if __name__ == '__main__':
    unittest.main()
