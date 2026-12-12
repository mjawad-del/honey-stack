"""Automatic delivery must wait for verified CI and preserve local work."""
import json
import os
import tempfile
import unittest
import subprocess
from pathlib import Path
from unittest.mock import patch

from helpers import REPO
from honey import paths
from honey.rsi import publish, store


def checks():
    names = ['test (ubuntu-24.04, 3.9)', 'test (ubuntu-24.04, 3.12)',
             'test (windows-latest, 3.12, 1/2)', 'test (windows-latest, 3.12, 2/2)', 'Honey PR tests']
    return [dict(name=name, workflowName='ci', status='COMPLETED', conclusion='SUCCESS',
                 detailsUrl=f'https://github.com/example/honey/actions/runs/41/job/{i}')
            for i, name in enumerate(names, 1)]


def github(info, **overrides):
    """One complete PR run and the jobs from its latest attempt."""
    run = dict(id=41, run_attempt=2, head_sha=info['headRefOid'], event='pull_request',
               path='.github/workflows/ci.yml', status='completed', conclusion='success',
               pull_requests=[{'number': 1}])
    jobs = [dict(id=i, name=c['name'], status='completed', conclusion='success',
                 html_url=c['detailsUrl'], run_id=41, run_attempt=2) for i, c in enumerate(checks(), 1)]
    def gh(*args):
        if args[0] == 'pr':
            return json.dumps(info)
        if args[0] == 'api' and '/workflows/ci.yml/runs?' in args[1]:
            return json.dumps({'workflow_runs': [dict(run, **overrides.get('run', {}))]})
        if args[:1] == ('api',) and args[1].startswith('repos/example/honey/actions/runs/41/attempts/2/jobs?'):
            rows = overrides.get('jobs', jobs)
            return json.dumps({'total_count': len(rows), 'jobs': rows})
        raise AssertionError(args)
    return gh


class AutoDelivery(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.env = patch.dict(os.environ, HONEY_HOME=self.tmp.name)
        self.env.start(); self.addCleanup(self.env.stop)
        self.p = {'id':'p-test','type':'skill_patch','status':'applied','skill':'debug',
                  'patch_sha':'a'*40, 'publication':{'state':'published','sha':'b'*40,
                  'source_sha':'a'*40,'repository':'example/honey',
                  'base_sha':'c'*40,'url':'https://github.com/example/honey/pull/1'}}
        self.settings = {'enabled':True,'auto_merge':True,'repository':'example/honey','base':'main'}
        store.write_json(paths.path('config.json'), {'rsi': {'publish': self.settings}})
        publish.save(self.p)
        origin = patch.object(publish, 'repository', return_value='example/honey')
        origin.start()
        self.addCleanup(origin.stop)
        self.info = {'state':'OPEN','headRefOid':'b'*40,'baseRefOid':'c'*40,'isDraft':False,
            'mergeable':'MERGEABLE','mergeStateStatus':'CLEAN','reviewDecision':'APPROVED',
            'baseRefName':'main','isCrossRepository':False,'statusCheckRollup':checks()}

    def test_only_the_complete_latest_workflow_attempt_can_merge(self):
        from honey.rsi import delivery
        for change in ({'jobs':[]}, {'run':{'head_sha':'e'*40}}, {'run':{'event':'push'}},
                       {'run':{'status':'in_progress'}}, {'run':{'path':'.github/workflows/unrelated.yml'}},
                       {'run':{'pull_requests':[{'number': 99}]}}, {'run':{'conclusion':'skipped'}}):
            with self.subTest(change=change), patch.object(publish, 'gh', side_effect=github(self.info, **change)), \
                 patch('honey.rsi.patch._validate_eval'), patch.object(publish, 'git') as git:
                self.assertEqual(delivery.merge(self.p, self.settings)['state'], 'waiting_checks')
                git.assert_not_called()

    def test_empty_github_pr_index_requires_matching_branch_and_job_urls(self):
        from honey.rsi import delivery
        publication = dict(self.p['publication'], branch='topic')
        for branch, expected in (('topic', True), ('other', False)):
            run = dict(pull_requests=[], head_branch=branch)
            with patch.object(publish, 'gh', side_effect=github(self.info, run=run)):
                self.assertEqual(delivery._current_attempt(publication, checks()), expected)
                old = checks()
                old[1]['detailsUrl'] = old[1]['detailsUrl'].replace('runs/41', 'runs/40')
                self.assertFalse(delivery._current_attempt(publication, old))

    def test_gate_tracks_actual_workflow_matrix(self):
        from honey.rsi import delivery
        workflow = Path(REPO, '.github/workflows/ci.yml').read_text(encoding='utf-8')
        line = next(line for line in workflow.splitlines() if 'include:' in line and 'fromJSON' in line)
        matrix = json.loads(line.split("&& '", 1)[1].split("' ||", 1)[0])
        names = {'test (' + ', '.join(row.values()) + ')' for row in matrix}
        self.assertEqual(delivery.REQUIRED, names | {'Honey PR tests'})
        self.assertIn('name: Honey PR tests', workflow)
        self.assertIn('needs.test.result', workflow)

    def test_incomplete_rollup_does_not_satisfy_delivery(self):
        from honey.rsi import delivery
        for rollup in (checks()[:1], checks()[:-1], checks()[1:], checks() + checks()[:1],
                       [dict(c, workflowName='other') for c in checks()]):
            info = dict(self.info, statusCheckRollup=rollup)
            with self.subTest(rows=len(rollup)), patch.object(publish, 'gh', side_effect=github(info)), \
                 patch('honey.rsi.patch._validate_eval'), patch.object(publish, 'git') as git:
                self.assertEqual(delivery.merge(self.p, self.settings)['state'], 'waiting_checks')
                git.assert_not_called()

    def test_merge_waits_for_all_ci_then_uses_exact_head(self):
        from honey.rsi import delivery
        self.info['statusCheckRollup'][0]['status']='IN_PROGRESS'
        with patch.object(publish,'gh',return_value=json.dumps(self.info)) as gh, \
             patch('honey.rsi.patch._validate_eval'):
            result=delivery.merge(self.p,self.settings)
            self.assertEqual(result['state'],'waiting_checks')
            self.assertFalse(any(c.args[:2]==('pr','merge') for c in gh.call_args_list))

    def test_merge_follows_the_current_ci_matrix(self):
        from honey.rsi import delivery
        with patch('honey.rsi.patch._validate_eval'):
            self.info['statusCheckRollup'] = [{'name':'release','status':'COMPLETED','conclusion':'SKIPPED'}]
            with patch.object(publish,'gh',return_value=json.dumps(self.info)):
                self.assertEqual(delivery.merge(self.p,self.settings)['state'],'waiting_checks')  # no test job yet
            self.info['statusCheckRollup'] = [{'name':'test (windows-latest, 3.12)','status':'COMPLETED','conclusion':'FAILURE'}]
            with patch.object(publish,'gh',return_value=json.dumps(self.info)):
                with self.assertRaisesRegex(ValueError,'windows-latest'):
                    delivery.merge(self.p,self.settings)

    def test_successful_merge_pushes_only_tested_tree(self):
        from honey.rsi import delivery
        def git(*args, **kwargs):
            if args[0]=='rev-list': return ' '.join(['b'*40,'c'*40])
            if args[0]=='rev-parse': return 'e'*40
            if args[0]=='commit-tree':
                self.assertEqual(args[1:],('e'*40,'-p','c'*40,'-p','b'*40))
                return 'd'*40
            return ''
        with patch.object(publish,'gh',side_effect=github(self.info)),patch('honey.rsi.patch._validate_eval'),patch.object(publish,'git',side_effect=git) as commands:
            self.assertEqual(delivery.merge(self.p,self.settings),{'state':'merged','sha':'d'*40})
            self.assertEqual(commands.call_args.args,('push','origin','d'*40+':refs/heads/main'))

    def test_revocation_during_remote_work_cannot_push_or_overwrite_an_edit(self):
        from honey.rsi import delivery
        def git(*args, **kwargs):
            if args[0] == 'rev-list':
                return ' '.join(['b'*40, 'c'*40])
            if args[0] == 'commit-tree':
                revoke()
            return 'd'*40
        for change in ('config', 'proposal'):
            def revoke():
                if change == 'config':
                    store.write_json(paths.path('config.json'), {})
                else:
                    publish.save(dict(self.p, status='never'))
            store.write_json(paths.path('config.json'), {'rsi': {'publish': self.settings}})
            publish.save(self.p)
            with self.subTest(change=change), patch.object(publish,'gh',side_effect=github(self.info)), \
                 patch('honey.rsi.patch._validate_eval'), patch.object(publish, 'git', side_effect=git) as commands:
                result = delivery.run(self.settings)
                self.assertFalse(any(c.args[0]=='push' for c in commands.call_args_list))
                self.assertEqual(len(result['blocked']), 1)
                self.assertEqual(store.read_json(paths.path('proposals','p-test.json'))['status'],
                                 'never' if change=='proposal' else 'applied')

    def test_changed_head_base_failed_ci_and_review_block_merge(self):
        from honey.rsi import delivery
        cases=[{'headRefOid':'e'*40},{'baseRefOid':'e'*40},{'baseRefName':'other'}, {'isCrossRepository':True}, {'reviewDecision':'CHANGES_REQUESTED'},
               {'state':'CLOSED'},{'isDraft':True}]
        for update in cases:
            with self.subTest(update=update),patch.object(publish,'gh',return_value=json.dumps(dict(self.info,**update))) as gh,patch('honey.rsi.patch._validate_eval'):
                with self.assertRaises(ValueError): delivery.merge(self.p,self.settings)
                self.assertEqual(gh.call_count,1)
        self.info['statusCheckRollup'][0]['conclusion']='FAILURE'
        with patch.object(publish,'gh',return_value=json.dumps(self.info)) as gh,patch('honey.rsi.patch._validate_eval'):
            with self.assertRaises(ValueError): delivery.merge(self.p,self.settings)
            self.assertEqual(gh.call_count,1)

    def test_missing_evaluation_cannot_merge(self):
        from honey.rsi import delivery
        with patch.object(publish,'gh') as gh:
            with self.assertRaises(ValueError): delivery.merge(self.p,self.settings)
            gh.assert_not_called()

    def test_review_and_missing_checks_wait_without_merging(self):
        from honey.rsi import delivery
        for update in ({'reviewDecision':'REVIEW_REQUIRED'},{'reviewDecision':''},{'reviewDecision':None},
                       {'statusCheckRollup':[]}):
            with patch.object(publish,'gh',return_value=json.dumps(dict(self.info,**update))) as gh,patch('honey.rsi.patch._validate_eval'):
                self.assertTrue(delivery.merge(self.p,self.settings)['state'].startswith('waiting'))
                self.assertEqual(gh.call_count,1)

    def test_existing_merged_pr_is_recovered(self):
        from honey.rsi import delivery
        self.info.update(state='MERGED',mergeCommit={'oid':'d'*40})
        with patch.object(publish,'gh',return_value=json.dumps(self.info)) as gh,patch('honey.rsi.patch._validate_eval'):
            self.assertEqual(delivery.merge(self.p,self.settings)['state'],'merged')
            self.assertEqual(gh.call_count,1)

    def test_delivery_retries_install_without_remerging(self):
        from honey.rsi import delivery
        store.write_json(paths.path('proposals','p-test.json'),self.p)
        with patch.object(publish,'repository',return_value='example/honey'), \
             patch.object(delivery,'merge',return_value={'state':'merged','sha':'d'*40}) as merge, \
             patch.object(delivery,'install_release',side_effect=[{'state':'waiting_release'},{'state':'installed','tag':'v1.0.0'}]):
            self.assertEqual(len(delivery.run(self.settings)['waiting']),1)
            self.assertEqual(len(delivery.run(self.settings)['installed']),1)
            merge.assert_called_once()
        saved=store.read_json(paths.path('proposals','p-test.json'))
        self.assertEqual(saved['status'],'applied')
        self.assertEqual(saved['delivery']['installation']['state'],'installed')

    def test_disabled_delivery_does_not_call_github(self):
        from honey.rsi import delivery
        store.write_json(paths.path('proposals','p-test.json'),self.p)
        with patch.object(publish,'gh') as gh:
            self.assertEqual(delivery.run({})['merged'],[])
            gh.assert_not_called()

    def test_automatic_opt_in_and_review_only_switch(self):
        with patch.object(publish,'repository',return_value='example/honey'),patch.object(publish,'gh',return_value=json.dumps({'nameWithOwner':'example/honey','defaultBranchRef':{'name':'main'}})):
            self.assertTrue(publish.configure('automatic')['auto_merge'])
            config=store.read_json(paths.path('config.json'))
            self.assertTrue(config['rsi']['autonomous'])
            self.assertTrue(config['autoupdate'])
            self.assertNotIn('auto_merge',publish.configure('on'))
            self.assertFalse(publish.configure('off')['enabled'])


class Installation(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name,'source');self.root.mkdir()
        self.remote=Path(self.tmp.name,'remote.git')
        self.addCleanup(patch.stopall)
        patch.dict(os.environ,HONEY_HOME=str(Path(self.tmp.name,'state')),CODEX_HOME=str(Path(self.tmp.name,'codex'))).start()
        patch.object(paths,'source_repo',return_value=str(self.root)).start()
        self.git('init','-q','-b','main');self.git('config','user.name','Test');self.git('config','user.email','test@example.invalid')
        (self.root/'honey').mkdir(); (self.root/'honey/module.py').write_text('before', encoding="utf-8")
        self.git('add','.');self.git('commit','-qm','base');base=self.git('rev-parse','HEAD')
        (self.root/'honey/module.py').write_text('after', encoding="utf-8");(self.root/'private-evaluation').write_text('private', encoding="utf-8")
        self.git('add','.');self.git('commit','-qm','local applied patch');self.private=self.git('rev-parse','HEAD')
        subprocess.run(['git','init','--bare','-q',str(self.remote)],check=True)
        self.git('remote','add','origin',str(self.remote));self.git('push','-q','origin',base+':refs/heads/main')
        public=Path(self.tmp.name,'public')
        subprocess.run(['git','clone','-q','-b','main',str(self.remote),str(public)],check=True)
        def git(*args):
            return subprocess.check_output(['git','-C',str(public),*args],text=True, encoding='utf-8',stderr=subprocess.DEVNULL).strip()
        git('config','user.name','Test');git('config','user.email','test@example.invalid')
        (public/'honey/module.py').write_text('after', encoding="utf-8");git('commit','-qam','public patch');self.merged=git('rev-parse','HEAD')
        (public/'version').write_text('1.1.0', encoding="utf-8");git('add','.');git('commit','-qm','release');git('tag','v1.1.0')
        self.released=git('rev-parse','HEAD');git('push','origin','main','--tags')
        self.git('fetch','origin','main','--tags')
        self.p={'id':'p-test','patch_sha':self.private,'application':{'merged_sha':self.private},'delivery':{'sha':self.merged}}
        self.settings={'repository':'example/honey','base':'main','enabled':True,'auto_merge':True}
        store.write_json(paths.path('config.json'), {'rsi': {'publish': self.settings}})
        publish.save(self.p)
        patch.object(publish, 'repository', return_value='example/honey').start()
        patch.object(publish,'gh',return_value=json.dumps({'tagName':'v1.1.0','isDraft':False,'isPrerelease':False})).start()
        self.sync=patch('honey.install.sync',side_effect=self.install).start()

    def git(self,*args):
        return subprocess.check_output(['git','-C',str(self.root),*args],text=True, encoding='utf-8',stderr=subprocess.DEVNULL).strip()

    def install(self, env):
        cache=Path(paths.codex_dir(),'plugins/cache/honey-stack/honey/1.1.0/honey')
        cache.mkdir(parents=True,exist_ok=True)
        (cache/'module.py').write_bytes((self.root/'honey/module.py').read_bytes())
        return 0

    def test_private_history_is_preserved_before_installing_release(self):
        from honey.rsi import delivery
        self.assertEqual(delivery.install_release(self.p,self.settings)['state'],'installed')
        self.assertEqual(self.git('rev-parse','HEAD'),self.released)
        self.assertEqual(self.git('branch','--show-current'),'main')
        self.assertEqual(self.git('rev-parse','rsi/applied-backup-p-test'),self.private)
        self.assertEqual(self.git('show','rsi/applied-backup-p-test:private-evaluation'),'private')
        self.assertFalse((self.root/'private-evaluation').exists())
        self.sync.assert_called_once()

    def test_verified_previous_install_is_reconciled_without_a_second_sync(self):
        from honey.rsi import delivery
        first = delivery.install_release(self.p, self.settings)
        store.write_json(paths.path('synced.json'), {'head': self.released, 'source_repo': str(self.root)})
        self.assertEqual(delivery.install_release(self.p, self.settings), first)
        self.sync.assert_called_once()

    def test_revoked_install_cannot_change_the_checkout(self):
        from honey.rsi import delivery
        store.write_json(paths.path('config.json'), {})
        with self.assertRaises(publish.ChangedInputs):
            delivery.install_release(self.p, self.settings)
        self.assertEqual(self.git('rev-parse', 'HEAD'), self.private)
        self.sync.assert_not_called()

    def test_local_work_is_preserved_and_install_waits(self):
        from honey.rsi import delivery
        (self.root/'user-work').write_text('keep', encoding="utf-8")
        with self.assertRaises(ValueError):delivery.install_release(self.p,self.settings)
        self.assertEqual(self.git('rev-parse','HEAD'),self.private)
        self.assertEqual((self.root/'user-work').read_text(encoding="utf-8"),'keep')
        self.sync.assert_not_called()

    def test_later_local_commit_cannot_be_replaced(self):
        from honey.rsi import delivery
        (self.root/'user-work').write_text('keep', encoding="utf-8");self.git('add','.');self.git('commit','-qm','user commit')
        head=self.git('rev-parse','HEAD')
        with self.assertRaises(ValueError):delivery.install_release(self.p,self.settings)
        self.assertEqual(self.git('rev-parse','HEAD'),head)
        self.sync.assert_not_called()

    def test_edit_during_checkout_cannot_be_installed(self):
        from honey.rsi import delivery
        original=publish.git
        def edit_after_switch(*args,**kwargs):
            result=original(*args,**kwargs)
            if args[:2]==('switch','-c'):
                (self.root/'honey/module.py').write_text('concurrent edit', encoding="utf-8")
            return result
        with patch.object(publish,'git',side_effect=edit_after_switch):
            with self.assertRaises(ValueError):delivery.install_release(self.p,self.settings)
        self.sync.assert_not_called()

    def test_install_failure_is_retryable_after_history_reconciliation(self):
        from honey.rsi import delivery
        self.sync.side_effect=None
        self.sync.return_value=1
        with self.assertRaises(ValueError):delivery.install_release(self.p,self.settings)
        self.assertEqual(self.git('rev-parse','HEAD'),self.released)
        self.sync.side_effect=self.install
        self.assertEqual(delivery.install_release(self.p,self.settings)['state'],'installed')
        self.assertEqual(self.git('rev-parse','rsi/applied-backup-p-test'),self.private)

    def test_edit_during_sync_is_not_reported_as_installed(self):
        from honey.rsi import delivery
        def sync(env):
            self.install(env)
            (self.root/'honey/module.py').write_text('concurrent edit', encoding="utf-8")
            return 0
        self.sync.side_effect=sync
        with self.assertRaises(ValueError):delivery.install_release(self.p,self.settings)

    def test_wrong_installed_bytes_are_rejected(self):
        from honey.rsi import delivery
        def sync(env):
            self.install(env)
            Path(paths.codex_dir(),'plugins/cache/honey-stack/honey/1.1.0/honey/module.py').write_text('wrong', encoding="utf-8")
            return 0
        self.sync.side_effect=sync
        with self.assertRaises(ValueError):delivery.install_release(self.p,self.settings)

    def test_main_race_cannot_overwrite_new_remote_commit(self):
        from honey.rsi import delivery
        base=self.git('rev-parse',self.merged+'^')
        proposal={'id':'race','patch_sha':self.private,'publication':{
            'source_sha':self.private,'sha':self.merged,'base_sha':base,
            'repository':'example/honey','url':'https://github.com/example/honey/pull/1'}}
        info={'state':'OPEN','headRefOid':self.merged,'baseRefOid':base,'isDraft':False,
            'mergeable':'MERGEABLE','mergeStateStatus':'CLEAN','reviewDecision':'APPROVED',
            'baseRefName':'main','isCrossRepository':False,'statusCheckRollup':checks()}
        # GitHub read was at base; remote has since advanced to the release.
        publish.save(proposal)
        with patch.object(publish,'gh',side_effect=github(info)),patch('honey.rsi.patch._validate_eval'):
            with self.assertRaises(RuntimeError):delivery.merge(proposal,self.settings)
        remote=self.git('ls-remote','origin','refs/heads/main').split()[0]
        self.assertEqual(remote,self.released)

    def test_merge_lands_exact_evaluated_tree(self):
        from honey.rsi import delivery
        # Use a fresh base branch, keeping the advanced main as race coverage.
        base=self.git('rev-parse',self.merged+'^')
        self.git('push','origin',base+':refs/heads/test-base')
        proposal={'id':'success','patch_sha':self.private,'publication':{
            'source_sha':self.private,'sha':self.merged,'base_sha':base,
            'repository':'example/honey','url':'https://github.com/example/honey/pull/1'}}
        info={'state':'OPEN','headRefOid':self.merged,'baseRefOid':base,'isDraft':False,
            'mergeable':'MERGEABLE','mergeStateStatus':'CLEAN','reviewDecision':'APPROVED',
            'baseRefName':'test-base','isCrossRepository':False,'statusCheckRollup':checks()}
        settings = dict(self.settings, base='test-base')
        store.write_json(paths.path('config.json'), {'rsi': {'publish': settings}})
        publish.save(proposal)
        with patch.object(publish,'gh',side_effect=github(info)),patch('honey.rsi.patch._validate_eval'):
            result=delivery.merge(proposal,settings)
        self.assertEqual(self.git('ls-remote','origin','refs/heads/test-base').split()[0],result['sha'])
        self.assertEqual(self.git('rev-parse',result['sha']+'^{tree}'),self.git('rev-parse',self.merged+'^{tree}'))


if __name__=='__main__':
    unittest.main()
