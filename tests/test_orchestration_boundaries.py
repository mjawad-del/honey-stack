"""Integrated boundaries between hooks, task verification, learning and delivery."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from helpers import REPO, ctx_text
from honey import automatic, dispatch, experiment, paths, tasks
from honey.rsi import coach, curate, digest, instructions, observe, reflect, store


class Boundaries(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.project = self.root / 'alpha'
        self.project.mkdir()
        self.addCleanup(patch.stopall)
        patch.dict(os.environ, HONEY_HOME=str(self.root/'honey'), CODEX_HOME=str(self.root/'codex'),
                   CLAUDE_CONFIG_DIR=str(self.root/'claude'), HONEY_NO_AUTOUPDATE='1').start()
        patch.object(observe, 'spawn').start()

    def event(self, hook, sid='initial', **options):
        payload = dict(session_id=sid, hook_event_name=hook, cwd=str(self.project))
        return ctx_text(dispatch.handle('claude', dict(payload, **options)))

    def state(self, sid='initial'):
        return store.read_json(paths.path('state','sessions','claude-' + sid + '.json'))

    def test_holdout_withholds_automatic_guards_and_skill_notes(self):
        for switch in ('holdout', 'rsi_off'):
            self.event('UserPromptSubmit', switch, prompt='Fix the exporter.')
            store.write_json(paths.path('state', 'sessions', 'claude-' + switch + '.json'),
                             dict(self.state(switch), **{switch: True}))
            with patch('honey.rsi.guards.check') as learned, patch.object(curate, 'skill_notes') as notes:
                self.event('PreToolUse', switch, tool_name='Bash', tool_input={'command': 'git status'})
                self.event('PostToolUse', switch, tool_name='Skill', tool_use_id='sk',
                           tool_input={'skill': 'honey:debug'}, tool_response='ok')
                learned.assert_not_called()
                notes.assert_not_called()

    def test_first_turn_and_task_switch_tools_have_their_prompt(self):
        for i in range(3):
            for j, prompt in enumerate(['Open a PR against staging.', 'Fix the exporter.', 'Open a PR against main.']):
                sid = str(i)
                self.event('UserPromptSubmit', sid, prompt=prompt)
                self.event('PostToolUse', sid, tool_name='Skill', tool_use_id=f's{j}',
                           tool_input={'skill': 'honey:debug' if j == 1 else 'honey:ship'}, tool_response='ok')
                self.event('PostToolUse', sid, tool_name='Bash', tool_use_id=f'b{j}',
                           tool_input={'command':'git status'}, tool_response={'exit_code':0})
        result = coach.analyze()
        self.assertEqual(result['missed_skills'], [])
        self.assertEqual(result['delusional']['delusional_off']['tool_calls'], 18)

    def test_compaction_drops_withdrawn_and_out_of_project_briefs(self):
        key = 'project:' + paths.project_slug(str(self.project))
        rule = curate.new_bullet('formatting output', 'Keep alpha private', key, 'preference', 'observed', 3, [], 'active')
        curate.save([rule])
        self.assertIn('Keep alpha private', self.event('SessionStart',source='startup'))
        beta = self.root/'beta'
        beta.mkdir()
        self.assertNotIn('Keep alpha private', self.event('SessionStart',source='resume',cwd=str(beta)))
        self.assertEqual(self.state()['project'], paths.project_slug(str(beta)))
        self.assertTrue(digest.build('claude-initial')[2]['project_conflict'])
        self.assertIn('Keep alpha private', self.event('SessionStart',sid='single',source='startup'))
        curate.forget(rule['id'])
        self.assertNotIn('Keep alpha private', self.event('SessionStart',sid='single',source='compact'))

    def test_audit_cannot_attach_a_new_revision_to_previous_wording(self):
        rule = curate.new_bullet('running tests', 'Use yarn', 'global', 'preference', 'observed', 3, [], 'active')
        source = instructions.target('claude')
        store.write_text(source, instructions.add_to_block('', '- Use npm'))
        def propose(package):
            rule['then'] = 'Use ' + package
            curate.save([rule])
            item = dict(file='claude', action='edit', line='- Use npm', replacement='- Use ' + package,
                        reason='Changed preference', bullet_ids=[rule['id']])
            with patch.object(reflect, 'reflect_call', return_value=({'items':[item]},0,'fake')):
                return instructions.llm_audit()[0]
        old = propose('yarn')
        new = propose('pnpm')
        self.assertEqual(new['edit']['replacement'], '- Use pnpm')
        self.assertNotEqual(old['id'],new['id'])
        with self.assertRaises(ValueError):
            instructions.apply(old)
        instructions.apply(new)
        self.assertIn('- Use pnpm',Path(source).read_text())

    def test_rotation_does_not_revoke_a_task_that_never_changed_hands(self):
        for i in range(automatic.MAX_SCOPES + 1):
            self.event('UserPromptSubmit',str(i),prompt='Fix code ' + str(i))
            self.event('Stop',str(i),last_assistant_message='In progress.')
        self.assertFalse(tasks.ownership_lost(self.state('0')))
        self.event('Stop','0',last_assistant_message='Still in progress.')
        self.assertNotIn('_save',self.state('0')['automation']['errors'])

    def test_prior_manual_refusal_and_unversioned_audit_are_not_auto_authority(self):
        from honey.rsi import autonomy, review
        rule = curate.new_bullet('running tests', 'Use yarn', 'global','preference','observed',3,[],'active')
        curate.save([rule])
        source = instructions.target('claude')
        store.write_text(source, instructions.add_to_block('', '- Use npm'))
        item = dict(file='claude', action='edit', line='- Use npm', replacement='- Use yarn',
                    reason='Preference', bullet_ids=[rule['id']])
        old = review.add(1, 'instr_edit', 'edit', '', '', [], 'audit:claude:- Use npm')
        review.decide(old['id'], 'never')
        with patch.object(reflect, 'reflect_call', return_value=({'items':[item]},0,'fake')):
            instructions.llm_audit()
        self.assertFalse(review.pending())
        with self.assertRaises(ValueError):
            autonomy.validate_sources(dict(old, edit=item, bullet_ids=[rule['id']]))

    def test_displaced_transfer_stays_fenced_after_rotation(self):
        self.event('UserPromptSubmit',prompt='Fix code')
        self.event('Stop',last_assistant_message='In progress.')
        self.event('UserPromptSubmit','new',prompt='Continue')
        self.event('Stop','new',last_assistant_message='In progress.')
        for i in range(automatic.MAX_SCOPES + 2):
            self.event('UserPromptSubmit',str(i),prompt='Fix code ' + str(i))
            self.event('Stop',str(i),last_assistant_message='In progress.')
        self.assertTrue(tasks.ownership_lost(self.state()))
        self.assertFalse(tasks.ownership_lost(self.state('new')))
        self.event('Stop',last_assistant_message='Late source event.')
        self.assertIn('_save',self.state()['automation']['errors'])

    def test_paired_reports_cannot_be_automatically_ranked_by_the_old_comparator(self):
        folder = self.project/'reports'
        folder.mkdir()
        files = []
        for host, arm in (('codex', 'control'),('claude','treatment')):
            path = folder/(host+'.json')
            path.write_text(json.dumps(dict(schema_version=1, host=host, arm=arm, intervention='rsi', pair_id='p',
                                            name=host, model='x',task='work',baseline='main',delusional=False,
                                            elapsed_seconds=1,checks=[dict(id='tests',status='failed' if host=='codex' else 'passed')])))
            files.append(str(path))
        self.event('UserPromptSubmit',prompt='Fix code')
        self.event('Stop',last_assistant_message='Working.')
        self.assertFalse(self.state()['automation']['comparisons'])
        with self.assertRaises(ValueError):
            experiment.compare(files)

    def test_an_earlier_start_cannot_contaminate_the_holdout(self):
        from honey.rsi import text
        rule = curate.new_bullet('running tests','Preserve output','global','preference','observed',2,[],'active')
        curate.save([rule])
        rows = [dict(e='start',proj='alpha'), dict(e='inject',ids=[rule['id']]),
                dict(e='prompt',origin='user',sig=[], t=1), dict(e='start',proj='alpha',holdout=True),
                dict(e='prompt',origin='user',sig=['correction'],t=2)]
        curate.observe_only('claude-example', [dict(r,ts=text.now()) for r in rows])
        stats = next(iter(store.read_json(paths.path('profile.json'))['weekly'].values()))
        self.assertEqual(stats['exposed_turns'],1)
        self.assertEqual(stats.get('holdout_turns'),1)


if __name__ == '__main__':
    unittest.main()
