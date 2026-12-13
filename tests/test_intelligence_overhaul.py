"""Regression and feature tests for signal filtering, smart Delusional/scope, check recognition, and RSI fixes."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import unittest
from unittest.mock import patch

from helpers import REPO, TempHome, ctx_text, hook
from honey import intent, modes, paths, tasks, tool_events
from honey.rsi import behavioral, coach, curate, digest, guards, publish, review, signals, store, text


class IntelligenceOverhaul(unittest.TestCase):
    def setUp(self):
        self.tmp = TempHome()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / 'honey'
        self.project = self.root / 'project'
        self.project.mkdir()
        self.fake = self.root / 'fake.json'
        self.fake.write_text(json.dumps({
            'candidates': [], 'bullet_labels': [], 'skill_feedback': [],
            'toolkit_misfires': [], 'progress': [], 'project_facts_dropped': 0, 'none_reason': 'test',
        }), encoding='utf-8')
        env = patch.dict(os.environ, HONEY_HOME=str(self.home), HONEY_FAKE_LLM=str(self.fake),
                         HONEY_NO_AUTOUPDATE='1', CLAUDE_CONFIG_DIR=str(self.root / 'claude'),
                         CODEX_HOME=str(self.root / 'codex'))
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop('RSI_CHILD', None)
        os.environ.pop('HONEY_DISABLE', None)

    def event(self, name, *, sid='s1', agent='codex', cwd=None, **fields):
        return hook(agent, dict(session_id=sid, cwd=str(cwd or self.project), hook_event_name=name, **fields))

    def events_for(self, key):
        return [json.loads(line) for fp in (self.home / 'events').glob(f'*/{key}.jsonl')
                for line in fp.read_text(encoding='utf-8').splitlines() if line.strip()]

    def cli(self, *args, code=0):
        r = subprocess.run([sys.executable, str(Path(REPO, 'bin/honey')), *args], cwd=self.project,
                           env=dict(os.environ), text=True, capture_output=True, encoding='utf-8', timeout=20)
        self.assertEqual(r.returncode, code, r.stderr)
        return r.stdout

    def test_background_predictor_and_delegated_prompts_are_filtered(self):
        for p in (
            'Predict the next message the user will send in this conversation. Reply with only that message.',
            'Delegated task node:delegated-task:command%3Amcp%3A123 (LQA e2e)',
            'Task id "abc/task-1" finished with result: ok',
        ):
            self.assertEqual(signals.origin(p), 'system', p)
        self.assertEqual(text.strip_attachments('[User attached one or more files without additional text. Respond using the conversation context and the attached files.]'), '')
        # Background predictor session creates no prompt/interrupt events and never injects Delusional text.
        self.home.mkdir(parents=True, exist_ok=True)
        (self.home / 'config.json').write_text(json.dumps({'delusional': True}), encoding='utf-8')
        self.event('SessionStart', sid='bg', source='startup')
        res = self.event('UserPromptSubmit', sid='bg',
                         prompt='Predict the next message the user will send in this conversation. Reply with only that message.')
        self.assertEqual(res, {})
        self.assertEqual(self.event('Interrupt', sid='bg'), {})
        rows = self.events_for('codex-bg')
        self.assertFalse(any(r['e'] in ('prompt', 'interrupt') for r in rows), rows)
        curate.observe_only('codex-bg', rows)
        prof = store.read_json(paths.path('profile.json'), {})
        self.assertEqual(sum(w.get('sessions', 0) for w in prof.get('weekly', {}).values()), 0)

    def test_standard_read_plan_and_mcp_tools_report_completion_honestly(self):
        for name, ti, kind in (('Grep', {'pattern': 'foo'}, 'read'),
                               ('Glob', {'pattern': '*.py'}, 'read'),
                               ('WebFetch', {'url': 'https://example.com'}, 'read'),
                               ('update_plan', {'plan': []}, 'other'),
                               ('TodoWrite', {'todos': []}, 'other')):
            item = tool_events.normalize({'hook_event_name': 'PostToolUse', 'tool_name': name,
                                          'tool_input': ti, 'tool_response': 'ok'})
            self.assertEqual((item['kind'], item['supported'], item['completed']), (kind, True, True), name)
        mcp = tool_events.normalize({'hook_event_name': 'PostToolUse', 'tool_name': 'mcp__t3_code__preview_snapshot',
                                     'tool_input': {}, 'tool_response': {'ok': True}})
        self.assertEqual((mcp['supported'], mcp['completed']), (False, True))

    def test_read_pipelines_and_modern_checks_preserve_and_prove_evidence(self):
        for cmd in ('rg foo backend | head -20', 'git status && git diff --stat', "sed -n '1,40p' app.py",
                    'find backend -name "*.py"', 'gh pr view 12', 'ls backend; cat README.md', 'which pytest'):
            self.assertEqual(tasks.command_kind(cmd), 'read', cmd)
        for cmd in ('cd backend && pytest tests/test_a.py', 'python3 manage.py test', 'uv run pytest',
                    'npx vitest run', 'npm run build', 'ruff check . && pytest', 'pytest 2>&1', 'CI=1 pytest'):
            self.assertEqual(tasks.command_kind(cmd), 'check', cmd)
        for unsafe in ('cd ../other && pytest', 'cd /tmp && pytest', 'pytest | head -20', 'pytest; echo ok',
                       'pytest || true', "sed -i 's/a/b/' app.py", 'find . -delete', 'git diff > out.txt'):
            self.assertNotIn(tasks.command_kind(unsafe), ('read', 'check'), unsafe)
        # Real workflow: edit -> monorepo check -> read pipeline -> Stop has NO false receipt_gap.
        self.event('UserPromptSubmit', prompt='Fix backend parser')
        self.event('PostToolUse', tool_name='Edit', tool_input={'file_path': str(self.project / 'a.py'), 'new_string': 'x'},
                   tool_response={}, tool_use_id='e1')
        self.event('PostToolUse', tool_name='Bash', tool_input={'command': 'cd backend && pytest tests/a.py'},
                   tool_response={'exit_code': 0}, tool_use_id='c1')
        self.event('PostToolUse', tool_name='Bash', tool_input={'command': 'git status && git diff --stat'},
                   tool_response={'exit_code': 0}, tool_use_id='r1')
        self.event('Stop', last_assistant_message='Fixed.\nVerdict: VERIFIED\nChecks run: pytest pass.')
        rows = self.events_for('codex-s1')
        self.assertFalse(any(r['e'] == 'receipt_gap' for r in rows), rows)

    def test_delusional_auto_compact_followups_and_tight_scope_override(self):
        self.event('SessionStart', source='startup')
        self.assertIn('auto', ctx_text(self.event('UserPromptSubmit', prompt='honey delusional auto')).lower())
        # Routine / tight-scope prompt stays quiet in auto mode and gets tight-scope guardrail.
        tight = ctx_text(self.event('UserPromptSubmit', prompt='Fix this bug precisely according to the ticket.'))
        self.assertIn('tight scope', tight.lower())
        self.assertNotIn('Delusional mode', tight)
        # Ambitious / architecture prompt activates auto Delusional for one turn only.
        leap = ctx_text(self.event('UserPromptSubmit', prompt='Redesign the caching architecture for 10x better performance.'))
        self.assertIn('Delusional mode (auto)', leap)
        self.assertIn('Think outside the box', leap)
        self.event('Stop', last_assistant_message='Done.')
        after = ctx_text(self.event('UserPromptSubmit', prompt='Push the branch.'))
        self.assertNotIn('Think outside the box', after)
        # Persistent Delusional on: activation gets full text, follow-up gets compact reminder, tight scope pauses 10x.
        act = ctx_text(self.event('UserPromptSubmit', prompt='honey delusional on'))
        self.assertIn('Think outside the box', act)
        follow = ctx_text(self.event('UserPromptSubmit', prompt='Update the README line.'))
        self.assertIn('Delusional mode is on', follow)
        self.assertNotIn('Think outside the box', follow)
        scoped = ctx_text(self.event('UserPromptSubmit', prompt='Fix only this bug strictly in scope of the ticket.'))
        self.assertIn('hold back 10x', scoped)
        # CLI --default support for auto keeps boolean delusional=False.
        out = json.loads(self.cli('delusional', 'auto', '--default', '--session', 'cli1', '--json'))
        self.assertFalse(out['delusional'])
        self.assertTrue(out['delusional_auto'])
        self.assertTrue(out['default_delusional_auto'])

    def test_session_start_hints_recoverable_task_and_evidence_gap_follows_up(self):
        self.event('SessionStart', sid='src', source='startup')
        self.event('UserPromptSubmit', sid='src', prompt='Fix the invoice parser. Preserve the public API.')
        self.event('PostToolUse', sid='src', tool_name='Edit',
                   tool_input={'file_path': str(self.project / 'a.py'), 'new_string': 'x'}, tool_response={}, tool_use_id='e1')
        self.event('Stop', sid='src', last_assistant_message='Done, fixed it.')
        # Fresh session in same workspace gets a proactive recovery hint at SessionStart.
        boot = ctx_text(self.event('SessionStart', sid='dst', source='startup'))
        self.assertIn('Saved unfinished task:', boot)
        self.assertIn('invoice parser', boot)
        # Next turn in source session asking if tested triggers smart verification follow-up.
        followup = ctx_text(self.event('UserPromptSubmit', sid='src', prompt='Are you sure that is tested?'))
        self.assertIn('honey verify:', followup)

    def test_behavioral_eval_suite_dir_has_no_leading_dot(self):
        evidence = behavioral.snapshot(REPO)
        wt = self.root / 'wt'
        wt.mkdir()
        suite, _, _ = behavioral.prepare(REPO, str(wt), 'debug', evidence)
        self.assertRegex(suite, r'^[A-Za-z0-9][A-Za-z0-9._@+-]*$')
        self.assertFalse(suite.startswith('.'))

    def test_stemmed_rule_matching_reinforcement_and_injected_tracking(self):
        b = curate.new_bullet(
            'the user asks whether the requested changes are implemented or whether a PR is open',
            'list each changed file and state the PR status with link', 'global', 'preference', 'observed', 2, [], 'active')
        b.update(violations=4, relevant=4, helpful=0)
        curate.save([b])
        boot = ctx_text(self.event('SessionStart', agent='claude', source='startup'))
        self.assertIn(b['id'], boot)
        # Turn 1 skips brief_id; Turn 2 re-surfaces high-violation rule when prompt matches with stemmed tokens.
        t1 = ctx_text(self.event('UserPromptSubmit', agent='claude', prompt='Let us check the repo'))
        self.assertNotIn('High-priority learned rules', t1)
        t2 = ctx_text(self.event('UserPromptSubmit', agent='claude', prompt='Have you implemented the changes and is the PR open?'))
        self.assertIn('High-priority learned rules', t2)
        self.assertIn(b['id'], t2)
        # Cooldown suppresses immediate repeat on turn 3.
        t3 = ctx_text(self.event('UserPromptSubmit', agent='claude', prompt='Wait, is the PR open and implemented?'))
        self.assertNotIn(b['id'], t3)
        # observe_only increments injected count on the ledger bullet.
        rows = self.events_for('claude-s1')
        curate.observe_only('claude-s1', rows)
        reloaded = curate.get(b['id'])
        self.assertEqual(reloaded['injected'], 1)

    def test_guards_cache_non_enforceable_rules_and_advisory_receipt_misfires_are_dropped(self):
        b = curate.new_bullet('status question', 'list files clearly', 'global', 'preference', 'observed', 2, [{'sid': 'claude-g1'}], 'active')
        b.update(violations=3, sessions=['claude-g1'])
        curate.save([b])
        self.event('PostToolUse', agent='claude', sid='g1', tool_name='Bash', tool_input={'command': 'git status'}, tool_response={'exit_code': 0})
        event = next(r for r in self.events_for('claude-g1') if r.get('cmd') == 'git status')
        rows = [dict(e='inject', ids=[b['id']]), event, dict(e='prompt', origin='user', q='List the files')]
        _, ids, meta = digest.build('claude-g1', rows)
        curate.apply_reflection({'bullet_labels': [{'id': b['id'], 'label': 'violated', 'evidence': ['s1', 's2']}]},
                                'claude-g1', ids, meta)
        self.fake.write_text(json.dumps({'enforceable': False, 'regex': '', 'unless_prompt': '', 'message': '', 'action': 'warn'}), encoding='utf-8')
        calls = []
        from honey.rsi import reflect
        orig = reflect.call_llm
        def spy(*args, **kwargs):
            calls.append(1)
            return orig(*args, **kwargs)
        with patch.object(reflect, 'call_llm', side_effect=spy):
            self.assertEqual(guards.propose_all(), [])
            self.assertEqual(guards.propose_all(), [])
        self.assertEqual(len(calls), 1, 'non-enforceable rule must be cached and not re-checked')
        # Advisory receipt complaint is not queued as a blocked toolkit_fix.
        ids_map = {'s1': {'e': 'receipt_gap', 'ts': text.now(), 'reason': 'missing verification'}}
        curate.apply_reflection({'toolkit_misfires': [{
            'component': 'Verification receipt',
            'issue': 'The advisory check detected a completion claim without verification and allowed the turn to stop.',
            'evidence': ['s1'],
        }]}, 'claude-r1', ids_map, {'agent': 'claude', 'project': 'p', 'quarantined': False})
        self.assertEqual(review.pending(), [])

    def test_existing_skill_missed_triggers_and_rsi_analyze_cli(self):
        for sid, prompt in (('claude-a', 'open pr against staging branch as well'),
                            ('codex-b', 'open pr against main branch'),
                            ('codex-c', 'create pr against main branch')):
            store.write_jsonl(paths.path('events', '2026-12', sid + '.jsonl'), [
                {'e': 'start', 'ts': text.now(), 'a': sid.split('-')[0], 'sid': sid, 't': 0},
                {'e': 'prompt', 'origin': 'user', 'q': prompt, 'ts': text.now(), 't': 1, 'sig': []},
            ])
        # Covered by existing `ship` skill -> missed_skill_clusters, NOT skill_new!
        self.assertEqual(coach.request_clusters(), [])
        missed = coach.missed_skill_clusters()
        self.assertTrue(any(m['skill'] == 'ship' and m['n'] == 3 for m in missed), missed)
        # Analyze CLI returns valid JSON and readable Markdown.
        data = json.loads(self.cli('rsi', 'analyze', '--days', '30', '--json'))
        self.assertEqual(data['sessions']['real'], 3)
        self.assertTrue(any(m['skill'] == 'ship' for m in data['missed_skills']))
        md = self.cli('rsi', 'analyze', '--days', '30')
        self.assertIn('Missed Existing Skill Triggers', md)
        self.assertIn('Delusional Mode Impact', md)


if __name__ == '__main__':
    unittest.main()
