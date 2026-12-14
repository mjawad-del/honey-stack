"""Ordinary hook events use workflow features without per-task CLI requests."""
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

from helpers import REPO, TempHome, ctx_text, hook


class AutomaticWorkflow(unittest.TestCase):
    def setUp(self):
        self.tmp = TempHome()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / 'honey'
        self.project = self.root / 'project'
        self.project.mkdir()
        fake = self.root / 'fake-model.json'
        fake.write_text(json.dumps({'candidates': [], 'session_summary': '', 'none_reason': 'test'}))
        env = patch.dict(os.environ, HONEY_HOME=str(self.home), CODEX_HOME=str(self.root / 'codex'),
                         CLAUDE_CONFIG_DIR=str(self.root / 'claude'), HONEY_FAKE_LLM=str(fake),
                         HONEY_NO_AUTOUPDATE='1')
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop('RSI_CHILD', None)
        os.environ.pop('HONEY_DISABLE', None)

    def event(self, event, *, sid='source', agent='codex', cwd=None, **fields):
        return ctx_text(hook(agent, dict(session_id=sid, cwd=str(cwd or self.project),
                                         hook_event_name=event, **fields)))

    def state(self, sid='source', agent='codex'):
        return json.loads((self.home / 'state/sessions' / (agent + '-' + sid + '.json')).read_bytes())

    def cli(self, *args, code=0):
        result = subprocess.run([sys.executable, str(Path(REPO, 'bin/honey')), *args], cwd=self.project,
                                env=dict(os.environ), text=True, capture_output=True, encoding='utf-8', timeout=15)
        self.assertEqual(result.returncode, code, result.stderr)
        return result.stdout

    def test_prompt_records_constraints_and_compaction_restores_them_without_commands(self):
        self.event('SessionStart', source='startup')
        self.event('UserPromptSubmit', prompt='Fix the parser. Preserve the public API. Do not edit generated files.')
        self.assertEqual(self.state()['task']['constraints'],
                         ['Preserve the public API.', 'Do not edit generated files.'])
        recalled = self.event('SessionStart', source='compact')
        self.assertIn('Preserve the public API.', recalled)
        self.assertIn('Do not edit generated files.', recalled)

    def test_saved_overlay_default_applies_to_new_sessions_and_explicit_off_wins(self):
        self.cli('delusional', 'on', '--default', '--session', 'configured', '--json')
        context = self.event('SessionStart', sid='fresh', source='startup')
        self.assertTrue(self.state('fresh')['delusional'])
        self.assertIn('Delusional mode is on', context)
        self.cli('delusional', 'off', '--session', 'override', '--json')
        context = self.event('SessionStart', sid='override', source='startup')
        self.assertFalse(self.state('override')['delusional'])
        self.assertNotIn('Delusional mode is on', context)
        config = self.home / 'config.json'
        before = config.read_bytes()
        bootstrap = self.cli('bootstrap', '--agent', 'codex', '--session', 'not-created')
        self.assertIn('Delusional mode is on', bootstrap)
        status = json.loads(self.cli('delusional', 'status', '--session', 'not-created', '--json'))
        self.assertTrue(status['delusional'])
        self.assertEqual(config.read_bytes(), before)
        self.assertFalse((self.home / 'state/sessions/codex-not-created.json').exists())

    def test_stop_saves_scope_and_handoff_then_a_fresh_continuation_recovers_without_old_proof(self):
        self.event('SessionStart', source='startup')
        self.event('UserPromptSubmit', prompt='Fix the parser. Preserve the public API.')
        state = self.state()
        old = state['task']['id']
        state['task'].update(approved_actions=['deploy'], private_runtime='PRIVATE_DETAIL',
                             evidence={'verification': {'success': True}}, calls=[{'command': 'PRIVATE_COMMAND'}])
        file = self.home / 'state/sessions/codex-source.json'
        file.write_text(json.dumps(state))
        self.event('Stop', last_assistant_message='Implementation is in progress; verification is still needed.')
        saved = list((self.home / 'state/workflows').rglob('recovery.json'))
        self.assertEqual(len(saved), 1)
        body = saved[0].read_text()
        for private in ('approved_actions', 'PRIVATE_DETAIL', 'PRIVATE_COMMAND', 'evidence'):
            self.assertNotIn(private, body)
        self.assertIn('Preserve the public API.', self.state()['automation']['handoff'])
        self.event('SessionStart', sid='destination', source='startup')
        context = self.event('UserPromptSubmit', sid='destination', prompt='Continue')
        restored = self.state('destination')['task']
        self.assertNotEqual(restored['id'], old)
        self.assertEqual(restored['request'], state['task']['request'])
        self.assertEqual(restored['constraints'], ['Preserve the public API.'])
        for key, expected in (('evidence', {}), ('approved_actions', []), ('calls', []), ('check_outcomes', {})):
            self.assertEqual(restored[key], expected)
        self.assertIn('Recovered', context)
        self.assertIn('Preserve the public API.', context)

    def save_task(self, sid='source', *, agent='codex', cwd=None, request='Fix the parser.'):
        self.event('SessionStart', sid=sid, agent=agent, cwd=cwd, source='startup')
        self.event('UserPromptSubmit', sid=sid, agent=agent, cwd=cwd, prompt=request)
        self.event('Stop', sid=sid, agent=agent, cwd=cwd, last_assistant_message='Work is unfinished.')

    def test_fresh_requests_other_workspaces_and_other_hosts_never_recover_scope(self):
        self.save_task(request='Fix the parser. Preserve the public API.')
        other = self.root / 'other'
        other.mkdir()
        cases = [('fresh', 'codex', self.project, 'Build a new exporter.'),
                 ('different-workspace', 'codex', other, 'Continue'),
                 ('different-host', 'claude', self.project, 'Continue')]
        for sid, agent, cwd, prompt in cases:
            self.event('SessionStart', sid=sid, agent=agent, cwd=cwd, source='startup')
            self.event('UserPromptSubmit', sid=sid, agent=agent, cwd=cwd, prompt=prompt)
            task = self.state(sid, agent)['task']
            self.assertEqual(task['request'], prompt)
            self.assertEqual(task['constraints'], [])

    def test_two_unfinished_tasks_are_reported_as_ambiguous_instead_of_choosing_the_latest(self):
        self.save_task(sid='one', request='Fix the parser.')
        self.save_task(sid='two', request='Build the exporter.')
        self.event('SessionStart', sid='destination', source='startup')
        context = self.event('UserPromptSubmit', sid='destination', prompt='Continue')
        state = self.state('destination')
        self.assertEqual(state['task']['request'], 'Continue')
        self.assertEqual(state['automation']['recovery'], 'ambiguous')
        self.assertIn('Multiple unfinished tasks', context)

    def test_opt_out_pause_and_child_agents_never_write_recovery_state(self):
        self.home.mkdir(parents=True)
        (self.home / 'config.json').write_text('{"automation":{"enabled":false}}')
        self.save_task(request='Fix the parser. Preserve the public API.')
        self.assertEqual(self.state()['task']['constraints'], [])
        self.event('PostCompact')
        self.assertNotIn('compact_pending', self.state())
        self.assertFalse((self.home / 'state/workflows').exists())
        (self.home / 'config.json').write_text('{}')
        self.event('UserPromptSubmit', prompt='honey off')
        self.event('Stop', last_assistant_message='Paused.')
        self.assertFalse((self.home / 'state/workflows').exists())
        self.event('UserPromptSubmit', sid='child', agent_id='child-agent', prompt='Fix the parser.')
        self.event('Stop', sid='child', agent_id='child-agent', last_assistant_message='Work is unfinished.')
        self.assertFalse((self.home / 'state/workflows').exists())
        self.cli('delusional', 'on', '--session', 'source', '--default', code=2)
        self.assertEqual(json.loads((self.home / 'config.json').read_bytes()), {})

    def test_compaction_interrupt_and_session_end_save_the_latest_scope(self):
        self.event('SessionStart', source='startup')
        self.event('UserPromptSubmit', prompt='Fix the parser. Preserve the public API.')
        for event in ('PreCompact', 'PostCompact', 'Interrupt', 'SessionEnd'):
            self.event(event)
            file, = (self.home / 'state/workflows').rglob('recovery.json')
            saved = json.loads(file.read_bytes())['scopes']
            self.assertEqual(len(saved), 1)
            self.assertEqual(saved[0]['event'], event)
            self.assertEqual(saved[0]['scope']['constraints'], ['Preserve the public API.'])

    def test_a_verified_task_is_not_automatically_reopened(self):
        target = self.project / 'result.txt'
        target.write_text('result')
        self.cli('task', 'set', '--session', 'source', '--mode', 'execute', '--request', 'Build the result',
                 '--check', 'output', '--target', str(target))
        self.cli('task', 'verify', '--session', 'source', '--check', 'output', '--present', str(target))
        self.event('Stop', last_assistant_message='DONE. Result verified.')
        self.event('SessionStart', sid='destination', source='startup')
        self.event('UserPromptSubmit', sid='destination', prompt='Continue')
        self.assertEqual(self.state('destination')['task']['request'], 'Continue')

    def test_corrupt_or_untrusted_recovery_records_stay_unchanged_and_cannot_restore_scope(self):
        self.save_task()
        file, = (self.home / 'state/workflows').rglob('recovery.json')
        good = json.loads(file.read_bytes())
        for number, field in enumerate(('schema_version', 'smuggled_proof', 'broken_scope')):
            record = json.loads(json.dumps(good))
            if field == 'schema_version':
                record['schema_version'] = True
            elif field == 'smuggled_proof':
                record['scopes'][0]['scope']['approved_actions'] = ['deploy']
            else:
                record['scopes'][0]['scope']['operation'] = []
            file.write_text(json.dumps(record))
            before = file.read_bytes()
            sid = 'bad-' + str(number)
            self.event('SessionStart', sid=sid, source='startup')
            self.event('UserPromptSubmit', sid=sid, prompt='Continue')
            state = self.state(sid)
            self.assertEqual(file.read_bytes(), before)
            self.assertEqual(state['task']['request'], 'Continue')
            self.assertTrue(state['automation']['errors'])

    def test_automatic_storage_refuses_linked_files_and_directories(self):
        self.save_task()
        file, = (self.home / 'state/workflows').rglob('recovery.json')
        external = self.root / 'outside.json'
        file.rename(external)
        before = external.read_bytes()
        try:
            file.symlink_to(external)
        except OSError as exc:
            self.skipTest('symlink creation unavailable: ' + str(exc))
        self.event('Stop', last_assistant_message='Still unfinished.')
        self.assertEqual(external.read_bytes(), before)
        self.assertTrue(file.is_symlink())
        file.unlink()
        external.rename(file)
        directory = file.parent
        outside = self.root / 'outside-storage'
        directory.rename(outside)
        directory.symlink_to(outside, target_is_directory=True)
        before = (outside / 'recovery.json').read_bytes()
        self.event('Stop', last_assistant_message='Still unfinished.')
        self.assertEqual((outside / 'recovery.json').read_bytes(), before)
        self.assertTrue(self.state()['automation']['errors'])

    def test_concurrent_stops_preserve_distinct_sessions_and_retention_is_bounded(self):
        for sid in ('one', 'two'):
            self.event('UserPromptSubmit', sid=sid, prompt='Fix ' + sid + ' parser.')
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(lambda sid: self.event('Stop', sid=sid, last_assistant_message='Unfinished.'), ('one', 'two')))
        file, = (self.home / 'state/workflows').rglob('recovery.json')
        self.assertEqual({row['session_id'] for row in json.loads(file.read_bytes())['scopes']}, {'one', 'two'},
                         {sid: self.state(sid).get('automation') for sid in ('one', 'two')})
        for number in range(9):
            self.save_task(sid='retained-' + str(number))
        scopes = json.loads(file.read_bytes())['scopes']
        self.assertEqual(len(scopes), 8)
        self.assertNotIn('retained-0', {row['session_id'] for row in scopes})

    def test_active_transfer_survives_rollover_of_unrelated_boundary_saves(self):
        from honey import automatic, dispatch
        self.save_task()
        self.event('UserPromptSubmit', sid='owner', prompt='Continue')
        for index in range(automatic.MAX_SCOPES):
            session = dict(session_id='other-' + str(index), cwd=str(self.project))
            dispatch.handle('codex', dict(session, hook_event_name='UserPromptSubmit', prompt='Only inspect the code.'))
            dispatch.handle('codex', dict(session, hook_event_name='Stop', last_assistant_message='Reviewed.'))
        file, = (self.home / 'state/workflows').rglob('recovery.json')
        scopes = json.loads(file.read_bytes())['scopes']
        self.assertEqual(len(scopes), automatic.MAX_SCOPES)
        self.assertIn('owner', {row['session_id'] for row in scopes})
        self.event('Stop', sid='owner', last_assistant_message='Still working.')
        self.assertNotIn('_save', self.state('owner')['automation']['errors'])

    def test_constraint_capture_ignores_quoted_examples_and_redacts_secrets(self):
        self.event('UserPromptSubmit', prompt='Fix the parser. Preserve the public API. '
                   'Example: "Never run tests."\n```\nDo not build anything.\n```\n'
                   '> Always stop work.\nKeep the token sk-' + 's' * 30 + ' private.')
        constraints = self.state()['task']['constraints']
        self.assertEqual(len(constraints), 2)
        self.assertIn('Preserve the public API.', constraints)
        self.assertNotIn('s' * 30, str(constraints))

    def test_startup_and_task_boundaries_show_status_without_a_status_command(self):
        context = self.event('SessionStart', source='startup')
        self.assertIn('Automatic workflow', context)
        self.assertIn('observed', context.lower())
        context = self.event('UserPromptSubmit', prompt='Fix the parser. Preserve the public API.')
        self.assertIn('verification', context)
        self.assertIn('Fix the parser', context)

    def report(self, name, status='passed', baseline='common'):
        folder = self.project / 'evals/reports'
        folder.mkdir(parents=True, exist_ok=True)
        value = {'schema_version': 1, 'name': name, 'task': 'parser', 'baseline': baseline, 'model': name,
                 'delusional': True, 'elapsed_seconds': 1,
                 'checks': [{'id': 'tests', 'status': status}],
                 'note': 'touch ' + str(self.project / 'must-not-execute')}
        file = folder / (name + '.json')
        file.write_text(json.dumps(value))
        return file

    def test_stop_compares_existing_reports_and_surfaces_the_result_on_the_next_prompt(self):
        self.report('one')
        self.report('two', 'failed')
        self.event('UserPromptSubmit', prompt='Build the parser.')
        self.event('Stop', last_assistant_message='Work is unfinished.')
        comparisons = self.state()['automation'].get('comparisons', [])
        self.assertEqual(len(comparisons), 1)
        self.assertEqual(comparisons[0]['winner'], 'one')
        self.assertFalse((self.project / 'must-not-execute').exists())
        context = self.event('UserPromptSubmit', prompt='Continue')
        self.assertIn('one', context)
        self.assertIn('report', context.lower())

    def test_report_ties_mismatches_and_corruption_never_produce_a_false_winner(self):
        self.report('one')
        two = self.report('two')
        self.event('Stop', last_assistant_message='Review pending.')
        comparison, = self.state()['automation']['comparisons']
        self.assertIsNone(comparison['winner'])
        self.assertEqual(comparison['ties'], [['one', 'two']])
        self.report('two', baseline='other')
        self.event('Stop', last_assistant_message='Review pending.')
        self.assertEqual(self.state()['automation']['comparisons'], [])
        two.write_text('{broken')
        self.event('Stop', last_assistant_message='Review pending.')
        state = self.state()['automation']
        self.assertEqual(state['comparisons'], [])
        self.assertTrue(state['errors'])

    def test_linked_reports_and_incomplete_discovery_cannot_select_a_winner(self):
        for number in range(21):
            self.report('candidate-' + str(number))
        self.event('Stop', last_assistant_message='Review pending.')
        state = self.state()['automation']
        self.assertTrue(state['reports_limited'])
        self.assertEqual(state['comparisons'], [])
        for file in (self.project / 'evals/reports').glob('*.json'):
            file.unlink()
        self.report('one')
        two = self.report('two', 'failed')
        outside = self.root / 'outside-report.json'
        two.rename(outside)
        try:
            two.symlink_to(outside)
        except OSError as exc:
            self.skipTest('symlink creation unavailable: ' + str(exc))
        self.event('Stop', last_assistant_message='Review pending.')
        self.assertEqual(self.state()['automation']['comparisons'], [])
        self.assertTrue(self.state()['automation']['reports_limited'])

    def test_codex_compact_is_silent_then_restates_current_task_once(self):
        self.event('UserPromptSubmit', prompt='Fix the parser. Preserve the public API.')
        self.assertEqual(hook('codex', dict(session_id='source', cwd=str(self.project),
                                            hook_event_name='PostCompact')), {})
        context = self.event('UserPromptSubmit', prompt='Continue.')
        self.assertIn('Preserve the public API.', context)
        self.assertIn('verification', context)
        self.assertNotIn('Context was compacted', self.event('UserPromptSubmit', prompt='Continue.'))

    def test_codex_automatic_compact_can_resume_at_tool_result(self):
        self.event('UserPromptSubmit', prompt='Fix the parser. Preserve the public API.')
        self.event('PostCompact')
        context = self.event('PostToolUse', tool_name='Bash', tool_input={'command': 'pwd'})
        self.assertIn('Preserve the public API.', context)
        self.assertNotIn('Context was compacted', self.event('UserPromptSubmit', prompt='Continue.'))

    def test_codex_compact_never_injects_replaced_task(self):
        self.event('UserPromptSubmit', prompt='Fix the parser. Preserve the public API.')
        self.event('PostCompact')
        context = self.event('UserPromptSubmit', prompt='Fix the unrelated renderer.')
        self.assertNotIn('Context was compacted', context)
        self.assertNotIn('Preserve the public API.', context)

    def test_compact_session_start_consumes_codex_reminder(self):
        self.event('UserPromptSubmit', prompt='Fix the parser. Preserve the public API.')
        self.event('PostCompact')
        self.assertIn('Preserve the public API.', self.event('SessionStart', source='compact'))
        self.assertNotIn('Context was compacted', self.event('UserPromptSubmit', prompt='Continue.'))

    def test_claude_compact_still_restates_constraints_immediately(self):
        self.event('UserPromptSubmit', agent='claude', prompt='Fix the parser. Preserve the public API.')
        self.assertIn('Preserve the public API.', self.event('PostCompact', agent='claude'))

    def test_failed_destination_write_does_not_consume_the_recoverable_source(self):
        from honey import dispatch
        from honey.rsi import store
        self.save_task(request='Fix the original parser.')
        file, = (self.home / 'state/workflows').rglob('recovery.json')
        before = file.read_bytes()
        self.event('SessionStart', sid='destination', source='startup')
        write = store.write_json
        def disk_full(path, *args, **kwargs):
            if str(path).endswith('codex-destination.json'):
                # The previous owner can reach a boundary during the short commit window.
                self.event('Stop', last_assistant_message='Original work still pending.')
                raise OSError('disk full')
            return write(path, *args, **kwargs)
        with patch('honey.rsi.store.write_json', side_effect=disk_full):
            with self.assertRaises(OSError):
                dispatch.handle('codex', {'hook_event_name': 'UserPromptSubmit', 'session_id': 'destination',
                                          'cwd': str(self.project), 'prompt': 'Continue'})
        self.assertEqual(file.read_bytes(), before)
        self.event('SessionStart', sid='third', source='startup')
        self.event('UserPromptSubmit', sid='third', prompt='Continue')
        self.assertEqual(self.state('third')['task']['request'], 'Fix the original parser.')

    def test_constraints_keep_complete_file_paths_and_report_overflow(self):
        self.event('UserPromptSubmit', prompt='Fix the parser. Do not edit generated/client.api.js.')
        self.assertEqual(self.state()['task']['constraints'], ['Do not edit generated/client.api.js.'])
        context = self.event('UserPromptSubmit', prompt='Fix a new parser. ' +
                             ' '.join('Preserve requirement ' + str(n) + '.' for n in range(13)))
        self.assertIn('constraint', context.lower())
        self.assertTrue(self.state()['automation']['errors'])

    def test_every_accepted_continuation_preserves_the_recovered_request_and_constraints(self):
        phrases = ('Resume', 'Please continue', 'Continue the previous task', 'pick up where we left off', 'Carry on')
        for number, phrase in enumerate(phrases):
            with self.subTest(phrase=phrase):
                self.save_task(request='Fix the original parser. Preserve the public API.')
                sid = 'alias-' + str(number)
                self.event('SessionStart', sid=sid, source='startup')
                self.event('UserPromptSubmit', sid=sid, prompt=phrase)
                task = self.state(sid)['task']
                self.assertEqual(task['request'], 'Fix the original parser. Preserve the public API.')
                self.assertEqual(task['constraints'], ['Preserve the public API.'])

    def test_readonly_supersession_cannot_restore_an_older_execution_contract(self):
        self.save_task(request='Fix the original parser. Preserve the public API.')
        self.event('UserPromptSubmit', prompt='Only explain the remaining work. Do not change any files.')
        for sid in ('before-stop', 'after-stop'):
            self.event('SessionStart', sid=sid, source='startup')
            self.event('UserPromptSubmit', sid=sid, prompt='Continue')
            self.assertNotIn('original parser', self.state(sid)['task']['request'])
            self.event('Stop', last_assistant_message='Explained the remaining work; no files changed.')

    def test_quoted_operands_survive_while_quoted_examples_are_not_constraints(self):
        self.event('UserPromptSubmit', prompt='Fix the parser. Do not edit "src/generated/client.js". '
                   'Preserve the "public API". Only use "Python 3.9".\n'
                   "Explain the example: 'Before deployment. Never run tests.'")
        self.assertEqual(self.state()['task']['constraints'],
                         ['Do not edit "src/generated/client.js".', 'Preserve the "public API".', 'Only use "Python 3.9".'])

    def test_report_paths_are_not_reopened_after_the_guarded_read(self):
        from honey import dispatch, local
        self.report('one')
        two = self.report('two', 'failed')
        outside = self.root / 'outside-report.json'
        payload = json.loads(two.read_bytes())
        payload.update(name='OUTSIDE_PRIVATE_LABEL', checks=[{'id': 'tests', 'status': 'passed'}])
        outside.write_text(json.dumps(payload))
        read = local.read_object
        swapped = []
        def swap(path, *args, **kwargs):
            value = read(path, *args, **kwargs)
            if str(path) == str(two) and kwargs.get('no_links') and not swapped:
                two.unlink()
                try:
                    two.symlink_to(outside)
                except OSError as exc:
                    self.skipTest('symlink creation unavailable: ' + str(exc))
                swapped.append(True)
            return value
        with patch('honey.local.read_object', side_effect=swap):
            dispatch.handle('codex', {'hook_event_name': 'Stop', 'session_id': 'source',
                                      'cwd': str(self.project), 'last_assistant_message': 'Review pending.'})
        comparison, = self.state()['automation']['comparisons']
        self.assertEqual(comparison['winner'], 'one')
        self.assertNotIn('OUTSIDE_PRIVATE_LABEL', str(comparison))

    def test_malformed_cached_comparisons_do_not_break_the_prompt_hook(self):
        self.event('SessionStart', source='startup')
        file = self.home / 'state/sessions/codex-source.json'
        for value in (None, 42, [{}]):
            state = self.state()
            state['automation']['comparisons'] = value
            file.write_text(json.dumps(state))
            context = self.event('UserPromptSubmit', prompt='Fix the parser.')
            self.assertIn('parser', context)
            self.assertTrue(self.state()['automation']['errors'])

    def test_destination_stop_adopts_the_scope_without_leaving_duplicate_recovery_candidates(self):
        self.save_task(request='Fix the original parser.')
        self.event('SessionStart', sid='destination', source='startup')
        self.event('UserPromptSubmit', sid='destination', prompt='Resume')
        self.event('Stop', sid='destination', last_assistant_message='Still unfinished.')
        file, = (self.home / 'state/workflows').rglob('recovery.json')
        self.assertEqual([row['session_id'] for row in json.loads(file.read_bytes())['scopes']], ['destination'])
        self.event('SessionStart', sid='third', source='startup')
        self.event('UserPromptSubmit', sid='third', prompt='Continue')
        self.assertEqual(self.state('third')['task']['request'], 'Fix the original parser.')

    def test_parallel_resume_claims_have_a_single_owner_until_the_next_boundary(self):
        self.save_task(request='Fix the original parser.')
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(lambda sid: self.event('UserPromptSubmit', sid=sid, prompt='Continue'), ('left', 'right')))
        winners = [sid for sid in ('left', 'right') if self.state(sid)['task']['request'] == 'Fix the original parser.']
        self.assertEqual(len(winners), 1)
        self.assertNotIn('Saved unfinished task', self.event('SessionStart', sid='observer'))
        self.event('Stop', sid=winners[0], last_assistant_message='Still working.')
        self.assertIn('Saved unfinished task', self.event('SessionStart', sid='next'))
        self.event('UserPromptSubmit', sid='next', prompt='Resume')
        self.assertEqual(self.state('next')['task']['request'], 'Fix the original parser.')

    def test_startup_hint_and_claim_select_the_same_single_eligible_source(self):
        self.save_task(sid='active', request='Fix the active parser.')
        self.event('UserPromptSubmit', sid='active', prompt='Continue')
        self.save_task(sid='idle', request='Fix the idle parser.')
        hint = self.event('SessionStart', sid='destination')
        self.assertIn('Fix the idle parser.', hint)
        self.event('UserPromptSubmit', sid='destination', prompt='Continue')
        self.assertEqual(self.state('destination')['task']['request'], 'Fix the idle parser.')

    def test_expiry_reclaims_abandoned_work_and_fences_older_results(self):
        from honey import dispatch
        self.save_task(request='Fix the original parser. Preserve the API.')
        self.event('UserPromptSubmit', sid='stalled', prompt='Continue')
        self.event('Stop', sid='source', last_assistant_message='An older stop arrived.')
        self.assertIn('_save', self.state('source')['automation']['errors'])
        payload = dict(hook_event_name='UserPromptSubmit', cwd=str(self.project), session_id='replacement',
                       prompt='Continue')
        with patch('honey.automatic.time.time', return_value=time.time() + 3600):
            dispatch.handle('codex', payload)
        self.assertEqual(self.state('replacement')['task']['constraints'], ['Preserve the API.'])
        self.event('Stop', sid='replacement', last_assistant_message='Still working.')
        file, = (self.home / 'state/workflows').rglob('recovery.json')
        before = file.read_bytes()
        self.event('PostToolUse', sid='stalled', tool_name='Bash', tool_input={'command': 'pytest'},
                   tool_response={'exit_code': 0}, tool_use_id='late')
        result = json.loads(self.cli('task', 'status', '--session', 'stalled'))
        self.assertIn('recovery-ownership-lost', result['missing_checks'])
        self.assertFalse(result['task']['evidence'])
        self.cli('task', 'verify', '--session', 'stalled', '--check', 'verification', '--tool-call', 'late', code=2)
        self.event('Stop', sid='stalled', last_assistant_message='Done.')
        self.assertIn('_save', self.state('stalled')['automation']['errors'])
        self.assertIn('recovery-ownership-lost', json.loads(self.cli('task', 'status', '--session', 'stalled'))['missing_checks'])
        self.assertEqual(file.read_bytes(), before)

    def test_destination_heartbeat_keeps_a_claim_alive_even_after_the_initial_window(self):
        from honey import dispatch
        self.save_task()
        self.event('UserPromptSubmit', sid='owner', prompt='Continue')
        with patch('honey.automatic.time.time', return_value=time.time() + 3600):
            dispatch.handle('codex', dict(hook_event_name='PostToolUse', session_id='owner', cwd=str(self.project),
                                          tool_name='Read', tool_input={'file_path': 'source.py'}))
            dispatch.handle('codex', dict(hook_event_name='UserPromptSubmit', session_id='other', cwd=str(self.project),
                                          prompt='Continue'))
        self.assertEqual(self.state('other')['task']['request'], 'Continue')

    def test_expired_owner_keeps_new_targets_and_constraints_without_carrying_proof(self):
        from honey import dispatch
        self.save_task()
        self.event('UserPromptSubmit', sid='owner', prompt='Continue')
        self.event('PostToolUse', sid='owner', tool_name='Edit', tool_input={'file_path': 'added.py'})
        self.event('UserPromptSubmit', sid='owner', prompt='Also keep working. Preserve the public API.')
        self.assertEqual(self.state('owner')['task']['request'], 'Fix the parser.')
        with patch('honey.automatic.time.time', return_value=time.time() + 3600):
            dispatch.handle('codex', dict(hook_event_name='UserPromptSubmit', session_id='other',
                                          cwd=str(self.project), prompt='Continue'))
        state = self.state('other')
        self.assertEqual(state['task']['request'], 'Fix the parser.')
        self.assertEqual(state['task']['constraints'], ['Preserve the public API.'])
        self.assertEqual(state['task']['targets'], [os.path.normcase(self.project.resolve() / 'added.py')])
        self.assertEqual(state['task']['evidence'], {})
        self.assertEqual(state['automation']['generation'], 2)

    def test_crash_between_claim_and_session_persistence_is_recoverable(self):
        from honey import automatic, dispatch
        self.save_task()
        self.event('SessionStart', sid='crash')
        ctx = dispatch.Ctx('codex', dict(hook_event_name='UserPromptSubmit', session_id='crash', cwd=str(self.project)))
        automatic._recover(ctx, 'Continue')
        self.assertEqual(ctx.state['task']['request'], 'Fix the parser.')
        self.assertNotIn('Saved unfinished task', self.event('SessionStart', sid='other'))
        with patch('honey.automatic.time.time', return_value=time.time() + 3600):
            dispatch.handle('codex', dict(hook_event_name='UserPromptSubmit', session_id='other',
                                          cwd=str(self.project), prompt='Resume'))
        self.assertEqual(self.state('other')['task']['request'], 'Fix the parser.')

    def test_newer_active_source_scope_is_not_resumed_from_an_older_stop(self):
        self.save_task(request='Fix the original parser.')
        self.event('UserPromptSubmit', prompt='Continue')
        self.event('SessionStart', sid='destination', source='startup')
        self.event('UserPromptSubmit', sid='destination', prompt='Continue')
        self.assertEqual(self.state('destination')['task']['request'], 'Continue')
        self.event('SessionEnd')
        self.event('SessionStart', sid='third', source='startup')
        self.event('UserPromptSubmit', sid='third', prompt='Continue')
        self.assertEqual(self.state('third')['task']['request'], 'Fix the original parser.')


if __name__ == '__main__':
    unittest.main()
