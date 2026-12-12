"""Shell outcomes as the hosts actually report them: Claude splits success and failure across two
events; Codex sends output text only and records the exit code in its session transcript."""
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from helpers import hook, TempHome
from honey.tool_events import normalize

CLAUDE_OK = {'stdout': 'ok', 'stderr': '', 'interrupted': False, 'isImage': False, 'noOutputExpected': False}


class ClaudeEnvelopes(unittest.TestCase):
    def post(self, response, event='PostToolUse'):
        return normalize({'hook_event_name': event, 'tool_name': 'Bash', 'tool_input': {'command': 'pytest'},
                          'tool_use_id': 'toolu_1', 'tool_response': response})

    def test_completed_post_tool_use_means_exit_zero(self):
        item = self.post(CLAUDE_OK)
        self.assertEqual((item['exit_code'], item['completed'], item['failed']), (0, True, False))

    def test_background_and_interrupted_commands_are_not_successes(self):
        bg = self.post(dict(CLAUDE_OK, backgroundTaskId='b1'))
        self.assertEqual((bg['exit_code'], bg['completed']), (None, False))
        stopped = self.post(dict(CLAUDE_OK, interrupted=True))
        self.assertTrue(stopped['failed'])
        self.assertIsNone(stopped['exit_code'])

    def test_shape_only_applies_to_post_tool_use(self):
        self.assertIsNone(self.post(CLAUDE_OK, event='PreToolUse')['exit_code'])

    def test_failure_event_stays_failed(self):
        item = normalize({'hook_event_name': 'PostToolUseFailure', 'tool_name': 'Bash', 'tool_input': {'command': 'pytest'},
                          'tool_use_id': 'toolu_2', 'error': 'Exit code 3\nboom'})
        self.assertTrue(item['failed'])


class CodexTranscript(unittest.TestCase):
    def setUp(self):
        self.tmp = TempHome()
        self.addCleanup(self.tmp.cleanup)
        self.env = patch.dict(os.environ, HONEY_HOME=self.tmp.name, HONEY_NO_AUTOUPDATE='1')
        self.env.start()
        self.addCleanup(self.env.stop)
        self.rollout = Path(self.tmp.name, 'rollout.jsonl')
        self.rollout.write_text(json.dumps({'type': 'session_meta', 'payload': {}}) + '\n', encoding='utf-8')
        self.base = {'session_id': 'cx', 'cwd': self.tmp.name, 'transcript_path': str(self.rollout)}

    def event(self, name, **fields):
        return hook('codex', dict(self.base, hook_event_name=name, **fields))

    def finish(self, call, code, status='completed'):
        item = {'type': 'CommandExecution', 'id': call, 'command': ['/bin/zsh', '-lc', 'x'], 'status': status}
        if code is not None:
            item['exit_code'] = code
        with self.rollout.open('a', encoding='utf-8') as f:
            f.write(json.dumps({'type': 'event_msg', 'payload': {'type': 'item_completed', 'item': item}}) + '\n')

    def run_check(self, call, cmd='python -m unittest'):
        self.event('PreToolUse', tool_name='Bash', tool_input={'command': cmd}, tool_use_id=call)
        self.event('PostToolUse', tool_name='Bash', tool_input={'command': cmd}, tool_use_id=call,
                   tool_response='Ran 3 tests\nOK')

    def state(self):
        return json.loads(Path(self.tmp.name, 'state/sessions/codex-cx.json').read_text(encoding='utf-8'))

    def rows(self):
        return [json.loads(line) for p in Path(self.tmp.name, 'events').glob('*/codex-cx.jsonl')
                for line in p.read_text(encoding='utf-8').splitlines()]

    def gap(self, message):
        self.assertEqual(self.event('Stop', last_assistant_message=message), {})
        rows = self.rows()
        stop = max(i for i, r in enumerate(rows) if r['e'] == 'stop')
        return next((r['reason'] for r in rows[stop + 1:] if r['e'] == 'receipt_gap'), None)

    def begin_code(self):
        self.event('UserPromptSubmit', prompt='Fix the date parser')
        self.event('PostToolUse', tool_name='apply_patch', tool_input={'patch': '*** Begin Patch\n*** Update File: app.py\n@@\n-old\n+new\n*** End Patch'},
                   tool_response={'exit_code': 0}, tool_use_id='edit-1')

    def test_exit_code_already_in_transcript_counts_as_evidence(self):
        self.begin_code()
        self.finish('exec-1', 0)
        self.run_check('exec-1')
        self.assertIsNone(self.gap('Fixed. Checks run: unittest pass.'))
        tool = [r for r in self.rows() if r['e'] == 'tool' and r.get('cmd') == 'python -m unittest']
        self.assertEqual(tool[-1]['metrics'].get('completed_calls'), 1)

    def test_late_transcript_write_is_settled_at_stop(self):
        self.begin_code()
        self.run_check('exec-2')
        self.assertTrue(self.state().get('pending_exec'))
        self.finish('exec-2', 0)
        self.assertIsNone(self.gap('Fixed. Checks run: unittest pass.'))
        self.assertFalse(self.state().get('pending_exec'))

    def test_failed_exit_in_transcript_is_a_failure(self):
        self.begin_code()
        self.finish('exec-3', 1)
        self.run_check('exec-3')
        self.assertIsNotNone(self.gap('Fixed. Checks run: unittest pass.'))

    def test_missing_transcript_entry_stays_unknown(self):
        self.begin_code()
        self.run_check('exec-4')
        self.assertIsNotNone(self.gap('Fixed. Checks run: unittest pass.'))

    def test_later_events_keep_their_order_behind_a_held_command(self):
        self.begin_code()
        self.run_check('exec-5')
        # An edit after the check arrives before the check's transcript entry: the check must not prove it.
        self.event('PostToolUse', tool_name='apply_patch', tool_input={'patch': '*** Begin Patch\n*** Update File: app.py\n@@\n-new\n+newer\n*** End Patch'},
                   tool_response={'exit_code': 0}, tool_use_id='edit-2')
        self.finish('exec-5', 0)
        self.assertIsNotNone(self.gap('Fixed. Checks run: unittest pass.'))

    def test_delayed_post_without_start_cannot_supersede_a_newer_failure(self):
        self.begin_code()
        shell = dict(tool_name='Bash', tool_input={'command': 'python -m unittest'})
        self.event('PostToolUse', tool_use_id='early', tool_response='OK', **shell)
        self.event('PreToolUse', tool_use_id='new', **shell)
        self.event('PostToolUseFailure', tool_use_id='new', error='failed', **shell)
        self.finish('early', 0)
        self.assertIsNotNone(self.gap('Fixed. Checks run: unittest pass.'))
        self.assertFalse(self.state()['task']['evidence'])

    def test_post_only_rerun_revokes_proof_while_the_transcript_is_pending(self):
        self.begin_code()
        shell = dict(tool_name='Bash', tool_input={'command': 'python -m unittest'})
        self.event('PostToolUse', tool_use_id='early', tool_response={'exit_code': 0}, **shell)
        self.assertTrue(self.state()['task']['evidence'])
        self.event('PostToolUse', tool_use_id='new', tool_response='unconfirmed', **shell)
        self.assertFalse(self.state()['task']['evidence'])

    def test_edit_is_seen_even_when_an_unrelated_transcript_result_is_delayed(self):
        self.begin_code()
        shell = dict(tool_name='Bash', tool_input={'command': 'python -m unittest'})
        self.event('PostToolUse', tool_use_id='early', tool_response={'exit_code': 0}, **shell)
        self.run_check('read', cmd='cat app.py')
        self.event('PostToolUse', tool_name='Edit', tool_input={'file_path': 'app.py'}, tool_use_id='edit-2')
        self.assertFalse(self.state()['task']['evidence'])
        self.run_check('new')
        self.finish('new', 0)
        self.finish('read', 0)
        self.assertIsNone(self.gap('Fixed. Checks run: unittest pass.'))

    def test_skill_read_through_shell_is_counted(self):
        self.event('UserPromptSubmit', prompt='verify the parser')
        self.finish('exec-6', 0)
        self.run_check('exec-6', cmd='cat /x/plugins/cache/honey-stack/honey/1.5.2/skills/verify/SKILL.md')
        self.event('Stop', last_assistant_message='Read it.')
        self.assertIn('verify', [r.get('name') for r in self.rows() if r['e'] == 'skill'])


if __name__ == '__main__':
    unittest.main()
