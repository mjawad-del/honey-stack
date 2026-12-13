"""Drive the coordinator as independent host processes in disposable repositories."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from helpers import REPO


class Run(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        self.home = self.root / 'home'
        self.env = dict(os.environ, HONEY_HOME=str(self.home), HONEY_NO_AUTOUPDATE='1',
                        PYTHONDONTWRITEBYTECODE='1', GIT_CONFIG_NOSYSTEM='1',
                        GIT_CONFIG_GLOBAL=os.devnull)
        self.git('init', '-q', '-b', 'main')
        self.git('config', 'user.name', 'test')
        self.git('config', 'user.email', 'test@example.invalid')
        (self.repo / 'data').write_text('original\n')
        (self.repo / 'tests').mkdir()
        (self.repo / 'tests/check.py').write_text('from pathlib import Path\n'
            'raise SystemExit(int(Path("data").read_text().strip() == "broken"))\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'initial')

    def git(self, *args):
        return subprocess.check_output(['git', *args], cwd=self.repo, env=self.env, text=True).strip()

    def command(self, *args):
        return [sys.executable, str(Path(REPO, 'bin', 'honey')), 'run', args[0], '--json', *args[1:]]

    def cli(self, *args, code=0):
        r = subprocess.run(self.command(*args), cwd=self.repo, env=self.env, text=True,
                           encoding='utf-8', capture_output=True, timeout=30)
        self.assertEqual(r.returncode, code, (args, r.stdout, r.stderr))
        self.assertNotIn('Traceback', r.stderr)
        if code == 2:
            return r.stderr
        return json.loads(r.stdout)

    def plan(self, steps, **fields):
        path = self.root / 'plan.json'
        path.write_text(json.dumps(dict(goal='Export CSV', steps=steps, **fields)))
        return str(path)

    def test_start_next_and_handoff_across_processes(self):
        self.assertEqual(self.cli('next')['action'], 'inspect')
        self.assertFalse(self.home.exists())
        run = self.cli('start', '--goal', 'Fix CSV export', '--constraint', 'Preserve API',
                       '--check', 'regression', '--base', 'staging')
        self.assertEqual(run['state'], 'active')
        self.assertEqual([s['id'] for s in run['steps']], ['implement', 'integrate', 'deliver'])
        self.assertEqual([s['skill'] for s in run['steps']], ['debug', 'verify', 'ship'])
        self.assertEqual(run['delivery']['base'], 'staging')
        nxt = self.cli('next')
        self.assertEqual((nxt['action'], nxt['step'], nxt['checks']), ('claim', 'implement', ['regression']))
        self.assertEqual(nxt['constraints'], ['Preserve API'])
        self.assertEqual(nxt['run_id'], run['run_id'])
        self.assertEqual(self.cli('handoff')['next'], self.cli('status')['next'])
        self.assertIn('active', self.cli('start', '--goal', 'Replace', code=2))
        self.assertEqual(run, self.cli('status'))

    def test_invalid_graph_is_rejected_before_writing(self):
        for steps in ([], [{'id':'x', 'needs':['missing']}], [{'id':'x'}, {'id':'x'}],
                      [{'id':'x','needs':['b']}, {'id':'b','needs':['x']}],
                      [{'id':'bad', 'checks':[]}], [{'id':'deliver'}], [{'id':'bad', 'writes':['../x']}],
                      [{'id':'bad','writes':['.git/config']}], [{'id':'bad','writes':['/etc']}],
                      [{'id':'bad','command':'rm'}], [{'id':'bad','state':'passed'}]):
            with self.subTest(steps=steps):
                self.cli('start', '--plan', self.plan(steps), code=2)
                self.assertFalse(self.home.exists())


    def claim(self, worker='lead', *args):
        return self.cli('claim', '--worker', worker, *args)

    def test_write_and_read_conflicts_and_dependency_order(self):
        steps = [{'id':'api', 'needs':['data'], 'writes':['api']},
                 {'id':'data', 'writes':['src']}, {'id':'other', 'writes':['src/file.py']},
                 {'id':'web', 'writes':['web']}, {'id':'review', 'inputs':['src/file.py'], 'writes':[]}]
        self.cli('start', '--plan', self.plan(steps), '--workers', '3')
        self.assertIn('prerequisite', self.cli('claim', '--worker', 'a', '--step', 'api', code=2))
        a = self.claim('one', '--step', 'data')
        self.assertEqual((a['step'], a['attempt']), ('data', 1))
        self.assertIn('overlap', self.cli('claim', '--worker','b','--step','other', code=2))
        self.assertIn('overlap', self.cli('claim', '--worker','b','--step','review', code=2))
        self.assertEqual(self.cli('next')['ready'], ['web'])
        self.assertEqual(self.claim('two')['step'], 'web')
        self.assertIn('owner', self.cli('status')['steps'][0])
        self.assertNotIn(a['claim'], json.dumps(self.cli('handoff')))
        self.assertEqual(self.cli('next')['action'], 'verify')
        self.assertEqual(self.cli('renew', '--claim', a['claim'])['owner'], 'one')

    def test_simultaneous_claims_do_not_both_win(self):
        self.cli('start', '--goal', 'Fix CSV')
        calls = [subprocess.Popen(self.command('claim', '--worker', name), env=self.env, cwd=self.repo,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE) for name in ('a', 'b')]
        results = [p.communicate(timeout=10) for p in calls]
        self.assertEqual(sorted(p.returncode for p in calls), [0, 2], results)
        self.assertEqual(self.cli('next')['owner'], json.loads(next(out for out, err in results if out))['owner'])

    def test_pause_resume_failure_and_budget_revoke_old_claims(self):
        self.cli('start', '--goal', 'Fix CSV', '--attempts', '2')
        old = self.claim()['claim']
        self.cli('pause')
        self.assertEqual(self.cli('next')['action'], 'resume')
        self.cli('claim', '--worker', 'one', code=2)
        self.cli('resume')
        new = self.claim('new')
        self.assertNotEqual(old, new['claim'])
        self.cli('renew', '--claim', old, code=2)
        self.cli('fail', '--claim', new['claim'], '--reason', 'needs fixture')
        self.assertEqual(self.cli('next')['action'], 'decision')
        self.assertIn('attempt', self.cli('retry', '--step', 'implement', code=2))
        self.cli('cancel')
        self.assertEqual(self.cli('next')['action'], 'cancelled')
        self.cli('resume', code=2)
        self.cli('start', '--goal', 'Fix the next export')
        self.cli('renew', '--claim', old, code=2)

    def test_expired_owner_is_fenced(self):
        self.cli('start', '--goal', 'Fix CSV', '--lease', '30')
        old = self.claim()['claim']
        file = next(self.home.rglob('run.json'))
        data = json.loads(file.read_text())
        data['steps'][0]['expires'] = 1
        file.write_text(json.dumps(data))
        self.assertEqual(self.cli('next')['action'], 'claim')
        recovered = self.claim('new')
        self.assertEqual(recovered['attempt'], 2)
        self.cli('fail', '--claim', old, '--reason', 'old failure', code=2)
        self.assertEqual(self.cli('next')['owner'], 'new')


    def check(self, claim, name='tests', *cmd, code=0):
        command = cmd or (sys.executable, 'tests/check.py')
        return self.cli('check', '--claim', claim, '--check', name, '--', *command, code=code)

    def test_checks_require_observed_success_and_integration(self):
        self.cli('start', '--goal', 'Fix CSV', '--check', 'regression', '--check', 'api')
        first = self.claim()
        self.cli('finish', code=2)
        self.check(first['claim'], 'bogus', code=2)
        self.check(first['claim'], 'api', 'echo', 'passed', code=2)
        done = self.check(first['claim'], 'regression')
        self.assertEqual(done['next']['checks'], ['api'])
        self.assertEqual(done['steps'][0]['results']['regression']['exit_code'], 0)
        (self.repo / 'data').write_text('broken\n')
        self.check(first['claim'], 'api', code=2)
        self.assertEqual(self.cli('next')['step'], 'implement')
        second = self.claim()
        failed = self.check(second['claim'], 'regression', code=1)
        self.assertEqual(failed['next']['action'], 'retry')
        self.assertEqual(failed['steps'][0]['failure']['exit_code'], 1)
        self.cli('retry', '--step', 'implement')
        (self.repo / 'data').write_bytes(b'fixed\n')
        last = self.claim()
        self.check(last['claim'], 'regression')
        self.check(last['claim'], 'api', 'git', 'diff', '--check')
        self.assertEqual(self.cli('next')['step'], 'integrate')
        self.check(last['claim'], 'api', code=2)
        self.check(self.claim()['claim'], 'integration')
        self.assertEqual(self.cli('next')['action'], 'finish')
        done = self.cli('finish')
        self.assertEqual(done['state'], 'complete')
        self.assertEqual(self.cli('next')['action'], 'complete')

    def test_late_edit_invalidates_dependents_only(self):
        steps = [{'id':'data', 'writes':['data']}, {'id':'api', 'needs':['data'], 'writes':['api']},
                 {'id':'web', 'writes':['web']}]
        self.cli('start', '--plan', self.plan(steps))
        for name in ('data', 'web', 'api'):
            self.check(self.claim('worker', '--step', name)['claim'])
        self.check(self.claim()['claim'], 'integration')
        self.assertEqual(self.cli('next')['action'], 'finish')
        (self.repo / 'data').write_text('late child edit\n')
        view = self.cli('status')
        self.assertEqual({s['id']:s['state'] for s in view['steps']},
                         {'data':'stale', 'api':'stale', 'web':'passed', 'integrate':'stale'})
        self.cli('finish', code=2)
        self.assertEqual(self.cli('next')['ready'], ['data'])

    def test_mutating_check_and_missing_output_cannot_pass(self):
        (self.repo / 'tests/mutate.py').write_text('from pathlib import Path\nPath("data").write_text("changed")\n')
        plan = self.plan([{'id':'fix', 'outputs':['report.txt']}])
        self.cli('start', '--plan', plan)
        result = self.check(self.claim()['claim'], code=1)
        self.assertIn('report.txt', result['steps'][0]['reason'])
        self.cli('retry', '--step', 'fix')
        (self.repo / 'report.txt').write_text('v1')
        claim = self.claim()['claim']
        changed = self.check(claim, 'tests', sys.executable, 'tests/mutate.py', code=1)
        self.assertIn('changed', changed['steps'][0]['reason'])
        self.cli('retry', '--step', 'fix')
        self.check(self.claim()['claim'])
        (self.repo / 'report.txt').unlink()
        self.assertEqual(self.cli('next')['step'], 'fix')


    def test_persisted_results_cannot_skip_checks_or_restore_approvals(self):
        self.cli('start', '--goal', 'Protect state', '--base', 'staging')
        file = next(self.home.rglob('run.json'))
        data = json.loads(file.read_text())
        for field, value in (('state','passed'), ('state','running'), ('approved_actions',['push']),
                             ('results',{'tests': 'ok'}), ('needs',['integrate']), ('checks',[])):
            with self.subTest(field=field):
                fake = json.loads(json.dumps(data))
                fake['steps'][0][field] = value
                file.write_text(json.dumps(fake))
                before = file.read_bytes()
                self.cli('status', code=2)
                self.assertEqual(file.read_bytes(), before)
        data['delivery']['base'] = '--help'
        file.write_text(json.dumps(data))
        self.cli('next', code=2)

    def test_prior_revision_and_unsafe_paths_never_start_workers(self):
        original = self.cli('start', '--goal', 'Preserve outputs', '--target', 'link/file')
        self.cli('claim', '--worker', 'old', '--revision', '120', code=2)
        if os.name != 'nt':
            (self.repo / 'link').symlink_to(self.root, target_is_directory=True)
            self.cli('claim', '--worker', 'new', code=2)
            self.assertEqual(self.cli('status')['revision'], original['revision'])
            journal = next(self.home.rglob('run.json'))
            journal.rename(self.root / 'old.json')
            journal.symlink_to(self.root / 'old.json')
            self.cli('status', code=2)
            self.cli('cancel', code=2)

    def test_unverified_pr_cannot_complete_or_change_remote(self):
        from test_ship import FAKE_GH
        gh = self.root / 'gh.py'
        gh.write_text(FAKE_GH)
        log = self.root / 'pr.log'
        self.env.update(HONEY_GH=json.dumps([sys.executable, str(gh)]), FAKE_GH_LOG=str(log))
        remote = self.root / 'remote.git'
        self.git('init', '--bare', str(remote))
        self.git('-C', str(remote), 'remote', 'add', 'origin', 'https://github.com/o/r.git')
        self.git('remote', 'add', 'origin', str(remote))
        self.git('push', 'origin', 'main:staging')
        self.git('switch', '-qc', 'topic')
        (self.repo / 'data').write_text('repaired')
        self.git('commit', '-qam', 'fix')
        self.cli('start', '--goal', 'Fix CSV', '--base', 'staging')
        self.check(self.claim()['claim'])
        self.check(self.claim()['claim'], 'integration')
        owner = self.claim()['claim']
        self.check(owner, 'pull-request', 'git', 'diff', '--check', code=2)
        self.assertEqual(self.cli('next')['action'], 'reconcile')
        self.env['FAKE_GH_PR'] = 'https://github.com/o/r/pull/4'
        rejected = self.cli('deliver', '--claim', owner, code=1)
        self.assertIn('base', rejected['steps'][-1]['reason'])
        self.assertFalse(self.git('ls-remote', '--heads', 'origin', 'topic'))
        self.env.pop('FAKE_GH_PR')
        self.cli('retry', '--step', 'deliver')
        owner = self.claim()['claim']
        self.env['FAKE_LOST_REPLY'] = '1'
        result = self.cli('deliver', '--claim', owner, '--publish')
        self.assertEqual(result['next']['action'], 'finish')
        self.assertEqual(result['steps'][-1]['results']['pull-request']['head'], self.git('rev-parse','HEAD'))
        self.env['FAKE_OVERRIDES'] = json.dumps({'baseRefName':'main'})
        self.cli('finish', code=2)
        self.env.pop('FAKE_OVERRIDES')
        self.assertEqual(self.cli('finish')['state'], 'complete')
        self.assertEqual(sum(json.loads(l)[:2] == ['pr','create'] for l in log.read_text().splitlines()), 1)


    def full_run(self, *args):
        self.cli('start', '--goal', 'Fix CSV export', *args)
        self.check(self.claim()['claim'])
        self.check(self.claim()['claim'], 'integration')
        return self.cli('finish')

    def test_successful_recovery_becomes_local_advice_and_can_be_retired(self):
        self.cli('start', '--goal', 'Fix CSV export')
        (self.repo / 'data').write_text('broken')
        self.check(self.claim()['claim'], code=1)
        self.cli('retry', '--step', 'implement')
        (self.repo / 'data').write_text('repaired')
        self.check(self.claim()['claim'])
        self.check(self.claim()['claim'], 'integration')
        self.cli('finish')
        self.assertEqual(self.cli('lessons')['history'][-1]['first_pass'], False)
        self.cli('start', '--goal', 'Fix CSV export')
        advice = self.cli('next')['suggestions']
        self.assertEqual(len(advice), 1)
        lesson = advice[0]
        self.assertEqual(lesson['command'], 'python3 tests/check.py')
        self.assertEqual(lesson['recoveries'], 1)
        self.assertEqual(self.claim()['suggestions'], advice)
        self.cli('feedback', '--lesson', lesson['id'], '--outcome', 'harmful')
        self.assertEqual(self.cli('next')['suggestions'], [])
        self.cli('forget', '--lesson', lesson['id'])
        self.assertNotIn(lesson['id'], str(self.cli('lessons')))

    def test_shadow_invalidated_config_and_off_have_no_injected_advice(self):
        self.full_run()
        before = self.cli('lessons')
        self.cli('start', '--goal', 'Fix CSV export', '--learning','shadow')
        self.assertEqual(self.cli('next')['suggestions'], [])
        self.assertEqual(self.claim()['eligible_lessons'], 1)
        self.cli('cancel')
        self.full_run('--learning', 'off')
        self.assertEqual(self.cli('lessons'), before)
        self.cli('start', '--goal', 'Fix CSV export', '--agent', 'claude')
        self.assertFalse(self.cli('next')['suggestions'])
        self.cli('cancel')
        (self.repo / 'pyproject.toml').write_text('[tool.pytest.ini_options]\n')
        self.cli('start', '--goal', 'Fix CSV export')
        self.assertFalse(self.cli('next')['suggestions'])

    def test_regressed_procedure_is_retired_and_not_recommended_again(self):
        self.full_run()
        self.cli('start', '--goal', 'Fix CSV export')
        self.assertEqual(len(self.cli('next')['suggestions']), 1)
        first = self.claim()
        (self.repo / 'data').write_text('broken')
        self.check(first['claim'], code=1)
        self.cli('retry', '--step', 'implement')
        self.assertEqual(self.cli('next')['suggestions'], [])
        item = next(x for x in self.cli('lessons')['lessons'] if x['check'] == 'tests')
        self.assertEqual((item['shown'], item['used'], item['failures'], item['state']), (1, 1, 1, 'retired'))


    def test_adaptive_batch_excludes_collisions_and_uses_only_comparable_outcomes(self):
        steps = [{'id':'api','writes':['service']}, {'id':'models','writes':['service/model']},
                 {'id':'docs','writes':['docs']}, {'id':'web','writes':['web'],'needs':['api']}]
        self.cli('start', '--plan', self.plan(steps), '--workers', '3')
        nxt = self.cli('next')
        self.assertEqual(nxt['batch'], ['api', 'docs'])
        self.assertEqual(nxt['parallelism']['evidence'], 'insufficient')
        file = next(self.home.rglob('run.json'))
        run = json.loads(file.read_text())
        pair = dict(workflow=run['workflow'], agent='codex', mode='advisory', first_pass=True,
                    workers=1, rework=0, duration_s=30, eligible=0)
        def history(parallel):
            rows = [pair] * 3 + [dict(pair, **parallel)] * 3
            run['history'] = [dict(row, run_id=f'{i+1:032x}') for i,row in enumerate(rows)]
            file.write_text(json.dumps(run))
        history(dict(workers=2, duration_s=20, first_pass=False, rework=1))
        caution = self.cli('next')
        self.assertEqual(caution['batch'], ['api'])
        self.assertEqual(caution['parallelism']['recommended'], 1)
        self.assertEqual(caution['parallelism']['evidence'], 'more_rework')
        history(dict(workers=2, duration_s=10, agent='claude'))
        self.assertEqual(self.cli('next')['parallelism']['evidence'], 'insufficient')
        history(dict(workers=2, duration_s=10))
        self.assertEqual(self.cli('next')['parallelism']['evidence'], 'faster_without_more_rework')
        self.assertEqual(self.cli('next')['batch'], ['api','docs'])

    def test_an_unfinished_or_abandoned_check_does_not_block_other_workers(self):
        steps = [{'id':'api','writes':['data']}, {'id':'web','writes':['web']}]
        self.cli('start', '--plan', self.plan(steps), '--workers','2')
        proof = self.claim('a')
        (self.repo / 'tests/slow.py').write_text(
            'import time\nfrom pathlib import Path\n'
            'deadline = time.monotonic() + 20\n'
            'while not Path("../release").exists() and time.monotonic() < deadline: time.sleep(.02)\n')
        call = self.command('check','--claim',proof['claim'],'--check','tests','--',sys.executable,'tests/slow.py')
        with subprocess.Popen(call, cwd=self.repo, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as p:
            import time
            file = next(self.home.rglob('run.json'))
            deadline = time.monotonic() + 5
            while json.loads(file.read_text())['steps'][0]['state'] != 'verifying':
                self.assertLess(time.monotonic(), deadline)
                time.sleep(.02)
            self.assertEqual(self.claim('b')['step'], 'web')
            self.cli('pause')
            (self.root / 'release').touch()
            out, err = p.communicate(timeout=10)
            self.assertEqual(p.returncode, 2, (out, err))
        late = self.cli('handoff')
        self.assertEqual(late['state'], 'paused')
        self.assertFalse(late['steps'][0]['results'])
        row = late['events'][-1]
        self.assertEqual((row['event'], row['step'], row['owner'], row['check']), ('discarded','api','a','tests'))
        self.assertEqual(row['claimed_revision'], proof['revision'])
        self.assertNotIn(proof['claim'], str(late))
        self.cli('resume')
        self.assertEqual(self.cli('next')['ready'], ['api','web'])


    @unittest.skipIf(os.name == 'nt', 'creating a directory symlink can require elevated privileges')
    def test_task_uses_its_own_workspace_spelling_for_relative_targets(self):
        from honey import run, tasks
        alias = self.root / 'alias'
        alias.symlink_to(self.repo, target_is_directory=True)
        state = {}
        tasks.create(state, 'Fix CSV', 'execute', 'code', str(alias), [str(alias / 'data')])
        args = run.parser().parse_args(['start', '--from-task'])
        plan = run._plan(args, str(self.repo.resolve()), state)
        self.assertEqual(plan['steps'][0]['writes'], ['data'])

    def test_next_and_claim_match_when_process_uses_an_alias(self):
        from unittest.mock import patch
        from honey import checkpoints, run
        self.full_run()
        self.cli('start', '--goal', 'Fix CSV export')
        cwd = checkpoints._canonical(self.repo)
        alias = os.path.join(cwd, '..', 'repo')
        with patch.dict(os.environ, self.env), patch('os.getcwd', return_value=alias):
            nxt = run.operate(run.parser().parse_args(['next']), cwd)
        self.assertTrue(nxt['suggestions'])
        self.assertEqual(nxt['suggestions'], self.claim()['suggestions'])

    def test_workspace_status_guides_existing_task_and_respects_inspection(self):
        def honey(*args, code=0):
            r = subprocess.run([sys.executable, str(Path(REPO, 'bin/honey')), *args], cwd=self.repo,
                               env=self.env, text=True, capture_output=True)
            self.assertEqual(r.returncode, code, r.stderr)
            return json.loads(r.stdout) if '--json' in args else r.stdout
        honey('task', 'set', '--mode','inspect','--session','active','--request','Tell me about CSV')
        self.cli('start', '--from-task', '--session','active', code=2)
        honey('task', 'set', '--mode','execute','--session','active','--request','Fix CSV export',
              '--target','data','--constraint','Preserve format','--check','regression')
        before = self.home / 'state/sessions/codex-active.json'
        task = before.read_bytes()
        run = self.cli('start', '--from-task', '--session','active')
        self.assertEqual(run['steps'][0]['writes'], ['data'])
        self.assertEqual(run['constraints'], ['Preserve format'])
        first = self.claim('worker')
        status = honey('status', '--session','active','--json')
        self.assertEqual(status['run']['next']['owner'], 'worker')
        self.assertEqual(status['run']['next']['checks'], ['regression'])
        self.assertNotIn(first['claim'], json.dumps(status))
        self.assertIn('worker', honey('status','--session','active'))
        self.assertIn('unsatisfied prerequisite', honey('status','--session','active'))
        self.assertEqual(status['run']['outstanding'][-1]['reason'], 'unsatisfied prerequisite')
        self.assertEqual(task, before.read_bytes())

    def test_batch_assigns_disjoint_steps_in_one_revision_or_none(self):
        plan = self.plan([{'id':'ui','writes':['web']}, {'id':'a','writes':['web/menu']},
                          {'id':'api','writes':['service']}])
        run = self.cli('start','--plan',plan,'--workers','3')
        self.cli('dispatch','--worker','one','--worker','one', code=2)
        self.assertEqual(self.cli('status')['revision'], run['revision'])
        dispatch = self.cli('dispatch','--worker','one','--worker','two','--worker','three',
                            '--revision',str(run['revision']))
        self.assertEqual({c['owner']:c['step'] for c in dispatch['assignments']}, {'one':'ui','two':'api'})
        self.assertEqual(len({c['claim'] for c in dispatch['assignments']}),2)
        self.assertEqual(self.cli('status')['revision'],run['revision']+1)
        self.assertEqual(self.cli('next')['owner'],'one')

    def test_structured_goal_and_passive_hint_do_not_copy_quoted_directives(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from honey import runbook
        goal = 'Implement both changes\n1. Fix the CSV export\n2. Review the public API'
        ctx = SimpleNamespace(payload={'cwd': str(self.repo)}, state={'task': {'mode':'execute'}},
                              sub=False, agent='codex', sid='example')
        with patch.dict(os.environ, self.env):
            self.assertIn('honey run start',runbook.hint(ctx, goal))
            self.assertFalse(self.home.exists())
            self.assertEqual(runbook.hint(ctx,'Is the CSV export ready?'),'')
            self.assertEqual(runbook.hint(ctx,'Review this\n' + chr(96)*3 + '\n' + goal + '\n' + chr(96)*3),'')
            run = self.cli('start','--goal',goal)
            self.assertEqual([s['skill'] for s in run['steps']], ['debug','review','verify'])
            self.assertIn('honey run next',runbook.hint(ctx))
            self.assertNotIn('CSV',runbook.hint(ctx))
            ctx.sub = True
            self.assertFalse(runbook.hint(ctx))
            ctx.sub = False
            ctx.state['off'] = True
            self.assertFalse(runbook.hint(ctx))


    def test_one_fresh_integration_check_can_prove_its_own_session_only(self):
        def task(sid, action, *args):
            process = subprocess.run([sys.executable, str(Path(REPO,'bin/honey')), 'task', action,
                                      '--session', sid, *args], cwd=self.repo, env=self.env,
                                     capture_output=True, text=True, check=True)
            return process.stdout
        for sid in ('parent', 'different'):
            task(sid,'set','--mode','execute','--request','Fix export', '--check','regression')
        (self.repo / 'tests/count.py').write_text(
            'from pathlib import Path\npath = Path("../count")\n'
            'path.write_text(path.read_text()+"x" if path.exists() else "x")\n')
        self.cli('start','--from-task','--session','parent')
        self.check(self.claim()['claim'],'regression')
        claim = self.claim()['claim']
        def verify(sid, code):
            return self.cli('check','--claim',claim,'--check','integration','--task-check','regression',
                            '--session',sid,'--',sys.executable,'tests/count.py',code=code)
        self.assertIn('origin',verify('different', 2))
        self.assertFalse((self.root/'count').exists())
        self.assertEqual(verify('parent', 0)['next']['action'], 'finish')
        self.assertEqual((self.root/'count').read_text(), 'x')
        self.assertFalse(json.loads(task('parent','status','--json'))['missing_checks'])
        self.assertTrue(json.loads(task('different','status','--json'))['missing_checks'])
        (self.repo/'data').write_text('changed')
        self.assertTrue(json.loads(task('parent','status','--json'))['missing_checks'])
        self.cli('finish',code=2)

    def test_concurrent_independent_checks_record_both_outcomes_exactly_once(self):
        steps = [{'id':name, 'writes':[name]} for name in ('web','api','editor','core')]
        (self.repo/'tests/record.py').write_text(
            'from pathlib import Path\nimport sys\n'
            'with Path("..", sys.argv[1]).open("a") as out:\n    out.write("ran")\n')
        self.cli('start','--plan',self.plan(steps),'--workers','4')
        workers = [word for s in steps for word in ('--worker',s['id'])]
        assignments = self.cli('dispatch',*workers)['assignments']
        calls = [subprocess.Popen(self.command('check','--claim',a['claim'],'--check','tests',
                                               '--',sys.executable,'tests/record.py',a['owner']),
                                  cwd=self.repo, env=self.env, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE) for a in assignments]
        results = [p.communicate(timeout=30) for p in calls]
        self.assertEqual([p.returncode for p in calls],[0]*4,[err for out,err in results])
        self.assertEqual(self.cli('next')['step'],'integrate')
        for a in assignments:
            self.assertEqual((self.root/a['owner']).read_text(), 'ran')


    def test_shadow_freezes_lessons_and_midrun_pause_suppresses_advice(self):
        self.full_run()
        before = self.cli('lessons')
        self.full_run('--learning', 'shadow')
        after = self.cli('lessons')
        self.assertEqual(before['lessons'], after['lessons'])
        self.assertEqual(after['history'][-1]['eligible'], 2)
        self.cli('start', '--goal', 'Fix CSV export')
        self.assertTrue(self.cli('next')['suggestions'])
        self.env['RSI_CHILD'] = '1'
        self.assertFalse(self.cli('next')['suggestions'])
        self.assertEqual(self.claim()['eligible_lessons'], 0)
        self.env.pop('RSI_CHILD')
        self.assertEqual(self.cli('status')['learning'], 'off')

    def test_verified_prior_recovery_appears_only_for_matching_failures(self):
        self.cli('start', '--goal', 'Fix CSV export')
        (self.repo/'data').write_text('broken')
        self.check(self.claim()['claim'],code=1)
        self.cli('retry','--step','implement','--recovery','fix-implementation')
        (self.repo/'data').write_text('corrected')
        self.check(self.claim()['claim'])
        self.check(self.claim()['claim'],'integration')
        self.cli('finish')
        self.cli('start', '--goal', 'Fix CSV export')
        first = self.claim()
        self.assertNotIn('recovery', first)
        (self.repo/'data').write_text('broken')
        result = self.check(first['claim'],code=1)
        recovery = result['next']['recovery']
        self.assertEqual(recovery['reported_change'],'fix-implementation')
        self.assertEqual(recovery['command'],'python3 tests/check.py')
        self.assertEqual(recovery['previously_verified'],1)
        self.cli('retry','--step','implement')
        self.assertNotIn('recovery', self.cli('next'))
        again = self.check(self.claim()['claim'],code=1)
        self.assertNotIn('recovery', again['next'])
        self.assertEqual(again['next']['action'], 'decision')
        self.assertIn('unchanged', again['next']['reason'].lower())
        self.cli('retry','--step','implement',code=2)
        (self.repo/'data').write_text('new attempt')
        self.cli('retry','--step','implement')
        self.check(self.claim()['claim'])

    def test_route_and_exclusions_are_preserved_in_every_assignment(self):
        plan = self.plan([{'id':'request', 'title':'Open a PR against staging'}],
                         exclusions=['No merge or deployment'])
        run = self.cli('start','--plan',plan)
        self.assertIsNone(run['delivery'])
        self.assertEqual(run['next']['skill'], 'ship')
        self.assertEqual(run['next']['exclusions'], ['No merge or deployment'])
        first = self.claim()
        self.assertEqual(first['exclusions'],run['next']['exclusions'])
        self.assertEqual(first['routing']['source'], 'intent')
        self.assertIn('ship',first['routing']['considered'])
        self.assertEqual(len(first['routing']['skill_sha']),64)
        self.assertNotIn('authorization',first)
        self.assertIn('started_at',first)
        status = self.cli('status')
        self.assertEqual(status['events'][-1]['owner'], first['owner'])
        self.assertNotIn(first['claim'],str(status))


    def test_argv_is_never_reinterpreted_as_a_compound_shell_command(self):
        self.cli('start','--goal','Protect evidence')
        token = self.claim()['claim']
        for argv in (('echo', '&&', 'pytest'), ('git','--version','diff','--check'),
                     ('git','diff','--check','--help'), (sys.executable,'tests/../example.py')):
            with self.subTest(argv=argv):
                self.check(token, 'tests', *argv, code=2)
        self.assertEqual(self.cli('next')['checks'],['tests'])


    def delivery_fixture(self, from_task=False):
        from test_ship import FAKE_GH
        gh = self.root / 'gh.py'
        gh.write_text(FAKE_GH)
        self.env.update(HONEY_GH=json.dumps([sys.executable, str(gh)]), FAKE_GH_LOG=str(self.root / 'pr.log'))
        remote = self.root / 'remote.git'
        self.git('init', '--bare', str(remote))
        self.git('-C', str(remote), 'remote', 'add', 'origin', 'https://github.com/o/r.git')
        self.git('remote', 'add', 'origin', str(remote))
        self.git('push', 'origin', 'main:staging', 'main:topic')
        self.git('switch', '-qc', 'topic')
        (self.repo / 'data').write_text('fixed')
        self.git('commit', '-qam', 'fix')
        if from_task:
            subprocess.run([sys.executable, str(Path(REPO, 'bin/honey')), 'task', 'set', '--session', 'origin',
                            '--mode', 'execute', '--request', 'Fix CSV', '--check', 'tests'], env=self.env,
                           cwd=self.repo, check=True, capture_output=True)
            self.cli('start', '--from-task', '--session', 'origin', '--base', 'staging')
        else:
            self.cli('start', '--goal', 'Fix CSV', '--base', 'staging')
        self.check(self.claim()['claim'])
        self.check(self.claim()['claim'], 'integration')
        return self.claim()['claim']

    def test_delivery_cannot_follow_branch_or_origin_changes(self):
        token = self.delivery_fixture()
        self.git('switch', '-qc', 'other')
        self.cli('deliver', '--claim', token, '--publish', code=2)
        self.assertFalse(self.git('ls-remote', '--heads', 'origin', 'other'))
        self.git('switch', '-q', 'topic')
        other = self.root / 'second.git'
        self.git('init', '--bare', str(other))
        self.git('-C', str(other), 'remote', 'add', 'origin', 'https://github.com/o/r.git')
        self.git('remote', 'set-url', 'origin', str(other))
        self.cli('deliver', '--claim', token, '--publish', code=2)
        self.assertFalse(self.git('ls-remote', '--heads', 'origin', 'topic'))
        self.assertFalse((self.root/'pr.log').exists())

    def test_pending_write_can_be_inspected_after_request_replacement(self):
        token = self.delivery_fixture(from_task=True)
        self.env['FAKE_INVISIBLE'] = '1'
        result = self.cli('deliver', '--claim', token, '--publish', code=1)
        self.assertEqual(result['steps'][-1]['effect']['state'], 'pending')
        subprocess.run([sys.executable, str(Path(REPO, 'bin/honey')), 'task', 'set', '--session', 'origin',
                        '--mode', 'inspect', '--request', 'Only inspect'], env=self.env, cwd=self.repo,
                       check=True, capture_output=True)
        self.env.pop('FAKE_INVISIBLE')
        self.cli('deliver', '--claim', token, '--publish', code=2)
        current = self.cli('reconcile')
        self.assertEqual(current['steps'][-1]['effect']['state'], 'verified')
        self.assertEqual(current['steps'][-1]['results'], {})
        self.assertEqual(current['next']['action'], 'decision')
        self.cli('finish', code=2)
        self.assertEqual((self.root / 'pr.log').read_text().count('"create"'), 1)

    def test_pending_publish_cannot_be_retried_at_a_new_target(self):
        token = self.delivery_fixture()
        self.env['FAKE_INVISIBLE'] = '1'
        result = self.cli('deliver', '--claim', token, '--publish', code=1)
        effect = result['steps'][-1]['effect']
        self.assertEqual(effect['state'], 'pending')
        self.git('switch', '-qc', 'other')
        self.cli('retry', '--step', 'deliver')
        token = self.claim()['claim']
        self.cli('deliver', '--claim', token, '--publish', code=2)
        self.assertFalse(self.git('ls-remote', '--heads', 'origin', 'other'))
        self.assertEqual(effect, self.cli('status')['steps'][-1]['effect'])
        self.git('switch', '-q', 'topic')
        self.env.pop('FAKE_INVISIBLE')
        result = self.cli('deliver', '--claim', token)
        self.assertEqual(result['next']['action'], 'finish')
        self.assertEqual((self.root / 'pr.log').read_text().count('"create"'), 1)

    def test_existing_pr_unchanged_after_rejected_push_is_recoverable(self):
        token = self.delivery_fixture()
        hook = self.root / 'remote.git' / 'hooks' / 'pre-receive'
        hook.parent.mkdir(exist_ok=True)
        hook.write_bytes(b'#!/bin/sh\nexit 1\n')
        hook.chmod(0o755)
        old = self.git('rev-parse','main')
        self.env.update(FAKE_GH_PR='https://github.com/o/r/pull/4',
                        FAKE_OVERRIDES=json.dumps(dict(baseRefName='staging', headRefOid=old)))
        failed = self.cli('deliver', '--claim', token, '--publish', code=1)
        self.assertEqual(failed['steps'][-1]['effect']['state'], 'pending')
        self.cli('retry', '--step', 'deliver')
        token = self.claim()['claim']
        self.assertEqual(self.git('ls-remote', '--heads', 'origin', 'topic').split()[0], old)
        result = self.cli('deliver', '--claim', token, code=1)
        self.assertEqual(result['steps'][-1]['effect']['state'], 'outdated')
        self.assertEqual(result['next']['action'], 'reconcile')
        hook.unlink()
        # The fake PR now describes the live remote branch instead of local HEAD.
        gh = self.root / 'gh.py'
        gh.write_text(gh.read_text().replace('"rev-parse", "HEAD"', '"rev-parse", "origin/topic"'))
        self.env['FAKE_OVERRIDES'] = json.dumps(dict(baseRefName='staging'))
        self.assertEqual(self.cli('deliver', '--claim', token, '--publish')['next']['action'], 'finish')

    def test_absent_pr_read_only_probe_does_not_burn_the_last_attempt(self):
        token = self.delivery_fixture()
        for _ in range(3):
            view = self.cli('deliver', '--claim', token, code=1)
            self.assertEqual(view['next']['action'], 'reconcile')
            self.assertEqual(view['steps'][-1]['attempt'], 1)
        self.assertEqual(self.cli('deliver', '--claim', token, '--publish')['next']['action'], 'finish')


    def test_corrupt_nested_data_cannot_be_exposed_or_used_in_a_handoff(self):
        self.full_run()
        self.cli('start', '--goal', 'Fix CSV export')
        owner = self.claim()
        file = next(self.home.rglob('run.json'))
        source = json.loads(file.read_text())
        # An intact top-level record is insufficient. Each of these fields reaches a user or a worker.
        for field, bad in [('events', [{'event': 'claim', 'token': owner['claim']}]),
                           ('constraints', ['one\ntwo']), ('state', 'paused'),
                           ('history', [dict(source['history'][0], mode='invalid')]),
                           ('lessons', [dict(source['lessons'][0], source={'claim': owner['claim']})]),
                           ('repeated', True), ('failure', 1), ('recovery', {'lesson':'bogus'}),
                           ('effect', {'claim':owner['claim']}), ('shown', 5)]:
            with self.subTest(field=field):
                data = json.loads(json.dumps(source))
                obj = data if field in data else data['steps'][0]
                obj[field] = bad
                file.write_text(json.dumps(data))
                before = file.read_bytes()
                self.cli('handoff', code=2)
                self.assertEqual(file.read_bytes(), before)

    def test_coordinator_waits_for_a_running_check_instead_of_retrying_a_waiting_step(self):
        spec = self.plan([dict(id='first',writes=['src']),dict(id='second', writes=['src'])])
        self.cli('start', '--plan', spec)
        self.claim('worker', '--step', 'second')
        file = next(self.home.rglob('run.json'))
        data = json.loads(file.read_text())
        data['steps'][1].update(state='verifying', checking='tests')
        file.write_text(json.dumps(data))
        self.assertEqual(self.cli('next')['action'], 'wait')
        data['steps'][0].update(data['steps'][1], id='first', owner='racer', claim='1'*32)
        file.write_text(json.dumps(data))
        self.cli('status', code=2)

    def test_commands_and_parallelism_depend_on_scope_and_available_tools(self):
        self.full_run()
        first = self.cli('status')['workflow']
        self.cli('start', '--goal', 'Fix CSV export', '--constraint', 'Use a different toolchain')
        self.assertNotEqual(self.cli('status')['workflow'], first)
        self.assertFalse(self.cli('next')['suggestions'])
        self.cli('cancel')
        self.cli('start', '--goal', 'Fix CSV export')
        out = subprocess.check_output([sys.executable, str(Path(REPO, 'bin', 'honey')), 'run', 'claim',
                                       '--worker','lead'], cwd=self.repo, env=self.env, text=True)
        self.assertIn('python3 tests/check.py', out)
        self.assertIn('Previously verified', out)
        from honey.rsi import procedures
        from unittest.mock import patch
        raw = json.loads(next(self.home.rglob('run.json')).read_text())
        with patch('shutil.which', return_value=None):
            self.assertEqual(procedures.suggestions(raw, raw['steps'][0], str(self.repo.resolve())), [])


    def test_proof_and_its_attempt_remain_attributable_after_release(self):
        self.cli('start','--goal','Fix export','--target','data')
        owner = self.claim('api')
        recorded = self.check(owner['claim'])
        proof = recorded['steps'][0]['results']['tests']
        self.assertEqual((proof['owner'], proof['claimed_revision'], proof['coverage']),
                         ('api', owner['revision'], 'scoped'))
        self.assertEqual(proof['recorded_revision'], recorded['revision'])
        event = recorded['events'][-1]
        self.assertEqual(event['check'], 'tests')
        self.assertEqual(event['snapshot'], proof['snapshot'])
        result = self.check(self.claim('lead')['claim'], 'integration')
        self.assertEqual(result['steps'][-1]['results']['integration']['coverage'], 'workspace')
        self.assertNotIn(owner['claim'], json.dumps(result))
        file = next(self.home.rglob('run.json'))
        data = json.loads(file.read_text())
        data['steps'][0]['results']['tests']['coverage'] = 'workspace'
        file.write_text(json.dumps(data))
        self.cli('handoff', code=2)

    def test_reopened_work_can_withdraw_a_prior_runs_advice_without_blame_spreading(self):
        early = self.full_run()
        self.cli('start','--goal','Verify other code')
        self.check(self.claim()['claim'])
        self.check(self.claim()['claim'],'integration')
        later = self.cli('finish')
        old = self.cli('lessons')
        self.cli('feedback', '--run-id', '0'*32, '--outcome', 'corrected', code=2)
        self.cli('feedback', '--run-id', early['run_id'], '--outcome', 'helpful', code=2)
        self.assertEqual(self.cli('lessons'), old)
        recorded = self.cli('feedback', '--run-id', early['run_id'], '--outcome', 'reopened')
        self.assertEqual(recorded['history'][0]['followup'], 'reopened')
        self.assertNotIn('followup',recorded['history'][-1])
        human = subprocess.check_output(self.command('lessons')[:-1], cwd=self.repo, env=self.env,
                                        text=True, encoding='utf-8')
        self.assertIn(early['run_id'], human)
        self.assertIn('reopened', human)
        self.assertTrue(all(row['state']==('retired' if row['source']['run_id']==early['run_id'] else 'active')
                            for row in recorded['lessons']))
        self.assertEqual(later['run_id'], self.cli('status')['run_id'])
        self.cli('start','--goal','Fix CSV export')
        self.assertFalse(self.cli('next')['suggestions'])
        self.cli('cancel')
        self.assertTrue(self.cli('start','--goal','Verify other code')['next']['suggestions'])

    def test_positive_lesson_feedback_is_idempotent_until_the_next_use(self):
        self.full_run()
        first = self.cli('lessons')['lessons'][0]['id']
        args = ('feedback', '--lesson', first, '--outcome', 'helpful')
        self.assertEqual(self.cli(*args), self.cli(*args))
        self.full_run()
        self.assertEqual(next(x for x in self.cli(*args)['lessons'] if x['id'] == first)['helpful'], 2)

    def test_only_real_check_invocations_can_become_automatic_evidence(self):
        from honey import tasks
        for cmd in ('pytest --help', 'pytest --collect-only', 'git diff -- --check', 'git --exec-path diff --check',
                    'git -Cother diff --check', 'npm run test --dry-run', 'python3 tests/../example.py',
                    "echo '&&' pytest", 'go test -list .', 'cargo test --no-run'):
            with self.subTest(cmd=cmd):
                self.assertNotEqual(tasks.command_kind(cmd), 'check')


    def test_spurious_pr_fields_cannot_reach_a_worker(self):
        token = self.delivery_fixture()
        self.cli('deliver', '--claim', token, code=1)
        file = next(self.home.rglob('run.json'))
        source = json.loads(file.read_text())
        effect = source['steps'][-1]['effect']
        effect['prior'] = dict(claim=token, url=effect['target']['repo'] + '/pull/1', head='a'*40)
        file.write_text(json.dumps(source))
        self.cli('handoff', code=2)

    def test_advice_always_fits_its_journal_and_rechecks_workspace_subject(self):
        from honey.rsi import procedures
        self.assertEqual(procedures.recipe(['python3', 'tests/' + 'dir/'*150 + 'check.py']), '')
        plan = self.plan([dict(id='read', writes=[], inputs=['.'])])
        run = self.cli('start','--plan',plan)
        item = run['steps'][0]
        context = procedures._context(str(self.repo), run, item, 'git diff --check')
        self.assertTrue(context)
        other = dict(run, goal='Configure mail')
        self.assertNotEqual(context, procedures._context(str(self.repo), other, item, 'git diff --check'))


    @unittest.skipIf(os.name == 'nt', 'symlink creation needs extra privileges on Windows')
    def test_unsafe_replacement_invalidates_proof_without_locking_the_workspace(self):
        self.cli('start', '--goal', 'Fix export', '--target', 'data')
        self.check(self.claim()['claim'])
        path = self.repo / 'data'
        path.unlink()
        path.symlink_to(self.root / 'outside')
        view = self.cli('handoff')
        self.assertFalse(view['steps'][0]['results'])
        self.assertIn('symlink', view['steps'][0]['reason'])
        self.cli('finish', code=2)
        self.assertEqual(self.cli('cancel')['state'], 'cancelled')

    def test_unreadable_output_after_check_is_blocked_without_waiting_for_a_lease(self):
        (self.repo/'tests/invalid.py').write_text('from pathlib import Path\nPath("output").mkdir()\n')
        self.cli('start', '--plan', self.plan([dict(id='api', outputs=['output'])]))
        result = self.check(self.claim()['claim'], 'tests', sys.executable, 'tests/invalid.py', code=1)
        self.assertEqual(result['steps'][0]['state'], 'blocked')
        self.assertFalse(result['steps'][0]['results'])
        self.assertEqual(result['next']['action'], 'retry')
        self.cli('cancel')

    def test_test_runner_timings_do_not_hide_identical_failures(self):
        (self.repo/'tests/flaky.py').write_text(
            'import os\nprint("AssertionError: expected 7, got " + os.environ["VALUE"])\n'
            'print("Ran 1 test in " + os.environ["TIME"] + "s")\nraise SystemExit(1)\n')
        self.cli('start','--goal','Fix CSV', '--attempts', '4')
        for value, elapsed, expected in [('6','0.010','retry'), ('4','0.013','retry'), ('4','1.150','decision')]:
            self.env.update(VALUE=value, TIME=elapsed)
            result = self.check(self.claim()['claim'], 'tests', sys.executable, 'tests/flaky.py', code=1)
            self.assertEqual(result['next']['action'],expected)
            if expected == 'retry':
                self.cli('retry','--step','implement')
        self.assertIn('unchanged', result['next']['reason'].lower())
        self.assertNotIn('AssertionError', json.dumps(self.cli('handoff')))

    def test_scoped_honey_test_runner_can_be_remembered_without_arbitrary_flags(self):
        from honey.rsi import procedures
        runner = ['python3', 'tests/run.py']
        for extra in (['-j','6'], ['-j','6','orchestration','rsi_lifecycle'], ['rsi_review']):
            self.assertEqual(procedures.recipe(runner + extra), ' '.join(runner + extra))
        for extra in (['--help'], ['--out','~/secrets'], ['-j','0'], ['$NAME'], ['-j 6'],
                      ['orchestration --verbose'], ['--token','12345678']):
            self.assertFalse(procedures.recipe(runner + extra))
        root = str(self.repo.resolve())
        (self.repo/'tests/run.py').write_text('# runner')
        selector = 'python3 tests/run.py -j 6 orchestration'
        self.assertIsNone(procedures._sources(root, selector))
        fixture = self.repo/'tests/test_orchestration.py'
        fixture.write_text('# first')
        sources = procedures._sources(root, selector)
        self.assertIsNotNone(sources)
        fixture.write_text('# revised')
        self.assertNotEqual(sources, procedures._sources(root, selector))
        fixture.unlink()
        self.assertIsNone(procedures._sources(root, selector))


if __name__ == '__main__':
    unittest.main()
